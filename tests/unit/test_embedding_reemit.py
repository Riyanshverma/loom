"""Every state-of-row change on loom.memory_embeddings is a
versioned re-emit of the live rows — the RMT rule, never a lightweight
UPDATE — and no statement under server/ UPDATEs the vector table."""

from __future__ import annotations

import asyncio
import re
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.hashing import sha256_value
from server.core.vectors.index import state as index_state
from server.memory import store as M
from server.memory.domain.vector_index import MEMORY_INDEX
from server.memory.store.rows import IDENTITY_COLUMNS
from tests.unit.memory_store import heads_from, pair_read_from


@pytest.fixture(autouse=True)
def _no_delete_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    """No delete races these writes: the fence before the insert finds no later version."""

    async def _none(*_a: Any, **_k: Any) -> dict[Any, int]:
        return {}

    monkeypatch.setattr("server.memory.store.versions_above", _none)


ROOT = Path(__file__).resolve().parents[2]
# The memory vector index's request to drop the copies of deleted rows.
PURGE = index_state.sql(MEMORY_INDEX).write_purge


class _CH:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.heads = {}
        self.execute_calls = []
        for row in rows:
            if row.get("scope") != "shared":
                source = _memory_row(
                    **{
                        k: row[k]
                        for k in (
                            "org",
                            "namespace",
                            "agent",
                            "user_id",
                            "session_id",
                            "memory_key",
                        )
                    }
                )
                self.heads[M.identity_key(source)] = M.build_memory_version_row(source)
        self.query_all_calls: list[tuple[str, dict[str, Any]]] = []
        self.insert_calls: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []

    async def query_all(self, sql, params=None):
        self.query_all_calls.append((sql, params or {}))
        if "memory_refusals" in sql:
            return []
        if "FROM loom.memory FINAL" in sql:
            return [r for k, r in self.heads.items() if k in (params or {}).get("keys", self.heads)]
        return list(self.rows)

    async def insert(self, table, rows, settings=None):
        self.insert_calls.append((table, rows, settings or {}))
        if table == "loom.memory":
            self.heads.update((M.identity_key(r), dict(r)) for r in rows)

    async def execute(self, sql, params=None, *, settings=None):
        self.execute_calls.append((sql, params, settings))
        if sql == PURGE:
            return
        assert sql.startswith("DELETE FROM loom.memory_embeddings")
        columns = (
            "org",
            "namespace",
            "agent",
            "user_id",
            "session_id",
            "scope",
            "embedding_model",
            "memory_key",
        )
        self.rows = [
            r
            for r in self.rows
            if not (
                all(r.get(c) == params[c] for c in columns) and r["version"] < params["version"]
            )
        ]


_LIVE = {
    "org": "o",
    "namespace": "n",
    "agent": "a",
    "user_id": "u",
    "session_id": "s",
    "memory_key": "k",
    "scope": "private",
    "embedding_model": "m",
    "created_at": datetime(2026, 1, 1),
    "embedding_dim": 3,
    "embedding": [0.1, 0.2, 0.3],
    "memory_key_embedding": [0.4, 0.5, 0.6],
    "memory_key_embedding_dim": 3,
    "content_excerpt": "text",
    "content_sha256": sha256_value("text"),
    "tags": ["t"],
    "confidence": 0.9,
    "expires_at": datetime(2026, 1, 1),
    "version": 11,
    "reinforcement_count": 4,
    "status": "active",
    "content_excerpt_lc": "text",  # MATERIALIZED: dropped
}


@pytest.mark.asyncio
async def test_reemit_carries_every_persisted_column_and_applies_the_overrides() -> None:
    ch = _CH([dict(_LIVE), {**_LIVE, "embedding_model": "m2"}])
    n = await M.reemit_embedding_rows_for_key(
        "o", "n", "a", "u", "s", "k", ch=ch, expires_at=None, confidence=0.45
    )
    assert n == 2
    sql, params = ch.query_all_calls[0]
    assert "FROM loom.memory_embeddings FINAL" in sql and "tombstoned_at IS NULL" in sql
    assert params == {"org": "o", "ns": "n", "a": "a", "u": "u", "s": "s", "k": "k"}
    ((table, rows, settings),) = ch.insert_calls
    assert table == "loom.memory_embeddings"
    assert settings == {"async_insert": 0, "wait_for_async_insert": 1}
    for row in rows:
        assert set(row) >= set(M.EMBEDDING_PERSISTED_COLS)
        assert "content_excerpt_lc" not in row  # MATERIALIZED columns are the server's
        assert row["embedding"] == [0.1, 0.2, 0.3] and row["memory_key_embedding"] == [
            0.4,
            0.5,
            0.6,
        ]
        assert row["expires_at"] is None and row["confidence"] == 0.45
        assert row["reinforcement_count"] == 4 and row["tags"] == ["t"]
        assert row["version"] == 12  # one above the row it read
    assert {r["embedding_model"] for r in rows} == {"m", "m2"}


@pytest.mark.asyncio
async def test_reemit_with_no_live_row_inserts_nothing() -> None:
    ch = _CH([])
    assert await M.reemit_embedding_rows_for_key("o", "n", "a", "u", "s", "k", ch=ch, tags=[]) == 0
    assert ch.insert_calls == []


@pytest.mark.asyncio
async def test_tombstone_is_a_reemit_with_tombstoned_at() -> None:
    ch = _CH([dict(_LIVE)])
    ts = datetime(2026, 9, 14, 23, 0, 0)
    n = await M.tombstone_embeddings_for_key("o", "n", "a", "u", "s", "k", ts=ts, version=50, ch=ch)
    assert n == 1
    ((_, rows, _),) = ch.insert_calls
    assert rows[0]["tombstoned_at"] == ts and rows[0]["embedding"] == [0.1, 0.2, 0.3]
    assert rows[0]["version"] == 50  # the retiring memory row's, not the read row's + 1


@pytest.mark.asyncio
async def test_a_tombstone_keeps_a_row_newer_than_the_retiring_version() -> None:
    ch = _CH([dict(_LIVE)])  # version 11
    ts = datetime(2026, 9, 14)
    assert await M.tombstone_embeddings_for_key(*_KEY, ts=ts, version=11, ch=ch) == 0
    assert ch.insert_calls == []


@pytest.mark.asyncio
async def test_shared_reemit_reads_the_scope_shared_rows_of_the_key() -> None:
    ch = _CH([{**_LIVE, "agent": "_shared", "scope": "shared"}])
    ts = datetime(2026, 9, 14)
    assert await M.reemit_shared_embedding_rows("o", "n", "k", ch=ch, tombstoned_at=ts) == 1
    sql, params = ch.query_all_calls[0]
    assert "scope = 'shared'" in sql and "FINAL" in sql and "tombstoned_at IS NULL" in sql
    assert params == {"org": "o", "ns": "n", "k": "k"}
    assert not ch.insert_calls and not ch.rows
    (delete_sql, delete_params, settings), (purge_sql, purge_params, _) = ch.execute_calls
    assert delete_sql.startswith("DELETE FROM loom.memory_embeddings")
    assert delete_params["scope"] == "shared" and delete_params["version"] > _LIVE["version"]
    assert settings == {"lightweight_deletes_sync": 2}
    # The memory vector index is asked to drop the deleted rows' copies.
    assert purge_sql == PURGE and (purge_params["org"], purge_params["ns"]) == ("o", "n")


def _of_keys(rows: list[dict[str, Any]], params: dict[str, Any] | None) -> list[dict[str, Any]]:
    """`rows` narrowed to a keyed read's identity keys, as its PREWHERE narrows them."""
    if not params or "o" not in params:
        return rows
    keys = set(zip(*(params[c] for c in ("o", "n", "a", "u", "s", "k")), strict=True))
    return [r for r in rows if M.identity_key(r) in keys]


def _selected(sql: str) -> list[str]:
    """The columns a read selects (`*` for all of them)."""
    return [c.strip() for c in sql.split("SELECT", 1)[1].split("FROM", 1)[0].split(",")]


class _VectorsCH(_CH):
    """Answers the memory_embeddings read with `rows`, each trimmed to the columns it
    selects as ClickHouse would, and the entity_vectors read with `entity_rows`."""

    def __init__(self, rows: list[dict[str, Any]], entity_rows: list[dict[str, Any]]) -> None:
        super().__init__(rows)
        self.entity_rows = entity_rows

    async def query_all(self, sql, params=None):
        if "memory_refusals" in sql or "FROM loom.memory FINAL" in sql:
            return await super().query_all(sql, params)
        self.query_all_calls.append((sql, params or {}))
        if "loom.entity_vectors" in sql:
            return list(self.entity_rows)
        rows = _of_keys(self.rows, params)
        columns = _selected(sql)
        return rows if columns == ["*"] else [{c: r[c] for c in columns} for r in rows]


@pytest.mark.asyncio
async def test_retiring_a_key_tombstones_at_the_new_rows_version_and_its_entity_vectors() -> None:
    """The tombstone copy takes the unembedded row's version, not a fresh one: a
    concurrent embedded write's newer vector outranks it. The key's entity vectors
    go too, and only this identity's (the table has no session column)."""
    ent = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", "memory_key": "k"}
    other = {**ent, "agent": "someone-else"}
    ch = _VectorsCH([dict(_LIVE)], [dict(ent), dict(other)])
    previous = SimpleNamespace(
        org="o",
        namespace="n",
        agent="a",
        user_id="u",
        session_id="s",
        memory_key="k",
        memory_type="semantic",
        sensitivity="",
    )
    assert await M.tombstone_vectors_of(previous, version=42, ch=ch) == 1
    (emb_table, emb_rows, _), (ent_table, ent_rows, _) = ch.insert_calls
    assert emb_table == "loom.memory_embeddings"
    assert emb_rows[0]["version"] == 42 and emb_rows[0]["tombstoned_at"] is not None
    assert ent_table == "loom.entity_vectors"
    assert [r["agent"] for r in ent_rows] == ["a"] and ent_rows[0]["tombstoned_at"] is not None


@pytest.mark.asyncio
async def test_a_never_embedded_previous_version_reads_nothing() -> None:
    ch = _VectorsCH([dict(_LIVE)], [])
    previous = SimpleNamespace(memory_type="semantic", sensitivity="high")
    assert await M.tombstone_vectors_of(previous, version=42, ch=ch) == 0
    assert ch.query_all_calls == [] and ch.insert_calls == []


_UPDATE_RE = re.compile(
    r"(?:^|\W)(?:UPDATE\s+(?:loom\.)?memory_embeddings\b|"
    r"ALTER\s+TABLE\s+(?:loom\.)?memory_embeddings\s+UPDATE\b)",
    re.IGNORECASE,
)


def test_nothing_under_server_updates_the_vector_table() -> None:
    """One lightweight UPDATE on
    loom.memory_embeddings leaves a patch part that switches the fact leg's
    codes-first read off for every search."""
    offenders = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if _UPDATE_RE.search(text):
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == [], offenders


@pytest.mark.asyncio
async def test_retiring_leaves_a_newer_writes_vectors_alone() -> None:
    """Rows a newer write landed after the retiring version was drawn (an embedding
    at or above it, an entity vector created in a later second) are not re-emitted."""
    v = 1_800_000_000 * 10**9 + 5  # drawn at second 1_800_000_000
    second = datetime.fromtimestamp(1_800_000_000, UTC).replace(tzinfo=None)
    newer_emb = {**_LIVE, "embedding_model": "m2", "version": v + 1}
    ent = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", "memory_key": "k"}
    old_ent = {**ent, "entity_text": "old", "created_at": second}
    new_ent = {**ent, "entity_text": "new", "created_at": second + timedelta(seconds=1)}
    ch = _VectorsCH([dict(_LIVE), newer_emb], [old_ent, new_ent])
    assert await M.retire_vectors_for_keys([(("o", "n", "a", "u", "s", "k"), v)], ch=ch) == 1
    (_, emb_rows, _), (_, ent_rows, _) = ch.insert_calls
    assert [r["embedding_model"] for r in emb_rows] == ["m"]
    # The retired row itself, so a restore and a replay keep its vector.
    (tomb,) = emb_rows
    copied = ("content_excerpt", "embedding", "memory_key_embedding", "tags", "created_at")
    assert all(tomb[c] == _LIVE[c] for c in copied)
    assert tomb["version"] == v and tomb["tombstoned_at"] is not None
    assert [r["entity_text"] for r in ent_rows] == ["old"]


@pytest.mark.asyncio
async def test_a_bare_retirement_keeps_no_text_and_merges_with_the_row_it_retires() -> None:
    """Each tombstone keeps the retired row's sort key and partition at the retiring
    version and nothing else, so it merges with that row, holds nothing a redaction would
    scrub, and is a fence the redaction's purge leaves in place (no excerpt, vector,
    entities or concepts)."""
    v = 1_800_000_000 * 10**9 + 5
    newer = {**_LIVE, "embedding_model": "m2", "version": v + 1}
    ch = _VectorsCH([{**_LIVE, "version": 1}, newer], [])
    assert (
        await M.retire_vectors_for_keys([(("o", "n", "a", "u", "s", "k"), v)], ch=ch, bare=True)
        == 1
    )
    (_, (tomb,), _) = ch.insert_calls[0]
    sort_key = ("org", "namespace", "agent", "user_id", "session_id", "scope", "embedding_model")
    assert all(tomb[c] == _LIVE[c] for c in (*sort_key, "memory_key", "created_at"))
    assert (tomb["version"], tomb["tombstoned_at"] is not None) == (v, True)
    text = ("content_excerpt", "embedding", "memory_key_embedding", "tags", "entities")
    assert [tomb[c] for c in text] == ["", [], [], [], []]
    assert (tomb["embedding_dim"], tomb["concepts"]) == (0, [])


class _RMTCH:
    """A memory_embeddings / entity_vectors store that answers reads as FINAL does
    (per sort key the highest version, or the later insert on a tie)."""

    def __init__(self) -> None:
        self.emb: list[dict[str, Any]] = []
        self.ent: list[dict[str, Any]] = []
        self.heads = {M.identity_key(_memory_row()): M.build_memory_version_row(_memory_row())}
        self.execute_calls = []

    def remember(self, rows):
        for row in rows:
            key = M.identity_key(row)
            base = self.heads.get(key) or M.build_memory_version_row(
                _memory_row(
                    **dict(
                        zip(
                            ("org", "namespace", "agent", "user_id", "session_id", "memory_key"),
                            key,
                            strict=True,
                        )
                    )
                )
            )
            self.heads[key] = {
                **base,
                **{k: v for k, v in row.items() if k in M.MEMORY_PERSISTED_COLS},
            }

    async def execute(self, sql, params=None, *, settings=None):
        self.execute_calls.append((sql, params, settings))
        assert sql.startswith("DELETE FROM loom.memory_embeddings")
        columns = (
            "org",
            "namespace",
            "agent",
            "user_id",
            "session_id",
            "scope",
            "embedding_model",
            "memory_key",
        )
        self.emb = [
            r
            for r in self.emb
            if not (
                all(r.get(c) == params[c] for c in columns) and r["version"] < params["version"]
            )
        ]

    @staticmethod
    def _final(rows: list[dict[str, Any]], key: Any, ver: Any) -> list[dict[str, Any]]:
        best: dict[Any, dict[str, Any]] = {}
        for r in rows:
            if key(r) not in best or ver(r) >= ver(best[key(r)]):
                best[key(r)] = r
        return [r for r in best.values() if r.get("tombstoned_at") is None]

    def live_emb(self) -> list[dict[str, Any]]:
        return self._final(
            self.emb,
            lambda r: (r["agent"], r["session_id"], r["embedding_model"], r["memory_key"]),
            lambda r: r["version"],
        )

    def live_ent(self) -> list[dict[str, Any]]:
        return self._final(
            self.ent, lambda r: (r["entity_text"], r["memory_key"]), lambda r: r["created_at"]
        )

    async def query_all(self, sql, params=None):
        if "memory_refusals" in sql:
            return []
        if "FROM loom.memory FINAL" in sql:
            return [r for k, r in self.heads.items() if k in (params or {}).get("keys", self.heads)]
        if "entity_vectors" in sql:
            return [dict(r) for r in self.live_ent()]
        return [dict(r) for r in _of_keys(self.live_emb(), params)]

    async def insert(self, table, rows, settings=None):
        if table == "loom.memory":
            self.remember(rows)
        elif table == "loom.entity_vectors":
            self.ent.extend(dict(r) for r in rows)
        elif table == "loom.memory_embeddings":
            self.emb.extend(dict(r) for r in rows)


def _native_admission(monkeypatch, ch):
    from server.core import pg
    from server.memory.store import pg_memory

    async def execute(*args, **kwargs):
        return None

    async def fetch(*args, **kwargs):
        return []

    async def fetchval(sql, *args, **kwargs):
        return True if "pg_try_advisory" in sql else None

    @asynccontextmanager
    async def transaction():
        yield SimpleNamespace(execute=execute, fetch=fetch, fetchval=fetchval)

    async def heads(keys, **kwargs):
        return {k: ch.heads[k] for k in keys if k in ch.heads}

    async def on_connection(conn, keys, **kwargs):
        assert kwargs["lock"]
        return await heads(keys)

    monkeypatch.setattr(pg, "transaction", transaction)
    # A vector send's content delivery row opens and goes on statements of its own.
    monkeypatch.setattr(pg, "execute", execute)
    monkeypatch.setattr(pg_memory, "heads_by_keys", heads)
    monkeypatch.setattr(pg_memory, "heads_on_connection", on_connection)


class _Head(dict[str, Any]):
    """A head as `_hydrate` gives it, read by column and by attribute; a column the row
    leaves out reads None."""

    def __getattr__(self, column: str) -> Any:
        return self.get(column)

    @property
    def version(self) -> int:
        return int(self.get("version", 0))

    @property
    def memory_id(self) -> str:
        return str(self.get("memory_id", ""))


@pytest.mark.asyncio
async def test_a_reject_copies_the_heads_own_rows_and_retires_the_rest_bare(monkeypatch) -> None:
    """Under Postgres a rejected head's rows of its own text are copied at the reject's
    version with the status and stay live; a row of older text and a redacted head's row
    are retired with no text, before the publish clears the delivery a redaction waits
    out; the key's entity vectors are left as they were."""
    from server.core import pg
    from server.core.ch import sequential_reads_active
    from server.memory.store import lifecycle, pg_memory, pg_publish

    sha = sha256_value("text")
    ch = _RMTCH()
    _native_admission(monkeypatch, ch)
    ent = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", "memory_key": "k"}
    ch.ent.append({**ent, "entity_text": "e", "created_at": datetime(2026, 1, 1)})
    ch.emb += [
        {**_LIVE, "content_sha256": sha},
        {
            **_LIVE,
            "embedding_model": "m2",
            "content_sha256": sha256_value("old"),
            "content_excerpt": "old",
        },
        {
            **_LIVE,
            "session_id": "s2",
            "content_sha256": sha256_value("secret"),
            "content_excerpt": "secret",
        },
    ]
    heads = [
        {**ent, "session_id": "s", "content_sha256": sha},
        {
            **ent,
            "session_id": "s2",
            "content_sha256": sha256_value("secret"),
            "redacted_at": datetime(2026, 2, 1),
        },
    ]

    async def _heads(*_: object) -> list[dict[str, Any]]:
        return heads

    async def _commit(rows: Any, **_: object) -> pg_memory.Committed:
        ch.remember(rows)
        deadline = time.monotonic() + 30
        targets = [0] * len(rows)
        return pg_memory.Committed(
            rows=rows, audits=[], seqs=[], targets=targets, deadline=deadline
        )

    async def _publish(*_: object, **__: object) -> None:
        assert [r["status"] for r in ch.live_emb()] == ["rejected"]

    # A one-process fake shows no replica: what it checks is that the read is made in scope.
    read_sequentially: list[bool] = []
    read = ch.query_all

    async def _query_all(sql: str, params: Any = None) -> list[dict[str, Any]]:
        read_sequentially.append(sequential_reads_active())
        return await read(sql, params)

    monkeypatch.setattr(ch, "query_all", _query_all)
    monkeypatch.setattr(pg_memory, "live_heads_of", _heads)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(lifecycle, "check_memory_rows", lambda rows: None)
    monkeypatch.setattr(lifecycle, "_hydrate", _Head)
    monkeypatch.setattr(lifecycle, "build_memory_version_row", lambda h, **o: {**h, **o})
    monkeypatch.setattr(pg_publish, "commit", _commit)
    monkeypatch.setattr(pg_publish, "publish", _publish)
    await lifecycle._reject_heads("o", "n", "a", "u", "k", "spam", ch=ch)
    (live,) = ch.live_emb()
    assert (live["session_id"], live["embedding_model"], live["status"]) == ("s", "m", "rejected")
    assert live["content_excerpt"] == "text" and live["embedding"] == _LIVE["embedding"]
    tombs = [r for r in ch.emb[3:] if r.get("tombstoned_at") is not None]
    assert sorted((r["session_id"], r["embedding_model"]) for r in tombs) == [
        ("s", "m2"),
        ("s2", "m"),
    ]
    assert all((r["content_excerpt"], r["embedding"]) == ("", []) for r in tombs)
    assert [r["entity_text"] for r in ch.live_ent()] == ["e"]
    assert read_sequentially == [True, True]  # one read per kind of key, each sequential


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["lease ended", "insert refused"])
async def test_a_reject_whose_vector_copy_fails_still_stands_and_publishes(
    monkeypatch, failure: str
) -> None:
    """A lease that ran out before the copy, or a ClickHouse that refuses it, leaves the
    vectors as they were; the committed reject is still published, and a refusal is
    answered once it is, as on ClickHouse, so the caller retries."""
    from server.core import pg
    from server.memory.store import lifecycle, pg_memory, pg_publish

    ch = _RMTCH()
    _native_admission(monkeypatch, ch)
    ch.emb.append({**_LIVE, "content_sha256": sha256_value("text")})
    published: list[Any] = []
    deadline = 0.0 if failure == "lease ended" else time.monotonic() + 30

    async def _refused(*_: object, **__: object) -> None:
        raise RuntimeError("ClickHouse refused the insert")

    if failure == "insert refused":
        monkeypatch.setattr(ch, "insert", _refused)

    async def _heads(*_: object) -> list[dict[str, Any]]:
        return [{**_LIVE, "content_sha256": sha256_value("text")}]

    async def _commit(rows: Any, **_: object) -> pg_memory.Committed:
        ch.remember(rows)
        return pg_memory.Committed(rows=rows, audits=[], seqs=[], targets=[0], deadline=deadline)

    async def _publish(committed: Any, **_: object) -> None:
        published.append(committed)

    monkeypatch.setattr(pg_memory, "live_heads_of", _heads)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(lifecycle, "check_memory_rows", lambda rows: None)
    monkeypatch.setattr(lifecycle, "_hydrate", _Head)
    monkeypatch.setattr(lifecycle, "build_memory_version_row", lambda h, **o: {**h, **o})
    monkeypatch.setattr(pg_publish, "commit", _commit)
    monkeypatch.setattr(pg_publish, "publish", _publish)
    if failure == "insert refused":
        with pytest.raises(RuntimeError, match="refused"):
            await lifecycle._reject_heads("o", "n", "a", "u", "k", "spam", ch=ch)
    else:
        await lifecycle._reject_heads("o", "n", "a", "u", "k", "spam", ch=ch)
    assert len(ch.emb) == 1 and len(published) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("sha", ["", "0"])
async def test_a_rejected_head_with_no_hash_retires_every_row_with_no_text(sha: str) -> None:
    """A head with no real hash cannot tell its own rows from older text: none is copied."""
    from server.memory.store import lifecycle

    ch = _RMTCH()
    ch.emb += [{**_LIVE, "content_sha256": sha}, {**_LIVE, "embedding_model": "m2"}]
    head = {**_LIVE, "content_sha256": sha, "version": 50}
    await lifecycle._status_vectors([head], status="rejected", ch=ch)
    assert ch.live_emb() == []
    assert all((r["content_excerpt"], r["embedding"]) == ("", []) for r in ch.emb[2:])


@pytest.mark.asyncio
@pytest.mark.parametrize("head", [{"sensitivity": "high"}, {"memory_type": "episodic"}])
async def test_a_rejected_head_with_no_search_document_copies_no_row_of_its_text(
    head: dict[str, Any],
) -> None:
    """A head made 'high' or unsearchable over rows of the same text, whose retirement has
    not landed: the reject copies none of them above it, and retires them with no text."""
    from server.memory.store import lifecycle

    sha = sha256_value("text")
    ch = _RMTCH()
    ch.emb.append({**_LIVE, "content_sha256": sha})
    rejected = {**_LIVE, "memory_type": "semantic", "content_sha256": sha, "version": 50}
    await lifecycle._status_vectors([rejected | head], status="rejected", ch=ch)
    assert ch.live_emb() == []
    (tomb,) = ch.emb[1:]
    assert (tomb["version"], tomb["content_excerpt"], tomb["embedding"]) == (50, "", [])


@pytest.mark.asyncio
async def test_an_older_high_set_paused_after_its_insert_does_not_retire_a_newer_vector(
    monkeypatch,
) -> None:
    """Writer A re-sets the key as 'high' and pauses after its memory insert; writer B
    lands a newer embedded version (its vector and an entity vector a second later);
    A then retires. B's vectors stay live, the old generation's are retired."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import set_commit

    ch = _RMTCH()
    v_old = M.next_version()
    ent = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", "memory_key": "k"}
    a_second = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    ch.emb.append({**_LIVE, "version": v_old})
    ch.ent.append({**ent, "entity_text": "old", "created_at": a_second - timedelta(seconds=5)})
    v_a = M.next_version()

    async def insert_then_writer_b_lands(rows, **_kw):
        assert rows[0]["version"] == v_a
        if on_send := _kw.get("on_send"):
            on_send()
        if on_inserted := _kw.get("on_inserted"):
            on_inserted()
        await asyncio.sleep(0)  # A pauses here; B's whole write lands
        ch.emb.append({**_LIVE, "content_excerpt": "B", "version": M.next_version()})
        ch.ent.append({**ent, "entity_text": "new", "created_at": a_second + timedelta(seconds=1)})
        return 1

    async def no_projection(*_a, **_k):
        return None

    monkeypatch.setattr(set_commit, "insert_memory_versions", insert_then_writer_b_lands)
    monkeypatch.setattr(set_commit, "_project_set_entities_fail_open", no_projection)
    monkeypatch.setattr(set_commit, "project_stated_relations", no_projection)
    ident = {c: _LIVE[c] for c in IDENTITY_COLUMNS}
    existing = M.MemoryRow.from_snapshot({**ident, "memory_type": "semantic", "value": "old"})
    w = set_commit._SetWrite(
        input=MemorySetInput(
            org="o",
            namespace="n",
            agent="a",
            user_id="u",
            session_id="s",
            memory_key="k",
            value="secret",
        ),
        version=v_a,
        retyped_from="",
        existing=existing,
        expires_at=None,
        memory_row={**ident, "version": v_a},
    )
    await set_commit._set_plain_insert(w, ch)
    assert [r["content_excerpt"] for r in ch.live_emb()] == ["B"]
    assert [r["entity_text"] for r in ch.live_ent()] == ["new"]


_KEY = ("o", "n", "a", "u", "s", "k")


class _RetireAfterReadCH(_RMTCH):
    """FINAL fake where a retire (a tombstone at a newer memory version) commits
    right after the first read: the window a delayed metadata re-emit sits in."""

    def __init__(self) -> None:
        super().__init__()
        self.retired = False

    async def query_all(self, sql, params=None):
        rows = await super().query_all(sql, params)
        if not self.retired:
            self.retired = True
            self.emb.append({**_LIVE, "version": M.next_version(), "tombstoned_at": datetime.now()})
        return rows


async def _touch(ch):
    await M.reemit_embedding_rows_for_key(*_KEY, ch=ch, expires_at=None)


async def _verify(ch):
    await M.reemit_embedding_rows_for_key(*_KEY, ch=ch, verified=1)


async def _touch_many(ch):
    await M.reemit_embedding_rows_for_keys([(_KEY, {"expires_at": None})], ch=ch)


async def _status_mirror(ch):
    memory_row = {**_LIVE, "status": "superseded", "version": M.next_version()}
    await M.mirror_status_to_embeddings([memory_row], ch=ch)


async def _unsupersede(ch):
    await M.unsupersede_embeddings(*_KEY, ch=ch)


async def _restamp(ch):
    version = M.next_version()  # a restamp's version is drawn before its read
    rows = await ch.query_all("memory_embeddings")
    await M.restamp_embedding_rows(rows, status="duplicate", version=version, ch=ch)


async def _repair_dim(ch):
    from server.memory.store.integrity import repair_dim0_rows

    await repair_dim0_rows(await ch.query_all("memory_embeddings"), ch=ch)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reemit", [_touch, _verify, _touch_many, _status_mirror, _unsupersede, _restamp, _repair_dim]
)
async def test_a_reemit_read_before_a_retire_does_not_bring_the_vector_back(reemit) -> None:
    ch = _RetireAfterReadCH()
    ch.emb.append({**_LIVE, "version": M.next_version()})
    await reemit(ch)
    assert ch.retired and ch.live_emb() == []


class _DeleteAfterReadCH(_RMTCH):
    """FINAL fake where memory.delete's mirror (`tombstone_embeddings_for_key` at the
    delete's memory version) runs right after a metadata re-emit's first read."""

    def __init__(self) -> None:
        super().__init__()
        self.retired = False

    async def query_all(self, sql, params=None):
        rows = await super().query_all(sql, params)
        if not self.retired:
            self.retired = True
            await M.tombstone_embeddings_for_key(
                *_KEY, ts=datetime.now(), version=M.next_version(), ch=self
            )
        return rows


@pytest.mark.asyncio
@pytest.mark.parametrize("reemit", [_touch, _verify, _touch_many, _status_mirror, _unsupersede])
async def test_a_reemit_read_before_a_delete_mirror_does_not_bring_the_vector_back(reemit) -> None:
    ch = _DeleteAfterReadCH()
    ch.emb.append({**_LIVE, "version": M.next_version()})
    await reemit(ch)
    assert ch.retired and ch.live_emb() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reemit", [_touch, _unsupersede])
async def test_a_metadata_copy_still_replaces_the_row_it_read(reemit) -> None:
    ch = _RMTCH()
    ch.emb.append({**_LIVE, "status": "superseded" if reemit is _unsupersede else "active"})
    await reemit(ch)
    (live,) = ch.live_emb()
    assert live["version"] == _LIVE["version"] + 1
    assert live["status"] == "active"


@pytest.mark.asyncio
async def test_a_status_retire_writes_the_memory_rows_version_and_keeps_newer_rows() -> None:
    ch = _RMTCH()
    newer = {**_LIVE, "agent": "b", "version": 50}
    ch.emb += [dict(_LIVE), newer]
    rows = [
        {**_LIVE, "status": "superseded", "version": 30},
        {**newer, "status": "superseded", "version": 30},
    ]
    ch.remember(rows)
    await M.mirror_status_to_embeddings(rows, ch=ch)
    by_agent = {r["agent"]: r for r in ch.live_emb()}
    assert (by_agent["a"]["status"], by_agent["a"]["version"]) == ("superseded", 30)
    assert by_agent["b"] == newer


@pytest.mark.asyncio
async def test_an_active_vector_still_carrying_invalid_at_is_rewritten() -> None:
    """Status alone matches: the vector kept a retirement's end the served head dropped."""
    ch = _RMTCH()
    ch.emb.append({**_LIVE, "invalid_at": datetime(2026, 1, 1, tzinfo=UTC)})
    head = {**_LIVE, "invalid_at": None}
    head.pop("version")
    assert await M.mirror_status_to_embeddings([head], ch=ch) == 1
    (live,) = ch.live_emb()
    assert (live["status"], live["invalid_at"]) == ("active", None)
    assert await M.mirror_status_to_embeddings([head], ch=ch) == 0, "now mirrored"


@pytest.mark.asyncio
async def test_a_carried_column_rewrites_a_vector_whose_status_already_matches() -> None:
    """A keep changes a capture's tags, which a search filters on. Fails when a vector with
    the old tags is skipped as mirrored, or one with the new tags is written again."""
    ch = _RMTCH()
    ch.emb.append(dict(_LIVE))
    head = {**_LIVE, "tags": ["t", "source_role:user"]}
    head.pop("version")
    assert await M.mirror_status_to_embeddings([head], ch=ch) == 0, "status alone matches"
    assert await M.mirror_status_to_embeddings([head], ch=ch, carry=("tags",)) == 1
    (live,) = ch.live_emb()
    assert live["tags"] == ["t", "source_role:user"]
    assert await M.mirror_status_to_embeddings([head], ch=ch, carry=("tags",)) == 0


@pytest.mark.asyncio
async def test_a_carried_verified_is_whether_the_attestation_binds_the_rows_text() -> None:
    """A search reads `verified` from the vector row, and loom.memory stores an attestation
    in its place. Fails when the mirror writes anything but 1 for a row whose attestation
    binds its stored content hash and 0 for any other, or writes a vector that holds the
    flag already."""
    ch = _RMTCH()
    ch.emb.append({**_LIVE, "verified": 0})
    attested = {**_LIVE, "verified_by": "human:reviewer", "verified_sha256": sha256_value("text")}
    attested.pop("version")
    unbound = [
        attested | {"verified_by": "", "verified_sha256": ""},
        attested | {"verified_sha256": sha256_value("an earlier text")},
        # A row stored with no content hash proves no text the attestation could bind.
        attested | {"content_sha256": "0"},
    ]
    for head in unbound:
        assert await M.mirror_status_to_embeddings([head], ch=ch, carry=("verified",)) == 0
        assert await M.mirror_status_to_embeddings([attested], ch=ch, carry=("verified",)) == 1
        assert [r["verified"] for r in ch.live_emb()] == [1]
        assert await M.mirror_status_to_embeddings([attested], ch=ch, carry=("verified",)) == 0
        assert await M.mirror_status_to_embeddings([head], ch=ch, carry=("verified",)) == 1
        assert [r["verified"] for r in ch.live_emb()] == [0]
    # A row without an attestation column is refused: read with a default it would
    # clear the flag of a row a person attested.
    partial = {k: v for k, v in attested.items() if k != "verified_by"}
    with pytest.raises(KeyError):
        await M.mirror_status_to_embeddings([partial], ch=ch, carry=("verified",))


@pytest.mark.asyncio
async def test_an_explicit_version_override_is_kept() -> None:
    ch = _CH([dict(_LIVE)])
    await M.reemit_embedding_rows_for_key(*_KEY, ch=ch, tombstoned_at=datetime.now(), version=99)
    ((_, rows, _),) = ch.insert_calls
    assert rows[0]["version"] == 99


# ---- every retire site against a paused metadata copy ---------------------------------
# A touch (or any metadata copy) reads the live vector row, pauses, and writes read + 1
# after the retire. Each retire must be stamped above that, so the copy loses under FINAL.


class _SiteCH(_RMTCH):
    """FINAL fake that also answers the status-divergence scan and leaves every
    other loom.memory read empty."""

    async def query_all(self, sql, params=None):
        if "embeddings_status" in sql:
            return [{**_LIVE, "status": "superseded", "invalid_at": None}]
        return await super().query_all(sql, params)

    async def insert(self, table, rows, settings=None):
        await super().insert(table, rows, settings)


def _memory_row(**over: Any) -> Any:
    base = {
        "memory_id": "mid",
        **{c: _LIVE[c] for c in ("org", "namespace", "agent", "user_id", "session_id")},
        "memory_key": "k",
        "memory_type": "episodic",  # not searchable: no chunk side paths
        "value": "text",
        "content_sha256": sha256_value("text"),
        "confidence": 0.9,
        "version": 1,
        "tags": [],
        "entities": [],
        "pinned": False,
        "created_at": datetime(2026, 1, 1),
        "expires_at": None,
    }
    return M.MemoryRow(**(base | over))


async def _async(value: Any) -> Any:
    return value


def _patch_memory_io(mp: pytest.MonkeyPatch, ch: Any, row: Any) -> None:
    async def get_by_id(*_a, **_k):
        return row

    ch.remember([M.build_memory_version_row(row)])

    async def no_insert(rows, *_a, **_k):
        ch.remember(rows)
        if on_inserted := _k.get("on_inserted"):
            on_inserted()
        return None

    mp.setattr("server.memory.store.lifecycle.heads_by_ids_for_write", heads_from(get_by_id))
    mp.setattr("server.memory.store.lifecycle.insert_memory_versions", no_insert)
    mp.setattr("server.memory.store.insert_memory_versions", no_insert)
    mp.setattr("server.memory.store.insert_versions_over_heads", no_insert)
    mp.setattr("server.memory.store.embeddings._default_client", lambda: ch)
    mp.setattr("server.memory.store.lifecycle._default_client", lambda: ch)
    mp.setattr("server.memory.store.shared._default_client", lambda: ch)
    mp.setattr("server.core.ch.get_client", lambda: ch)


async def _site_delete(ch, mp):
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app import handlers

    async def get_by_key(*_a, **_k):
        return _memory_row()

    mp.setattr(handlers, "get_client", lambda: ch)
    mp.setattr("server.memory.store.get_by_key", get_by_key)
    pair_read_from(mp, get_by_key)
    await handlers.handle_memory_delete(
        MemoryDeleteInput(
            org="o", namespace="n", agent="a", user_id="u", session_id="s", memory_key="k"
        )
    )


async def _expiry(ch, mp, on_expire):
    from server.memory.app import expiry

    async def find(**_k):
        return [_memory_row(on_expire=on_expire, expires_at=datetime(2026, 1, 1))]

    mp.setattr("server.memory.store.find_expired_candidates", find)
    await expiry.run_pass()


async def _site_expiry_tombstone(ch, mp):
    await _expiry(ch, mp, "tombstone")


async def _site_expiry_anonymize(ch, mp):
    await _expiry(ch, mp, "anonymize")


async def _site_orphan_reconcile(ch, mp):
    from server.memory.workers import orphan_vector_reconcile

    await orphan_vector_reconcile.run_pass(ch=ch)


async def _site_sensitivity_high(ch, mp):
    from server.memory.app import sensitivity_sweep as sweep
    from server.memory.domain import protection
    from server.memory.store.sensitivity_sweep_sql import SORT_KEY

    async def relabelled(*_a, **_k):
        assert protection.exempt_now()  # a person's pin keeps no secret in search
        return 1

    async def scanned_head(keys, **_k):
        return {_KEY: _memory_row(memory_type="semantic")}

    mp.setattr("server.memory.store.insert_versions_over_heads", relabelled)
    mp.setattr("server.memory.store.memory_rows_by_identity_keys", scanned_head)
    await sweep.apply(
        [
            sweep.SweepCandidate(
                "mid", *_KEY, "high", ("credential",), dict(zip(SORT_KEY, _KEY, strict=True)), 1
            )
        ],
        ch=ch,
    )


async def _site_cascade(ch, mp):
    await M.tombstone_cascade_by_ids("o", ["mid"], when=datetime.now(), namespace="n", ch=ch)


async def _site_supersede(ch, mp):
    victim = {
        "memory_id": "mid",
        "superseded_by": "x",
        **dict(
            zip(
                ("org", "namespace", "agent", "user_id", "session_id", "memory_key"),
                _KEY,
                strict=True,
            )
        ),
    }
    await M.supersede_duplicates("o", [victim], namespace="n", ch=ch)


async def _site_consolidated_dependent(ch, mp):
    from server.memory.store import lifecycle

    summary = _memory_row(tags=["consolidated", "src:gone"])

    async def summaries(*_a, **_k):
        return {M.identity_key(summary): {"tags": summary.tags}}

    async def none_live(*_a, **_k):
        return set()

    mp.setattr(lifecycle, "consolidated_dependents_of", summaries)
    mp.setattr(lifecycle, "live_source_keys", none_live)

    async def heads(keys, **_k):
        return {k: summary for k in keys}

    mp.setattr(lifecycle, "memory_rows_by_identity_keys", heads)
    await M.downgrade_consolidated_dependents("o", "n", "gone", ch=ch)


async def _site_consolidate_merge(ch, mp):
    from server.memory.api.models_admin import MemoryConsolidateInput
    from server.memory.app import consolidate

    async def written(org, ids, update, **_k):
        update(_memory_row())  # the head each tombstone goes above
        return 1

    mp.setattr("server.memory.store.write_versions_by_ids", written)
    await consolidate._retire_merged(
        ch,
        MemoryConsolidateInput(org="o", namespace="n", agent="a", user_id="u", session_id="s"),
        [{"memory_id": "mid", "namespace": "n", "memory_key": "k", "session_id": "s"}],
        canonical_key="canon",
        now_naive=datetime.now(),
        namespace="n",
    )


async def _site_status_reject(ch, mp):
    row = M.build_memory_version_row(_memory_row(), version=M.next_version(), status="rejected")
    await M.mirror_status_to_embeddings([row], ch=ch)


async def _site_reconcile_status(ch, mp):
    await M.reconcile_embedding_status("o", "n", dry_run=False, ch=ch)


async def _site_demote(ch, mp):
    from server.memory.api.models_lifecycle import MemoryDemoteInput
    from server.memory.app import promote
    from server.memory.store import shared

    async def fetch(*_a, **_k):
        return {
            "tombstoned_at": None,
            "reversible_until": None,
            "value": "v",
            "memory_type": "semantic",
            "confidence": 1.0,
            "promoted_from": [],
            "promotion_event": "",
            "promoted_from_candidate_id": "",
            "promoted_by": "",
            "rationale": "",
            "promoted_at": datetime.now(),
            "version": 1,
        }

    async def no_insert(*_a, **_k):
        return None

    mp.setattr(shared, "fetch_shared", fetch)
    mp.setattr(shared, "insert_shared_row", no_insert)
    await promote.handle_memory_demote(MemoryDemoteInput(org="o", namespace="n", memory_key="k"))


async def _site_move(ch, mp):
    from server.memory.app import move

    await move._redirect_source(_memory_row(), "dest", ch)


async def _site_dedup_collapse(ch, mp):
    from server.memory.api.models_graph import MemoryDedupCollapseInput
    from server.memory.app import dedup

    ch.remember([M.build_memory_version_row(_memory_row(), status="duplicate")])
    pair = SimpleNamespace(agent="a", user_id="u", session_id="s", memory_key="k", duplicate_of="c")

    async def pairs(*_a, **_k):
        return [pair]

    async def canon(*_a, **_k):
        return [SimpleNamespace(canonical_id="c", memory_key="kc")]

    mp.setattr("server.memory.store.find_duplicate_pairs", pairs)
    mp.setattr("server.memory.store.canonical_rows_by_ids", canon)
    await dedup.handle_memory_dedup_collapse(
        MemoryDedupCollapseInput(org="o", namespace="n", dry_run=False)
    )


async def _site_retire_vectors(ch, mp):
    # bulk_set, namespace.rollback, memory.set and update_by_id retire through this
    await M.retire_vectors_for_keys([(_KEY, M.next_version())], ch=ch)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "site",
    [
        _site_delete,
        _site_expiry_tombstone,
        _site_expiry_anonymize,
        _site_orphan_reconcile,
        _site_sensitivity_high,
        _site_cascade,
        _site_supersede,
        _site_consolidated_dependent,
        _site_consolidate_merge,
        _site_status_reject,
        _site_reconcile_status,
        _site_demote,
        _site_move,
        _site_dedup_collapse,
        _site_retire_vectors,
    ],
)
async def test_every_retire_outranks_a_paused_metadata_copy(site, monkeypatch) -> None:
    ch = _SiteCH()
    read = {**_LIVE, "created_at": datetime(2026, 1, 1), "version": M.next_version()}
    ch.emb.append(read)
    _patch_memory_io(monkeypatch, ch, _memory_row())
    await site(ch, monkeypatch)
    assert len(ch.emb) > 1, "the site wrote no retire"
    ch.emb.append({**read, "version": M.reemit_version(read)})  # the paused touch lands
    assert [r for r in ch.live_emb() if r["status"] in ("active", "conflicted")] == []


@pytest.mark.asyncio
async def test_a_vector_written_during_the_deletes_read_is_retired(monkeypatch) -> None:
    """memory.delete draws its version after its strong read, so a stub fill that
    lands during the read is below it and retired with the key."""
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app import handlers

    ch = _SiteCH()
    _patch_memory_io(monkeypatch, ch, _memory_row())

    async def get_by_key(*_a, **_k):
        ch.emb.append({**_LIVE, "version": M.next_version()})  # lands mid-read
        return _memory_row()

    monkeypatch.setattr(handlers, "get_client", lambda: ch)
    monkeypatch.setattr("server.memory.store.get_by_key", get_by_key)
    await handlers.handle_memory_delete(
        MemoryDeleteInput(
            org="o", namespace="n", agent="a", user_id="u", session_id="s", memory_key="k"
        )
    )
    assert ch.live_emb() == []


@pytest.mark.copy_head_check
@pytest.mark.asyncio
async def test_a_copy_under_a_high_or_deleted_head_is_retired_above_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy that read its head before a 'high' write landed re-reads the head after
    its insert and tombstones each copied row one above itself; a deleted head counts
    on a sequential read. Copies under a plain or profile head, tombstones, dim-0 rows
    and shared-scope rows are left alone."""
    inserted: list[dict[str, Any]] = []

    async def _heads(ch: Any, keys: Any, sequential: bool) -> dict[Any, str]:
        return {k: ("high" if k[5] == "hi" else "") for k in keys if k[5] != "gone"}

    async def _insert(rows: Any, **_k: Any) -> Any:
        inserted.extend(rows)
        return rows

    monkeypatch.setattr(M.embeddings, "_head_sensitivity", _heads)
    monkeypatch.setattr(M.embeddings, "insert_embedding_rows", _insert)
    monkeypatch.setattr("server.memory.store.sql.read_your_writes_enabled", lambda: True)
    base = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", "session_id": "s"}
    live = {"embedding_dim": 3, "scope": "private"}
    rows = [
        {**base, **live, "memory_key": "hi", "version": 10},
        {**base, **live, "memory_key": "hi", "version": 12},
        {**base, **live, "memory_key": "plain", "version": 10},
        {**base, **live, "memory_key": "gone", "version": 7},
        {**base, "memory_key": "stub", "version": 7, "embedding_dim": 0, "scope": "private"},
        {**base, "memory_key": "sh", "version": 7, "embedding_dim": 3, "scope": "shared"},
        {**base, **live, "memory_key": "tomb", "version": 7, "tombstoned_at": datetime(2026, 1, 1)},
    ]
    assert await M.retire_copies_under_unembedded_heads(rows, ch=object()) == 3
    assert sorted((r["memory_key"], r["version"]) for r in inserted) == [
        ("gone", 9),
        ("hi", 12),
        ("hi", 14),
    ]
    assert all(r["tombstoned_at"] is not None for r in inserted)


@pytest.mark.copy_head_check
@pytest.mark.asyncio
async def test_a_failed_head_recheck_is_logged_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(*_a: Any, **_k: Any) -> dict[Any, str]:
        raise RuntimeError("replica down")

    monkeypatch.setattr(M.embeddings, "_head_sensitivity", _boom)
    row = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", "session_id": "s"}
    row |= {"memory_key": "k", "version": 1, "embedding_dim": 3, "scope": "private"}
    assert await M.retire_copies_under_unembedded_heads([row], ch=object()) == 0


async def _delete_by_mirror(ch: Any, version: int) -> int:
    row = {**_LIVE, "status": "tombstoned", "tombstoned_at": datetime(2026, 1, 1)}
    return await M.mirror_status_to_embeddings([{**row, "version": version}], ch=ch)


async def _delete_by_retirement(ch: Any, version: int) -> int:
    return await M.retire_vectors_for_keys([(_KEY, version)], ch=ch)


@pytest.mark.copy_head_check
@pytest.mark.parametrize("deletion", [_delete_by_mirror, _delete_by_retirement])
@pytest.mark.parametrize(
    "head, left", [(None, 0), ("high", 0), ("", 1)], ids=["deleted", "high", "served"]
)
@pytest.mark.asyncio
async def test_a_deletion_reads_whose_a_vector_above_its_version_is(
    deletion: Any, head: str | None, left: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a deletion leaves a deleted row's vector that a copy carried above its
    version, retires a newer write's, or takes a missing head for a deleted one from a read
    that is not sequentially consistent: the deletion's own reads are, whatever the setting."""
    sequential: list[bool] = []

    async def heads(_ch: Any, keys: Any, consistent: bool) -> dict[Any, str]:
        sequential.append(consistent)
        return {} if head is None else dict.fromkeys(keys, head)

    monkeypatch.setattr(M.embeddings, "_head_sensitivity", heads)
    monkeypatch.setattr("server.memory.store.sql.read_your_writes_enabled", lambda: False)
    ch = _RMTCH()
    ch.emb.append({**_LIVE, "version": 50})
    # Nothing under its version; `memory.clear` answers this count, the vector retired too.
    assert await deletion(ch, 30) == (0 if deletion is _delete_by_mirror else 1 - left)
    assert len(ch.live_emb()) == left
    assert sequential == [True]


@pytest.mark.copy_head_check
@pytest.mark.parametrize("deletion", [_delete_by_mirror, _delete_by_retirement])
@pytest.mark.asyncio
async def test_a_deletion_above_every_vector_reads_no_head(
    deletion: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a deletion with no vector above it pays a read of its keys' heads."""

    asked: list[Any] = []

    async def heads(keys: Any, **_k: Any) -> dict[Any, str]:
        asked.extend(keys)
        return {}

    monkeypatch.setattr(M.embeddings, "head_sensitivities", heads)
    ch = _RMTCH()
    ch.emb.append({**_LIVE, "version": 20})
    assert await deletion(ch, 30) == 1
    assert ch.live_emb() == [] and asked == []


@pytest.mark.copy_head_check
@pytest.mark.asyncio
async def test_a_status_mirror_asks_nothing_of_a_newer_writes_vector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a mirror that deletes nothing reads a head for a vector it leaves alone."""

    asked: list[Any] = []

    async def heads(keys: Any, **_k: Any) -> dict[Any, str]:
        asked.extend(keys)
        return {}

    monkeypatch.setattr(M.embeddings, "head_sensitivities", heads)
    ch = _RMTCH()
    ch.emb.append({**_LIVE, "version": 50})
    superseded = {**_LIVE, "status": "superseded", "version": 30}
    assert await M.mirror_status_to_embeddings([superseded], ch=ch) == 0
    assert len(ch.live_emb()) == 1 and asked == []


@pytest.mark.copy_head_check
@pytest.mark.asyncio
async def test_a_verdicts_copy_of_a_deleted_memorys_vector_is_retired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a verdict that lands after the memory's deletion leaves its copy of the
    vector live where reads are not sequentially consistent by default."""

    async def no_heads(_ch: Any, _keys: Any, _consistent: bool) -> dict[Any, str]:
        return {}

    monkeypatch.setattr(M.embeddings, "_head_sensitivity", no_heads)
    monkeypatch.setattr("server.memory.store.sql.read_your_writes_enabled", lambda: False)
    ch = _RMTCH()
    ch.emb.append({**_LIVE, "content_sha256": sha256_value("text")})
    ch.remember([_judged_memory_row()])
    await M.mirror_status_to_embeddings([_judged_memory_row()], ch=ch, judged=True)
    assert ch.live_emb() == []


@pytest.mark.asyncio
async def test_a_deletion_by_key_reads_its_vectors_sequentially() -> None:
    """Fails when the retirement of a deleted key's vectors can miss one written just before
    on another replica: neither its writer nor the deletion would then retire it. A copy that
    deletes nothing keeps its plain read."""
    asked: list[str] = []

    class _CH(_RMTCH):
        async def query_all(self, sql: str, params: Any = None) -> list[Any]:
            asked.append(sql)
            return []

    await M.retire_vectors_for_keys([(_KEY, 30)], ch=_CH())
    vectors = [sql for sql in asked if "loom.memory_embeddings" in sql]
    assert len(vectors) == 1 and "select_sequential_consistency" in vectors[0]
    asked.clear()
    await M.reemit_embedding_rows_for_keys([(_KEY, {"expires_at": None})], ch=_CH())
    assert "select_sequential_consistency" not in asked[0]


@pytest.mark.parametrize("site", ["restamp", "dim0_repair", "reindex_same_value"])
@pytest.mark.asyncio
async def test_every_vector_copy_site_rechecks_its_head(site: str, monkeypatch) -> None:
    """Each site that copies live vector rows runs the post-copy head re-check on what
    it inserted; dropping the call from any of them fails here."""
    from types import SimpleNamespace

    from server.memory.store import embeddings, integrity

    checked: list[list[dict[str, Any]]] = []

    async def _check(rows: Any, **_k: Any) -> int:
        checked.append(list(rows))
        return 0

    async def _insert(rows: Any, **_k: Any) -> Any:
        return rows

    monkeypatch.setattr(embeddings, "retire_copies_under_unembedded_heads", _check)
    monkeypatch.setattr(embeddings, "insert_embedding_rows", _insert)
    monkeypatch.setattr(M, "retire_copies_under_unembedded_heads", _check)
    monkeypatch.setattr(M, "insert_embedding_rows", _insert)
    row = {**_LIVE, "version": 5}
    if site == "restamp":
        await M.restamp_embedding_rows([row], status="duplicate", version=9, ch=object())
    elif site == "dim0_repair":
        await integrity.repair_dim0_rows(
            [{**row, "embedding_dim": 0, "embedding": [0.1, 0.2, 0.3]}], ch=object()
        )
    else:
        from server.memory.app import ops

        async def _heads(keys: Any, **_k: Any) -> dict[Any, Any]:
            return {
                k: SimpleNamespace(memory_type="semantic", sensitivity="", version=8) for k in keys
            }

        async def _mirror(keys: Any, **_k: Any) -> list[dict[str, Any]]:
            ident = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
            return [
                {
                    **{c: row[c] for c in ident},
                    "content_excerpt": "same",
                    "memory_type": "semantic",
                    "created_at": datetime(2026, 1, 1),
                    "version": 8,
                }
            ]

        monkeypatch.setattr(M, "memory_rows_by_identity_keys", _heads)
        monkeypatch.setattr(M, "memory_mirror_rows_for_keys", _mirror)
        read = {**row, "memory_version": 5, "content_excerpt": "same", "memory_type": "semantic"}
        await ops._recheck_reindexed_heads([read], [row], ch=object(), model="fake")
    assert checked and checked[0][0]["memory_key"] == row["memory_key"]


@pytest.mark.asyncio
async def test_the_live_read_is_chunked_and_can_be_sequential() -> None:
    """fence_high re-reads the live vectors of every key it fenced (a rollback can pass
    20,000): one statement per 500 keys, sequentially consistent when asked."""
    calls: list[tuple[int, str]] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[Any]:
            calls.append((len(params["k"]), sql))
            return []

    keys = [("o", "n", "a", "u", "s", f"k{i}") for i in range(1203)]
    await M.live_rows_for_keys(keys, ch=_CH(), sequential=True)
    assert [n for n, _ in calls] == [500, 500, 203]
    assert all("select_sequential_consistency" in sql for _, sql in calls)


def _judged_memory_row() -> dict[str, Any]:
    # A deferred verdict lands at the judged write's version + 1 (`conflicts.judged_write`).
    return {
        **_LIVE,
        "content_sha256": sha256_value("text"),
        "status": "duplicate",
        "version": _LIVE["version"] + 1,
    }


@pytest.mark.asyncio
async def test_a_judged_mirror_outranks_a_metadata_copy_that_landed_first() -> None:
    """Entity sync re-emitted write V's vector at V + 1 before the settle: the
    verdict's mirror must not tie with it or skip it."""
    ch = _RMTCH()
    ch.emb += [
        {**_LIVE, "content_sha256": sha256_value("text")},
        {**_LIVE, "content_sha256": sha256_value("text"), "version": _LIVE["version"] + 1},
    ]
    ch.remember([_judged_memory_row()])
    await M.mirror_status_to_embeddings([_judged_memory_row()], ch=ch, judged=True)
    (live,) = ch.live_emb()
    assert live["status"] == "duplicate"


@pytest.mark.asyncio
async def test_a_judged_mirror_outranks_a_metadata_copy_that_lands_after() -> None:
    ch = _RMTCH()
    ch.emb.append({**_LIVE, "content_sha256": sha256_value("text")})
    ch.remember([_judged_memory_row()])
    await M.mirror_status_to_embeddings([_judged_memory_row()], ch=ch, judged=True)
    # A copy that read write V before the mirror landed writes V + 1, still active.
    ch.emb.append(
        {**_LIVE, "content_sha256": sha256_value("text"), "version": _LIVE["version"] + 1}
    )
    (live,) = ch.live_emb()
    assert live["status"] == "duplicate"


@pytest.mark.asyncio
async def test_a_judged_mirror_leaves_a_newer_revisions_vector_alone() -> None:
    ch = _RMTCH()
    newer = {**_LIVE, "content_sha256": sha256_value("old"), "version": M.next_version()}
    ch.emb += [{**_LIVE, "content_sha256": sha256_value("text")}, newer]
    assert await M.mirror_status_to_embeddings([_judged_memory_row()], ch=ch, judged=True) == 0
    (live,) = ch.live_emb()
    assert live["content_sha256"] == sha256_value("old") and live["status"] == "active"


@pytest.mark.asyncio
async def test_a_judged_mirror_leaves_a_vector_a_supersede_hid_meanwhile() -> None:
    """Another write's refines verdict superseded A between the settle's memory row
    and its mirror: the retire stands, A does not come back into search."""
    ch = _RMTCH()
    retired = {
        **_LIVE,
        "content_sha256": sha256_value("text"),
        "status": "superseded",
        "version": M.next_version(),
    }
    ch.emb += [{**_LIVE, "content_sha256": sha256_value("text")}, retired]
    assert await M.mirror_status_to_embeddings([_judged_memory_row()], ch=ch, judged=True) == 0
    (live,) = ch.live_emb()
    assert live["status"] == "superseded"


@pytest.mark.asyncio
async def test_a_reject_copies_only_rows_of_the_heads_hash() -> None:
    """A row of older text, or with no hash (which may hold older text too), is retired
    with no text at the reject's version, as is every row of a redacted head (no hash
    given); a row at or above that version is a newer write's and is left alone."""
    own, redacted = ("o", "n", "a", "u", "s", "k"), ("o", "n", "a", "u", "s2", "k")
    ch = _VectorsCH(
        [
            {**_LIVE, "content_sha256": sha256_value("old")},
            {**_LIVE, "embedding_model": "m2", "content_sha256": sha256_value("text")},
            {**_LIVE, "embedding_model": "m3", "content_sha256": ""},
            {
                **_LIVE,
                "embedding_model": "m4",
                "content_sha256": sha256_value("secret"),
                "version": 99,
            },
            {
                **_LIVE,
                "embedding_model": "m5",
                "content_sha256": sha256_value("text"),
                "version": 99,
            },
            {**_LIVE, "session_id": "s2", "content_sha256": sha256_value("text")},
        ],
        [],
    )
    ch.heads[own].update(status="rejected", version=50)
    assert (
        await M.reject_embedding_rows(
            [(own, 50, sha256_value("text")), (redacted, 50, None)], ch=ch
        )
        == 4
    )
    # One read for the hashed key, and one for the redacted key that fetches no text.
    vector_reads = [
        (sql, params) for sql, params in ch.query_all_calls if "FROM loom.memory_embeddings" in sql
    ]
    fetched = {params["s"][0]: _selected(sql) for sql, params in vector_reads}
    assert len(vector_reads) == 2 and sorted(fetched) == ["s", "s2"]
    assert len([sql for sql, _ in ch.query_all_calls if "FROM loom.memory FINAL" in sql]) == 2
    assert sorted(fetched["s2"]) == sorted(
        [
            "org",
            "namespace",
            "agent",
            "user_id",
            "session_id",
            "scope",
            "embedding_model",
            "memory_key",
            "created_at",
            "version",
        ]
    )
    rows = [r for _, inserted, _ in ch.insert_calls for r in inserted]
    written = {(r["session_id"], r["embedding_model"]): r for r in rows}
    assert sorted(written) == [("s", "m"), ("s", "m2"), ("s", "m3"), ("s2", "m")]
    assert written[("s", "m2")]["status"] == "rejected" and written[("s", "m2")]["version"] == 50
    assert written[("s", "m2")]["content_excerpt"] == "text"
    for k in (("s", "m"), ("s", "m3"), ("s2", "m")):
        tomb = written[k]
        assert (tomb["version"], tomb["content_excerpt"], tomb["embedding"]) == (50, "", [])
        assert tomb["tombstoned_at"] is not None


@pytest.mark.asyncio
async def test_a_reject_lands_above_a_head_from_a_clock_ahead(monkeypatch) -> None:
    """Under Postgres a head written on a replica whose clock is a second ahead would keep
    a reject drawn here below it, unrejected and served: the reject goes above it."""
    from server.core import pg
    from server.memory.store import lifecycle, pg_memory, pg_publish

    ahead = M.next_version() + 10**9
    head = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", "session_id": "s"}
    committed: list[dict[str, Any]] = []

    async def _heads(*_: object) -> list[dict[str, Any]]:
        return [{**head, "memory_key": "k", "version": ahead}]

    async def _commit(rows: Any, **_: object) -> pg_memory.Committed:
        committed.extend(rows)
        return pg_memory.Committed(
            rows=rows, audits=[], seqs=[], targets=[0], deadline=time.monotonic() + 30
        )

    async def _nothing(*_: object, **__: object) -> None:
        return None

    monkeypatch.setattr(pg_memory, "live_heads_of", _heads)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(lifecycle, "check_memory_rows", lambda rows: None)
    monkeypatch.setattr(lifecycle, "_hydrate", _Head)
    monkeypatch.setattr(lifecycle, "build_memory_version_row", lambda h, **o: {**h, **o})
    monkeypatch.setattr(pg_publish, "commit", _commit)
    monkeypatch.setattr(pg_publish, "publish", _nothing)
    monkeypatch.setattr(lifecycle, "_status_vectors", _nothing)
    await lifecycle._reject_heads("o", "n", "a", "u", "k", "spam", ch=_RMTCH())
    assert [r["version"] for r in committed] == [ahead + 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("moves", [1, 3])
async def test_a_reject_over_a_head_that_moved_reads_it_again(monkeypatch, moves: int) -> None:
    """A write between the reject's read and its commit refuses the commit; the reject
    reads the heads again and rejects the newer one, or answers contended when every
    round moves."""
    from server.core import pg
    from server.memory.store import lifecycle, pg_memory, pg_publish

    head = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", "session_id": "s"}
    reads: list[int] = []
    committed: list[int] = []

    async def _heads(*_: object) -> list[dict[str, Any]]:
        reads.append(len(reads) + 1)
        return [{**head, "memory_key": "k", "version": 10 * len(reads)}]

    async def _commit(rows: Any, **_: object) -> pg_memory.Committed:
        if len(reads) <= moves:
            raise pg_memory.HeadMoved()
        committed.extend(int(r["version"]) for r in rows)
        return pg_memory.Committed(
            rows=rows, audits=[], seqs=[], targets=[0], deadline=time.monotonic() + 30
        )

    async def _nothing(*_: object, **__: object) -> int:
        return 0

    monkeypatch.setattr(pg_memory, "live_heads_of", _heads)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(lifecycle, "check_memory_rows", lambda rows: None)
    monkeypatch.setattr(lifecycle, "_hydrate", _Head)
    monkeypatch.setattr(lifecycle, "build_memory_version_row", lambda h, **o: {**h, **o})
    monkeypatch.setattr(lifecycle, "version_over", lambda h: h.version + 1)
    monkeypatch.setattr(lifecycle, "_status_vectors", _nothing)
    monkeypatch.setattr(pg_publish, "commit", _commit)
    monkeypatch.setattr(pg_publish, "publish", _nothing)
    if moves >= 3:
        with pytest.raises(pg_memory.AdmissionContendedError):
            await lifecycle._reject_heads("o", "n", "a", "u", "k", "spam", ch=_RMTCH())
        assert committed == []
    else:
        assert len(await lifecycle._reject_heads("o", "n", "a", "u", "k", "spam", ch=_RMTCH())) == 1
        assert reads == [1, 2] and committed == [21]


@pytest.mark.asyncio
async def test_a_merge_retires_only_the_rows_still_holding_the_text_it_read(monkeypatch) -> None:
    """A merged-from key rewritten, pinned or locked since the cluster read is not the
    merge's to retire: it stays, and so do its vectors."""
    from server.memory.api.models_admin import MemoryConsolidateInput
    from server.memory.app import consolidate

    retired: list[str] = []
    asked: dict[str, Any] = {}

    async def written(org, ids, update, *, skip, strong, **_k):
        asked["strong"] = strong
        heads = [
            _memory_row(memory_id="m-same", content_sha256=sha256_value("text")),
            _memory_row(memory_id="m-rewritten", content_sha256=sha256_value("old")),
            _memory_row(memory_id="m-pinned", content_sha256=sha256_value("text"), pinned=True),
            _memory_row(
                memory_id="m-locked", content_sha256=sha256_value("text"), lock_mode="no_delete"
            ),
        ]
        rows = [update(h) for h in heads if not skip(h)]
        return len(rows)

    async def tombstone(*a, **k):
        retired.append(a[5])

    async def no_chunks(**_k):
        return None

    monkeypatch.setattr("server.memory.store.write_versions_by_ids", written)
    monkeypatch.setattr("server.memory.store.tombstone_embeddings_for_key", tombstone)
    monkeypatch.setattr("server.memory.app.set_chunks.tombstone_set_chunks_fail_open", no_chunks)
    await consolidate._retire_merged(
        object(),
        MemoryConsolidateInput(org="o", namespace="n", agent="a", user_id="u", session_id="s"),
        [
            {
                "memory_id": "m-same",
                "namespace": "n",
                "memory_key": "k-same",
                "content_sha256": sha256_value("text"),
            },
            {
                "memory_id": "m-rewritten",
                "namespace": "n",
                "memory_key": "k-rewritten",
                "content_sha256": sha256_value("text"),
            },
            {
                "memory_id": "m-pinned",
                "namespace": "n",
                "memory_key": "k-pinned",
                "content_sha256": sha256_value("text"),
            },
            {
                "memory_id": "m-locked",
                "namespace": "n",
                "memory_key": "k-locked",
                "content_sha256": sha256_value("text"),
            },
        ],
        canonical_key="canon",
        now_naive=datetime.now(),
        namespace="n",
    )
    assert asked["strong"] is True and retired == ["k-same"]


@pytest.mark.asyncio
@pytest.mark.parametrize("as_bytes", [False, True])
async def test_a_copy_of_one_content_leaves_another_versions_vectors_alone(as_bytes: bool) -> None:
    """`of_content` copies only the rows of the head's hash: a row of another version's
    text, which a redaction may be purging, is not carried forward."""
    ch = _SiteCH()
    digest = sha256_value("text")
    raw_digest = digest.encode() if as_bytes else digest
    ch.emb.append({**_LIVE, "content_sha256": raw_digest, "version": 10})
    ch.emb.append(
        {**_LIVE, "embedding_model": "m2", "content_sha256": sha256_value("old"), "version": 10}
    )
    ch.remember([M.build_memory_version_row(_memory_row(), status="conflicted", version=20)])
    n = await M.reemit_embedding_rows_for_keys(
        [(_KEY, {"status": "conflicted", "version": 20})],
        ch=ch,
        of_content={_KEY: digest},
    )
    assert n == 1
    copied = [r for r in ch.emb if r["version"] == 20]
    assert [r["content_sha256"] for r in copied] == [raw_digest]
