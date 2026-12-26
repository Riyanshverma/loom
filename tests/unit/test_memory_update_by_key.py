"""memory.update: a key-addressed update.

The key resolves namespace-wide unless narrowed by identity; one live row
takes the update_by_id write path, none answers not_found, several answer
409 AMBIGUOUS_KEY with the candidates; the hash precondition passes through.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core import pg_lease
from server.core.errors import ValidationError
from server.core.hashing import served_content_sha256
from server.memory.api.models_crud import (
    MemoryAmendInput,
    MemoryUpdateByIdInput,
    MemoryUpdateInput,
    MemoryValiditySpan,
)
from server.memory.app import amend
from server.memory.app import handlers as mem_handlers
from server.memory.app import restore as _restore_mod
from server.memory.app import stack as _stack_mod
from server.memory.app import update as update_mod
from server.memory.domain.conflicts import ConflictResult
from server.memory.domain.embed_text import _build_embed_text
from server.memory.domain.excerpt import build_excerpt
from server.memory.domain.past_time import decide
from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.store import MemoryRow, conflict_candidates
from server.memory.store.conflict_candidates import PinnedHolder
from tests.unit.memory_store import one_holder

_NOW = datetime.now(UTC).replace(tzinfo=None)
_ID_A = "22222222-2222-2222-2222-222222222222"
_ID_B = "33333333-3333-3333-3333-333333333333"


def _row(**overrides: Any) -> MemoryRow:
    base: dict[str, Any] = {
        "memory_id": _ID_A,
        "org": "test",
        "namespace": "personal",
        "agent": "cursor",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "deploy_day",
        "memory_type": "semantic",
        "value": "Deploys happen on Tuesday",
        "confidence": 0.8,
        "version": 100,
        "pinned": False,
        "created_at": _NOW - timedelta(days=30),
        "expires_at": None,
        "entities": [],
    }
    base.update(overrides)
    return MemoryRow(**base)


class _StubCH:
    def __init__(self, candidates: list[dict[str, Any]]) -> None:
        self.candidates = candidates
        self.inserts: list[Any] = []
        self.queries: list[tuple[str, dict[str, Any]]] = []
        self.head: MemoryRow | None = None

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserts.append((table, rows))

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        self.queries.append((sql, dict(params or {})))
        if "FROM loom.memory_refusals" in sql:
            return []
        if "FROM loom.memory FINAL" in sql and "PREWHERE (org, namespace" in sql:
            from server.memory.store import build_memory_version_row, identity_key

            heads = (
                {}
                if self.head is None
                else {identity_key(self.head): build_memory_version_row(self.head)}
            )
            for table, rows in self.inserts:
                if table == "loom.memory":
                    heads.update({identity_key(row): row for row in rows})
            return [heads[key] for key in params["keys"] if key in heads]
        return list(self.candidates)

    async def execute(self, *_: Any, **__: Any) -> None:
        return None


def _cand(memory_id: str, agent: str = "cursor", version: int = 100) -> dict[str, Any]:
    return {
        "memory_id": memory_id,
        "agent": agent,
        "user_id": "-",
        "session_id": "-",
        "version": version,
        "status": "active",
    }


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch):
    def _wire(candidates: list[dict[str, Any]], row: MemoryRow | None) -> _StubCH:
        ch = _StubCH(candidates)
        ch.head = row
        monkeypatch.setattr(mem_handlers, "get_client", lambda: ch)
        monkeypatch.setattr(_stack_mod, "get_client", lambda: ch)
        monkeypatch.setattr(_restore_mod, "get_client", lambda: ch)
        monkeypatch.setattr("server.memory.app.write.get_client", mem_handlers.get_client)
        monkeypatch.setattr("server.memory.app.update.get_client", mem_handlers.get_client)

        async def _get_by_id(memory_id: str, **_: Any) -> MemoryRow | None:
            return row if row is not None and memory_id == row.memory_id else None

        monkeypatch.setattr("server.memory.store.get_by_id", _get_by_id)

        monkeypatch.setattr("server.memory.store.namespaces_of_id", one_holder)

        # The conditional write's key lock, held in process memory.
        from tests.unit.claims_fake import memory_claims

        memory_claims(monkeypatch)

        async def _enforce(**_: Any) -> None:
            return None

        monkeypatch.setattr("server.memory.app.blacklist_guard.enforce_on_insert", _enforce)

        # The shared write path checks the new value for
        # conflicts and runs same-key supersession; keep both inert here.
        from server.memory.app import conflicts as cf
        from server.memory.app import key_supersession as ks

        async def _clear(**_: Any) -> ConflictResult:
            return ConflictResult(verdict="clear", peers=[])

        async def _zero(**_: Any) -> int:
            return 0

        monkeypatch.setattr(cf, "check_on_commit", _clear)
        monkeypatch.setattr(ks, "supersede_same_key_rows", _zero)
        return ch

    return _wire


@pytest.mark.asyncio
async def test_one_live_row_is_updated_through_the_shared_write_path(wired) -> None:
    ch = wired([_cand(_ID_A)], _row())
    out = await update_mod.handle_memory_update(
        MemoryUpdateInput(
            org="test",
            namespace="personal",
            memory_key="deploy_day",
            value="Deploys happen on Thursday",
            confidence=0.95,
            reason="user corrected it",
        )
    )
    assert out.updated and out.memory_id == _ID_A and out.memory_key == "deploy_day"
    assert out.new_version > 100 and out.content_sha256 and out.reason == ""
    table, rows = ch.inserts[0]
    assert table == "loom.memory"
    written = rows[0]
    assert written["value"] == '"Deploys happen on Thursday"'
    assert written["memory_id"] == _ID_A  # identity preserved, version bumped
    assert written["confidence"] == 0.95
    # The resolver asked namespace-wide: no identity predicate without a caller value.
    sql, params = ch.queries[0]
    assert "memory_key = {key:String}" in sql and "agent =" not in sql
    assert params == {"org": "test", "key": "deploy_day", "ls_t0": "personal"}
    assert "status IN ('active', 'duplicate', 'conflicted')" in sql


@pytest.mark.asyncio
async def test_an_update_goes_above_a_head_written_ahead_of_this_clock(wired) -> None:
    from server.memory.store.rows import next_version

    ahead = next_version() + 15 * 60 * 10**9  # a replica whose clock runs 15 min ahead
    ch = wired([_cand(_ID_A, version=ahead)], _row(version=ahead))
    out = await update_mod.handle_memory_update(
        MemoryUpdateInput(
            org="test", namespace="personal", memory_key="deploy_day", value="Thursday"
        )
    )
    _, rows = ch.inserts[0]
    assert out.new_version == rows[0]["version"] == ahead + 2
    # Its search document takes the same version.
    docs = [r for table, rs in ch.inserts if table == "loom.memory_embeddings" for r in rs]
    assert docs and {r["version"] for r in docs} == {ahead + 2}


@pytest.mark.asyncio
async def test_an_update_left_pending_still_follows_what_it_retired(
    wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    # committed under Postgres with its publication pending: the follow runs, then the 503
    from server.memory.app.auto_resolution import Follow

    wired([_cand(_ID_A)], _row())
    followed: list[Any] = []

    async def _pending(*_: Any, **__: Any) -> Any:
        return pg_lease.PublicationPending()

    async def _retires(
        org: str, existing: Any, value: str, tags: Any, ch: Any, policy: Any, follows: Any, **_: Any
    ):
        follows.append(Follow("loser-id", _ID_A))

    monkeypatch.setattr(update_mod, "_land_revision", _pending)
    monkeypatch.setattr(update_mod, "_revision_supersession", _retires)
    monkeypatch.setattr(update_mod, "follow_beside_response", lambda **kw: followed.append(kw))
    with pytest.raises(pg_lease.PublicationPending):
        await update_mod.handle_memory_update(
            MemoryUpdateInput(
                org="test", namespace="personal", memory_key="deploy_day", value="Thursday"
            )
        )
    assert [f["pairs"] for f in followed] == [[Follow("loser-id", _ID_A)]]


@pytest.mark.asyncio
async def test_no_live_row_answers_not_found_without_writing(wired) -> None:
    ch = wired([], None)
    out = await update_mod.handle_memory_update(
        MemoryUpdateInput(org="test", namespace="personal", memory_key="deploy_day", value="x")
    )
    assert out.updated is False and out.reason == "not_found" and out.memory_key == "deploy_day"
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_several_live_rows_answer_409_with_the_candidates(wired) -> None:
    ch = wired([_cand(_ID_B, agent="claude-code", version=200), _cand(_ID_A)], _row())
    with pytest.raises(HTTPException) as e:
        await update_mod.handle_memory_update(
            MemoryUpdateInput(org="test", namespace="personal", memory_key="deploy_day", value="x")
        )
    assert e.value.status_code == 409
    d = e.value.detail
    assert d["code"] == "AMBIGUOUS_KEY" and d["memory_key"] == "deploy_day"
    assert [c["memory_id"] for c in d["candidates"]] == [_ID_B, _ID_A]
    assert d["candidates"][0]["agent"] == "claude-code"
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_identity_fields_narrow_the_resolution(wired) -> None:
    ch = wired([_cand(_ID_A)], _row())
    out = await update_mod.handle_memory_update(
        MemoryUpdateInput(
            org="test",
            namespace="personal",
            memory_key="deploy_day",
            value="x",
            agent="cursor",
            session_id="s-1",
        )
    )
    assert out.updated
    sql, params = ch.queries[0]
    assert "agent = {agent:String}" in sql and "session_id = {session_id:String}" in sql
    assert "user_id =" not in sql  # "" = any
    assert params["agent"] == "cursor" and params["session_id"] == "s-1"


@pytest.mark.asyncio
async def test_hash_precondition_passes_through_to_the_write_path(wired) -> None:
    row = _row()
    ch = wired([_cand(_ID_A)], row)
    with pytest.raises(HTTPException) as e:
        await update_mod.handle_memory_update(
            MemoryUpdateInput(
                org="test",
                namespace="personal",
                memory_key="deploy_day",
                value="x",
                if_match_sha256="0" * 64,
            )
        )
    assert e.value.status_code == 409 and e.value.detail["code"] == "PRECONDITION_FAILED"
    assert e.value.detail["current_sha256"] == served_content_sha256(row.value)
    assert ch.inserts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["memory.update", "memory.update_by_id"])
async def test_a_stale_hash_over_a_high_row_is_refused_without_its_hash(wired, op: str) -> None:
    # A refusal leaves no audit row: the hash of a `high` row comes from a read by key.
    from server.memory.api.models_crud import MemoryUpdateByIdInput

    row = _row(sensitivity="high")
    ch = wired([_cand(_ID_A)], row)
    with pytest.raises(HTTPException) as e:
        if op == "memory.update":
            await update_mod.handle_memory_update(
                MemoryUpdateInput(
                    org="test",
                    namespace="personal",
                    memory_key="deploy_day",
                    value="x",
                    if_match_sha256="0" * 64,
                )
            )
        else:
            await update_mod.handle_memory_update_by_id(
                MemoryUpdateByIdInput(
                    org="test", memory_id=_ID_A, value="x", if_match_sha256="0" * 64
                )
            )
    assert e.value.status_code == 409 and e.value.detail["code"] == "PRECONDITION_FAILED"
    assert e.value.detail["current_sha256"] == ""
    assert served_content_sha256(row.value) not in e.value.detail["message"]
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_update_by_id_still_writes_through_the_shared_helper(wired) -> None:
    from server.memory.api.models_crud import MemoryUpdateByIdInput

    ch = wired([], _row())
    out = await update_mod.handle_memory_update_by_id(
        MemoryUpdateByIdInput(org="test", memory_id=_ID_A, value="edited")
    )
    assert out.updated and ch.inserts[0][1][0]["value"] == '"edited"'
    assert ch.inserts[0][1][0]["confidence"] == 0.8  # no confidence field → kept


def test_op_is_registered_writer_and_in_the_core_toolset() -> None:
    from server.operations.base import Role
    from server.operations.registry import ALL_OPERATIONS
    from server.operations.toolsets import _MCP_CORE_OPS
    from server.transport.mcp_descriptions import TOOL_DESCRIPTIONS

    op = next(o for o in ALL_OPERATIONS if o.name == "memory.update")
    # The handler writes the audit row (the test below); a transport row would
    # carry the value and fire on not_found too.
    assert op.required_role == Role.WRITER and not op.audit and not op.idempotent
    assert "memory.update" in _MCP_CORE_OPS
    assert "changed or got more specific" in TOOL_DESCRIPTIONS["memory.update"]


@pytest.mark.asyncio
async def test_an_update_that_writes_a_credential_is_labelled_high_and_leaves_search(
    wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    """memory.set never embeds a 'high' row (the missing embedding row is what keeps a
    credential out of every search leg); a revision that puts one into a plain row gets
    the same label, no embedding row, and the key's old embedding rows tombstoned."""
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_sensitivity_autodetect", True)
    ch = wired([_cand(_ID_A)], _row())
    dropped: list[tuple[str, int]] = []

    async def _retire(items, *, ch=None):
        dropped.extend((key[5], version) for key, version in items)
        return 1

    from server.memory.store import embeddings as embeddings_store

    monkeypatch.setattr(embeddings_store, "retire_vectors_for_keys", _retire)
    out = await update_mod.handle_memory_update(
        MemoryUpdateInput(
            org="test",
            namespace="personal",
            memory_key="deploy_day",
            value="deploy key sk-proj-test-ABCDEFGHIJKLMNOPQRSTUVWX0123",
        )
    )
    assert out.updated
    [written] = [r for t, rows in ch.inserts if t == "loom.memory" for r in rows]
    assert written["sensitivity"] == "high" and "sensitivity:high" in written["tags"]
    # the only embeddings row is the fence: no vector, no text, tombstoned at the new
    # row's version, so an older write's vector that lands late stays under it
    [fence] = [r for t, rows in ch.inserts if t == "loom.memory_embeddings" for r in rows]
    assert fence["embedding_dim"] == 0 and fence["content_excerpt"] == ""
    assert fence["tombstoned_at"] is not None and fence["version"] == written["version"]
    # at the new row's version, so a concurrent embedded write's newer vector survives
    assert dropped == [("deploy_day", written["version"])]


@pytest.mark.asyncio
async def test_update_announces_its_row_when_supersession_fails(
    wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The version row is in before the supersession runs: a failure there answers an
    error, and the memory.revised event is already in the outbox."""
    wired([_cand(_ID_A)], _row())
    announced: list[Any] = []

    async def _announce(changes: Any) -> None:
        announced.extend(changes)

    async def _supersede(**_: Any) -> int:
        raise RuntimeError("supersession insert failed")

    from server.memory.app import key_supersession as ks

    monkeypatch.setattr("server.memory.app.webhooks.announce", _announce)
    monkeypatch.setattr(ks, "supersede_same_key_rows", _supersede)
    with pytest.raises(RuntimeError, match="supersession"):
        await update_mod.handle_memory_update(
            MemoryUpdateInput(
                org="test",
                namespace="personal",
                memory_key="deploy_day",
                value="Deploys happen on Thursday",
            )
        )
    [(event, row)] = announced
    assert event == "memory.revised" and row["memory_id"] == _ID_A


@pytest.mark.asyncio
@pytest.mark.parametrize(("wrote", "shape"), [(True, "webhook"), (False, "")])
async def test_an_update_is_held_to_the_webhook_budget_only_when_it_wrote_outbox_rows(
    wired, monkeypatch: pytest.MonkeyPatch, wrote: bool, shape: str
) -> None:
    from server.observability.budget_shape import current_budget_shape, note_budget_shape

    wired([_cand(_ID_A)], _row())

    async def _announce(changes: Any) -> bool:
        return wrote

    monkeypatch.setattr("server.memory.app.webhooks.announce", _announce)
    note_budget_shape("")
    await update_mod.handle_memory_update(
        MemoryUpdateInput(
            org="test",
            namespace="personal",
            memory_key="deploy_day",
            value="Deploys happen on Thursday",
        )
    )
    assert current_budget_shape() == shape


@pytest.mark.asyncio
@pytest.mark.parametrize(("wrote", "shape"), [(True, "webhook"), (False, "")])
async def test_an_update_by_id_is_held_to_the_webhook_budget_only_when_it_wrote_outbox_rows(
    wired, monkeypatch: pytest.MonkeyPatch, wrote: bool, shape: str
) -> None:
    from server.memory.api.models_crud import MemoryUpdateByIdInput
    from server.observability.budget_shape import current_budget_shape, note_budget_shape

    wired([], _row())

    async def _announce(changes: Any) -> bool:
        return wrote

    monkeypatch.setattr("server.memory.app.webhooks.announce", _announce)
    note_budget_shape("")
    await update_mod.handle_memory_update_by_id(
        MemoryUpdateByIdInput(org="test", memory_id=_ID_A, value="edited")
    )
    assert current_budget_shape() == shape


@pytest.mark.asyncio
async def test_update_announces_its_row_when_the_high_fence_fails(
    wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The version row is in before the fence: a fence that fails answers an error, and
    the memory.revised event is already in the outbox."""
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_sensitivity_autodetect", True)
    ch = wired([_cand(_ID_A)], _row())
    announced: list[Any] = []

    async def _announce(changes: Any) -> None:
        announced.extend(changes)

    async def _fence(*_: Any, **__: Any) -> None:
        raise RuntimeError("fence insert failed")

    async def _retire(*_: Any, **__: Any) -> int:
        return 1

    from server.memory.store import embeddings as embeddings_store

    monkeypatch.setattr(embeddings_store, "retire_vectors_for_keys", _retire)
    monkeypatch.setattr("server.memory.app.webhooks.announce", _announce)
    monkeypatch.setattr(update_mod, "fence_high", _fence)
    with pytest.raises(RuntimeError, match="fence"):
        await update_mod.handle_memory_update(
            MemoryUpdateInput(
                org="test",
                namespace="personal",
                memory_key="deploy_day",
                value="deploy key sk-proj-test-ABCDEFGHIJKLMNOPQRSTUVWX0123",
            )
        )
    assert [t for t, _ in ch.inserts].count("loom.memory") == 1
    [(event, row)] = announced
    assert event == "memory.revised" and row["sensitivity"] == "high"


@pytest.mark.asyncio
async def test_update_fences_a_high_key_when_cancelled_during_the_write(
    wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deadline or a disconnect that cancels the write while its inserts run still
    writes the high fence: the version row may already be in."""
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_sensitivity_autodetect", True)
    wired([_cand(_ID_A)], _row())
    inserting = asyncio.Event()
    fenced: list[Any] = []

    async def _insert(*_: Any, **__: Any) -> None:
        __["on_send"]()
        inserting.set()
        await asyncio.Event().wait()

    async def _fence(keys: Any, **_: Any) -> None:
        fenced.extend(keys)

    async def _retire(*_: Any, **__: Any) -> int:
        return 1

    from server.memory.store import embeddings as embeddings_store

    monkeypatch.setattr(embeddings_store, "retire_vectors_for_keys", _retire)
    monkeypatch.setattr(update_mod, "insert_memory_versions", _insert)
    monkeypatch.setattr(update_mod, "fence_high", _fence)
    task = asyncio.create_task(
        update_mod.handle_memory_update(
            MemoryUpdateInput(
                org="test",
                namespace="personal",
                memory_key="deploy_day",
                value="deploy key sk-proj-test-ABCDEFGHIJKLMNOPQRSTUVWX0123",
            )
        )
    )
    await inserting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(fenced) == 1


def _audit_rows(ch: _StubCH) -> list[dict[str, Any]]:
    return [r for table, rows in ch.inserts if table == "loom.audit_log" for r in rows]


@pytest.fixture
def audited(wired, monkeypatch: pytest.MonkeyPatch):
    """`wired`, with the audit log going to the same stub and a bound request id."""
    from server.core.logging_config import request_id_var

    def _wire(candidates: list[dict[str, Any]], row: MemoryRow | None) -> _StubCH:
        ch = wired(candidates, row)
        monkeypatch.setattr("server.observability.audit.get_client", lambda: ch)
        return ch

    token = request_id_var.set("req-1")
    yield _wire
    request_id_var.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["memory.update", "memory.update_by_id"])
async def test_a_revision_leaves_one_hash_only_audit_row_in_the_rows_namespace(
    audited, op: str
) -> None:
    import json

    from server.memory.api.models_crud import MemoryUpdateByIdInput

    ch = audited([_cand(_ID_A)], _row(source_class="observed"))
    if op == "memory.update":
        out: Any = await update_mod.handle_memory_update(
            MemoryUpdateInput(
                org="test", namespace="personal", memory_key="deploy_day", value="Thursday"
            )
        )
    else:
        out = await update_mod.handle_memory_update_by_id(
            MemoryUpdateByIdInput(org="test", memory_id=_ID_A, value="Thursday")
        )
    assert out.updated
    [row] = _audit_rows(ch)
    assert row["event_type"] == op and row["org"] == "test" and row["namespace"] == "personal"
    assert row["request_id"] == "req-1"
    assert json.loads(row["subject"]) == {
        "memory_key": "deploy_day",
        "memory_id": _ID_A,
        "content_sha256": out.content_sha256,
        "source_class": "observed",
        "version": out.new_version,
        "verdict": "clear",
    }
    assert "Thursday" not in row["subject"]


@pytest.mark.asyncio
async def test_a_conditional_revision_audits_the_head_it_wrote_from(
    audited, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under if_match_sha256 the head is re-read under the key lock; the audit row
    describes that head's version, not the row read before the lock."""
    import json

    from server.memory.api.models_crud import MemoryUpdateByIdInput

    stale, head = _row(source_class="observed"), _row(source_class="derived")
    ch = audited([], head)  # the store holds the head the re-read returns
    reads = iter([stale, head])

    async def _get_by_id(memory_id: str, **_: Any) -> MemoryRow:
        return next(reads)

    monkeypatch.setattr("server.memory.store.get_by_id", _get_by_id)
    out = await update_mod.handle_memory_update_by_id(
        MemoryUpdateByIdInput(
            org="test",
            memory_id=_ID_A,
            value="Thursday",
            if_match_sha256=served_content_sha256(stale.value),
        )
    )
    assert out.updated
    [row] = _audit_rows(ch)
    assert json.loads(row["subject"])["source_class"] == "derived"


@pytest.mark.asyncio
async def test_a_revision_that_fails_after_its_version_lands_is_still_audited(
    audited, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import key_supersession as ks

    ch = audited([_cand(_ID_A)], _row())

    async def _supersede(**_: Any) -> int:
        raise RuntimeError("supersession insert failed")

    monkeypatch.setattr(ks, "supersede_same_key_rows", _supersede)
    with pytest.raises(RuntimeError, match="supersession"):
        await update_mod.handle_memory_update(
            MemoryUpdateInput(org="test", namespace="personal", memory_key="deploy_day", value="x")
        )
    [row] = _audit_rows(ch)
    assert row["event_type"] == "memory.update"


@pytest.mark.asyncio
async def test_an_update_that_finds_no_row_leaves_no_audit_row(audited) -> None:
    from server.memory.api.models_crud import MemoryUpdateByIdInput

    ch = audited([], None)
    out = await update_mod.handle_memory_update_by_id(
        MemoryUpdateByIdInput(org="test", memory_id=_ID_A, value="x")
    )
    assert out.updated is False and _audit_rows(ch) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["merge", "duplicate"])
async def test_a_revision_written_as_a_duplicate_is_audited_as_one(
    audited, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    import json

    from server.memory.app import conflicts as cf
    from server.memory.domain.conflicts import ConflictResult

    ch = audited([_cand(_ID_A)], _row())

    async def _restated(**_: Any) -> ConflictResult:
        return ConflictResult(
            verdict=verdict, peers=[], existing_memory_id=_ID_B, duplicate_of_id=_ID_B
        )

    monkeypatch.setattr(cf, "check_on_commit", _restated)
    out = await update_mod.handle_memory_update(
        MemoryUpdateInput(org="test", namespace="personal", memory_key="deploy_day", value="x")
    )
    assert out.updated and out.duplicate_of == _ID_B
    [row] = _audit_rows(ch)
    assert json.loads(row["subject"])["verdict"] == "duplicate"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row", [_row(memory_type="episodic"), _row(sensitivity="high")], ids=["episodic", "high"]
)
async def test_a_revision_that_is_not_conflict_checked_is_audited_with_no_verdict(
    audited, row: MemoryRow
) -> None:
    import json

    ch = audited([_cand(_ID_A)], row)
    out = await update_mod.handle_memory_update(
        MemoryUpdateInput(org="test", namespace="personal", memory_key="deploy_day", value="x")
    )
    assert out.updated
    [audit_row] = _audit_rows(ch)
    assert json.loads(audit_row["subject"])["verdict"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [True, False], ids=["token", "no-token"])
async def test_a_revisions_audit_row_names_the_caller_not_the_earlier_writer(
    audited, token: bool
) -> None:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.memory.domain import trust
    from server.operations.base import Role

    ch = audited([_cand(_ID_A)], _row(actor="human:alice"))
    if token:
        set_current_auth(
            AuthInfo(
                subject="bob",
                org="test",
                namespaces=("personal",),
                roles=(Role.WRITER,),
                is_service_account=False,
            )
        )
    try:
        out = await update_mod.handle_memory_update(
            MemoryUpdateInput(org="test", namespace="personal", memory_key="deploy_day", value="x")
        )
    finally:
        set_current_auth(None)
    assert out.updated
    [row] = _audit_rows(ch)
    assert row["actor"] == (trust.actor_for("bob", is_service_account=False) if token else "-")


# ---- a keyed update applies once ---------------------------------------------------

_BOUND = ("scoped-key", "body-hash")
_NO_BOUNDS = {"valid_at": None, "valid_to": None}


@pytest.fixture
def keyed(monkeypatch: pytest.MonkeyPatch):
    """A request whose idempotency key missed the stored answers (`bind_row_key`), and
    the keyed revisions the history holds."""
    from contextvars import ContextVar

    from server.core import idempotency

    monkeypatch.setattr(idempotency, "_row_key", ContextVar("keyed_test_row", default=_BOUND))
    found: dict[str, Any] = {"revision": None, "asked": []}

    async def _revision(head: MemoryRow, key: str, *, since: int) -> Any:
        found["asked"].append((head.memory_id, key, since))
        if isinstance(found["revision"], Exception):
            raise found["revision"]
        return found["revision"]

    monkeypatch.setattr("server.memory.store.revision_by_client_op", _revision)
    return found


def _update(**overrides: Any) -> MemoryUpdateInput:
    return MemoryUpdateInput(
        org="test",
        namespace="personal",
        memory_key="deploy_day",
        value="Deploys happen on Thursday",
        **overrides,
    )


@pytest.mark.asyncio
async def test_a_keyed_update_names_its_key_on_its_revision(wired, keyed) -> None:
    ch = wired([_cand(_ID_A)], _row())
    out = await update_mod.handle_memory_update(_update())
    assert out.updated and out.idempotent_replay == ""
    [(memory_id, key, since)] = keyed["asked"]
    assert (memory_id, key) == (_ID_A, "scoped-key") and since > 0
    [written] = [r for table, rows in ch.inserts if table == "loom.memory" for r in rows]
    assert written["client_op_id"] == "scoped-key.body-hash"


@pytest.mark.asyncio
async def test_a_resend_answers_the_keyed_revision_and_writes_nothing(wired, keyed) -> None:
    from server.core import request_work

    ch = wired([_cand(_ID_A)], _row())
    keyed["revision"] = (120, "a" * 64, "body-hash", _NO_BOUNDS)
    bag = request_work.begin()
    # Its precondition held for the first send; the revision since moved the head past it.
    out = await update_mod.handle_memory_update(_update(if_match_sha256="b" * 64))
    assert (out.updated, out.memory_id, out.memory_key) == (True, _ID_A, "deploy_day")
    assert (out.new_version, out.content_sha256) == (120, "a" * 64)
    assert out.idempotent_replay == "committed"
    assert ch.inserts == []
    # Answered as a replay: the transports mark it, and the usage meter bills it once.
    assert bag.replayed and bag.idempotent_replay == "committed"


@pytest.mark.asyncio
async def test_a_resend_with_another_body_is_refused(wired, keyed) -> None:
    from server.core.errors import IdempotentConflictError

    ch = wired([_cand(_ID_A)], _row())
    keyed["revision"] = (120, "a" * 64, "other-body-hash", _NO_BOUNDS)
    with pytest.raises(IdempotentConflictError) as refused:
        await update_mod.handle_memory_update(_update())
    assert refused.value.status_code == 409 and ch.inserts == []


@pytest.mark.asyncio
async def test_a_history_that_cannot_answer_refuses_the_keyed_update(wired, keyed) -> None:
    from server.core.errors import BackendUnavailableError

    ch = wired([_cand(_ID_A)], _row())
    keyed["revision"] = ConnectionError("replica down")
    with pytest.raises(BackendUnavailableError) as refused:
        await update_mod.handle_memory_update(_update())
    assert refused.value.extra["retryable"] is True and ch.inserts == []


@pytest.mark.asyncio
async def test_a_pipeline_revision_under_a_keyed_request_names_no_key(wired, keyed) -> None:
    ch = wired([], _row())
    out = await update_mod.revise_as_pipeline(
        "test",
        "personal",
        _ID_A,
        "Deploys happen on Thursday",
        if_match_sha256=served_content_sha256("Deploys happen on Tuesday"),
        if_match_files=[],
    )
    assert out.updated and keyed["asked"] == []
    [written] = [r for table, rows in ch.inserts if table == "loom.memory" for r in rows]
    assert written["client_op_id"] == ""


def test_the_precondition_takes_the_stored_hash_and_the_served_one() -> None:
    """Fails when an update conditional on the stored hash, which a committed replay
    answers, is refused: a null member of the stored value makes it differ from the
    served hash."""
    text = {"topic": "tide tables", "note": None}
    stored = update_mod._content_sha256(text)
    served = served_content_sha256({"topic": "tide tables"})
    held = _row(value={"topic": "tide tables"}, value_text=json.dumps(text), content_sha256=stored)
    assert stored != served
    for sent in (stored, served):
        update_mod.check_update_precondition(_update(if_match_sha256=sent), held)
    with pytest.raises(HTTPException) as refused:
        update_mod.check_update_precondition(_update(if_match_sha256="0" * 64), held)
    assert refused.value.status_code == 409
    assert refused.value.detail["current_sha256"] == served


def test_the_precondition_judges_a_text_nested_past_the_parser() -> None:
    """Fails when a conditional update over such a row raises instead of comparing."""
    deep = "[" * 100_000 + "]" * 100_000
    held = _row(value=deep, value_text=deep)
    update_mod.check_update_precondition(_update(if_match_sha256=served_content_sha256(deep)), held)
    with pytest.raises(HTTPException) as refused:
        update_mod.check_update_precondition(_update(if_match_sha256="0" * 64), held)
    assert refused.value.status_code == 409


@pytest.mark.parametrize("by_id", [False, True], ids=["by_key", "by_id"])
@pytest.mark.asyncio
async def test_an_update_without_a_value_drops_the_hash_of_a_redacted_text(
    wired, by_id: bool
) -> None:
    """Fails when the version written over a redacted row carries the removed text's hash,
    which a committed replay would answer and the next precondition refuse."""
    head = _row(
        value="[REDACTED]",
        value_text=REDACTED_VALUE,
        content_sha256=update_mod._content_sha256(_VALUE),
        redacted_at=_NOW,
    )
    ch = wired([_cand(_ID_A)], head)
    out = await _revise(by_id, valid_to=_NOW)
    [version] = [r for table, rows in ch.inserts if table == "loom.memory" for r in rows]
    assert version["value"] == REDACTED_VALUE
    assert version["content_sha256"] == out.content_sha256 == served_content_sha256("[REDACTED]")


@pytest.fixture
def pinned_beside(monkeypatch: pytest.MonkeyPatch) -> None:
    """Another agent's pin, "Deploys happen on Monday", in the scope of the row's key."""

    async def holders(_ch: Any, _writer: Any, keys: Any, scope_ids: Any, **_: Any) -> Any:
        pin = PinnedHolder(
            scope_id=scope_ids[0],
            memory_id=_ID_B,
            user_id="-",
            session_id="-",
            content_sha256=served_content_sha256("Deploys happen on Monday"),
            own=False,
        )
        return {(keys[0], scope_ids[0]): pin}

    monkeypatch.setattr(conflict_candidates, "pinned_key_holders", holders)


@pytest.mark.pinned_holders
@pytest.mark.parametrize("by_id", [False, True], ids=["by_key", "by_id"])
@pytest.mark.parametrize("sent", [{"value": "Deploys happen on Thursday"}, {}], ids=["text", "end"])
@pytest.mark.asyncio
async def test_a_revision_that_reopens_an_ended_row_meets_the_pin(
    wired, pinned_beside: None, by_id: bool, sent: dict[str, Any]
) -> None:
    """Fails when a pin check reads the end the row had, not the one the revision writes: a
    row past its end passes beside another agent's pin."""
    sha = served_content_sha256("Deploys happen on Tuesday")
    row = _row(valid_to=_NOW - timedelta(days=5), content_sha256=sha)
    ch = wired([_cand(_ID_A)], row)
    with pytest.raises(HTTPException) as refused:
        await _revise(by_id, clear_valid_to=True, **sent)
    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "PINNED_CONFLICT"
    assert not [rows for table, rows in ch.inserts if table == "loom.memory"]


@pytest.mark.pinned_holders
@pytest.mark.parametrize("by_id", [False, True], ids=["by_key", "by_id"])
@pytest.mark.parametrize("ended", [False, True], ids=["ends_it", "already_ended"])
@pytest.mark.asyncio
async def test_a_new_text_that_is_past_its_end_stands_beside_the_pin(
    wired, pinned_beside: None, by_id: bool, ended: bool
) -> None:
    """Fails when a new text the revision writes with a past end is judged as a current one:
    beside another agent's pin it says what held until then."""
    past = _NOW - timedelta(days=5)
    wired([_cand(_ID_A)], _row(valid_to=past if ended else None))
    sent = {} if ended else {"valid_to": past}
    assert (await _revise(by_id, value="Deploys happen on Thursday", **sent)).updated


_NULL_MEMBER = '{"rate": 5, "note": null}'


@pytest.mark.parametrize("by_id", [False, True], ids=["by_key", "by_id"])
@pytest.mark.parametrize(
    ("served", "text", "held"),
    [
        ("Tea at four", "Tea at four", served_content_sha256("Tea at four")),
        ({"rate": 5}, _NULL_MEMBER, update_mod._content_sha256({"rate": 5, "note": None})),
        ({"rate": 5}, _NULL_MEMBER, served_content_sha256({"rate": 5})),
    ],
    ids=["bare_text", "as_set", "as_verified"],
)
@pytest.mark.asyncio
async def test_an_update_without_a_value_keeps_the_hash_of_its_text(
    wired, by_id: bool, served: Any, text: str, held: str
) -> None:
    """Fails when an update that keeps the text changes the row's hash, which reads as an
    edit of the text: a set stores the hash of the text, a verification that of the served
    value. The next precondition takes the hash it leaves."""
    row = _row(value=served, value_text=text, content_sha256=held)
    ch = wired([_cand(_ID_A)], row)
    await _revise(by_id, valid_to=_NOW)
    [version] = [r for table, rows in ch.inserts if table == "loom.memory" for r in rows]
    assert (version["value"], version["content_sha256"]) == (text, held)
    update_mod.check_update_precondition(_update(if_match_sha256=held), row)


@pytest.mark.parametrize("marked", [True, False], ids=["redacted", "copy_of_it"])
@pytest.mark.parametrize("op", ["memory.update", "memory.update_by_id", "memory.amend"])
@pytest.mark.asyncio
async def test_the_hash_of_a_redacted_text_is_refused(
    wired, monkeypatch: pytest.MonkeyPatch, op: str, marked: bool
) -> None:
    """Fails when a caller that read a text before its redaction writes over the redacted
    head on that text's hash, which the row keeps in `content_sha256`. A copy of the row
    keeps the hash too, without the redaction's mark."""
    removed = update_mod._content_sha256(_VALUE)
    served = served_content_sha256("[REDACTED]")
    head = _row(
        value="[REDACTED]",
        value_text=REDACTED_VALUE,
        content_sha256=removed,
        redacted_at=_NOW if marked else None,
    )
    ch = wired([_cand(_ID_A)], head)
    monkeypatch.setattr(amend, "get_client", lambda: ch)

    async def call(sha: str) -> Any:
        if op == "memory.amend":
            return await amend.handle_memory_amend(
                MemoryAmendInput(
                    org="test",
                    namespace="personal",
                    memory_key="deploy_day",
                    value=_VALUE,
                    valid_from=_NOW - timedelta(days=9),
                    valid_to=_NOW - timedelta(days=5),
                    if_match_sha256=sha,
                )
            )
        return await _revise(op == "memory.update_by_id", value=_VALUE, if_match_sha256=sha)

    with pytest.raises(HTTPException) as refused:
        await call(removed)
    assert refused.value.status_code == 409 and ch.inserts == []
    assert refused.value.detail["code"] == "PRECONDITION_FAILED"
    assert refused.value.detail["current_sha256"] == served
    update_mod.check_update_precondition(_update(if_match_sha256=served), head)


# The span a revision writes: memory.update (by key) and memory.update_by_id (by id) alike.
_START = datetime(2024, 1, 1, 12, 0, 0)
_END = datetime(2025, 6, 1, 0, 0, 0)
_VALUE = "Deploys happen on Tuesday"
_BOTH_OPS = pytest.mark.parametrize("by_id", [False, True], ids=["by_key", "by_id"])


async def _revise(by_id: bool, **sent: Any) -> Any:
    if by_id:
        return await update_mod.handle_memory_update_by_id(
            MemoryUpdateByIdInput(org="test", memory_id=_ID_A, **sent)
        )
    return await update_mod.handle_memory_update(
        MemoryUpdateInput(org="test", namespace="personal", memory_key="deploy_day", **sent)
    )


def _written(ch: _StubCH) -> tuple[dict[str, Any], dict[str, Any]]:
    """The one version row and the one search document a revision wrote."""
    [version] = [r for t, rs in ch.inserts if t == "loom.memory" for r in rs]
    [document] = [r for t, rs in ch.inserts if t == "loom.memory_embeddings" for r in rs]
    return version, document


@_BOTH_OPS
@pytest.mark.asyncio
async def test_a_metadata_only_call_closes_the_span_and_keeps_the_rest(wired, by_id: bool) -> None:
    ch = wired([_cand(_ID_A)], _row(valid_at=_START))
    out = await _revise(by_id, valid_to=_END, tags=["closed"])
    assert out.updated
    version, document = _written(ch)
    for row in (version, document):
        assert (row["valid_at"], row["valid_to"]) == (_START, _END)
        assert row["content_sha256"] == update_mod._content_sha256(_VALUE)
    assert version["value"] == f'"{_VALUE}"' and out.content_sha256 == version["content_sha256"]
    assert version["tags"] == ["closed"] and version["memory_id"] == _ID_A
    assert out.span == MemoryValiditySpan(valid_at=_START, valid_to=_END)


@_BOTH_OPS
@pytest.mark.asyncio
async def test_a_call_without_a_value_keeps_the_stored_columns(
    wired, monkeypatch: pytest.MonkeyPatch, by_id: bool
) -> None:
    """Fails when a version written without a new value stores the served value, which has
    lost the null member of the stored text, as its `value`, `value_json` or hash, or
    embeds or checks another text than the stored one."""
    stored = '{"topic": "tide tables", "note": null}'
    rendered = '{"topic":"tide tables"}'  # the JSON column drops a null member
    original = update_mod._content_sha256({"topic": "tide tables", "note": None})
    held = _row(
        value={"topic": "tide tables"},
        value_text=stored,
        value_json=rendered,
        content_sha256=original,
    )
    ch = wired([_cand(_ID_A)], held)
    seen: list[str] = []
    embed = update_mod._embed_value_and_key

    async def _embed(embedder: Any, text: str, *rest: Any) -> Any:
        seen.append(text)
        return await embed(embedder, text, *rest)

    async def _check(**sent: Any) -> Any:
        seen.append(sent["new_value"])
        return ConflictResult(verdict="clear", peers=[])

    monkeypatch.setattr(update_mod, "_embed_value_and_key", _embed)
    monkeypatch.setattr("server.memory.app.conflicts.check_on_commit", _check)

    out = await _revise(by_id, valid_to=_END)

    assert out.updated
    version, document = _written(ch)
    assert (version["value"], version["value_json"]) == (stored, rendered)
    assert version["content_sha256"] == document["content_sha256"] == original
    assert seen == [_build_embed_text(stored, memory_key="deploy_day"), stored]
    assert document["content_excerpt"] == build_excerpt(stored, memory_key="deploy_day")
    # The answer's hash is the one `memory.get` serves, so it passes `if_match_sha256`.
    assert out.content_sha256 == served_content_sha256(held.value)


@_BOTH_OPS
@pytest.mark.asyncio
async def test_a_call_sets_the_start_and_keeps_the_end(wired, by_id: bool) -> None:
    ch = wired([_cand(_ID_A)], _row(valid_at=datetime(2020, 1, 1), valid_to=_END))
    assert (await _revise(by_id, valid_at=_START)).updated
    version, document = _written(ch)
    assert [(r["valid_at"], r["valid_to"]) for r in (version, document)] == [(_START, _END)] * 2


@_BOTH_OPS
@pytest.mark.asyncio
async def test_clear_valid_to_reopens_the_row(wired, by_id: bool) -> None:
    # The row is expired too (`_END` is past), so the reopening also needs `revive`, which
    # clears the expiry on the version row and the search document alike.
    ch = wired([_cand(_ID_A)], _row(valid_at=_START, valid_to=_END, expires_at=_END))
    out = await _revise(by_id, clear_valid_to=True, revive=True)
    assert out.updated and out.span == MemoryValiditySpan(valid_at=_START)
    version, document = _written(ch)
    assert [(r["valid_at"], r["valid_to"], r["expires_at"]) for r in (version, document)] == [
        (_START, None, None)
    ] * 2


@_BOTH_OPS
@pytest.mark.asyncio
async def test_revive_clears_the_expiry_on_the_version_and_the_document(wired, by_id: bool) -> None:
    ch = wired([_cand(_ID_A)], _row(expires_at=_END))
    assert (await _revise(by_id, revive=True)).updated
    version, document = _written(ch)
    assert [r["expires_at"] for r in (version, document)] == [None, None]


@_BOTH_OPS
@pytest.mark.asyncio
async def test_an_offset_bound_is_written_as_the_utc_instant(wired, by_id: bool) -> None:
    ch = wired([_cand(_ID_A)], _row(valid_at=_START))
    sent = datetime(2025, 6, 1, 2, 0, 0, 999_999, tzinfo=timezone(timedelta(hours=2)))
    assert (await _revise(by_id, valid_to=sent)).updated
    version, document = _written(ch)
    assert version["valid_to"] == document["valid_to"] == _END


@_BOTH_OPS
@pytest.mark.asyncio
async def test_a_call_that_sends_no_validity_writes_the_row_s_own(wired, by_id: bool) -> None:
    held = _row(valid_at=_START, valid_to=_END)
    ch = wired([_cand(_ID_A)], held)
    out = await _revise(by_id, tags=["still-open"], value="Deploys happen on Thursday")
    assert out.updated and "span" not in out.model_dump()
    version, document = _written(ch)
    assert [(r["valid_at"], r["valid_to"]) for r in (version, document)] == [(_START, _END)] * 2


@_BOTH_OPS
@pytest.mark.asyncio
async def test_an_empty_span_is_refused_and_writes_nothing(wired, by_id: bool) -> None:
    ch = wired([_cand(_ID_A)], _row(valid_at=_START))
    with pytest.raises(ValidationError, match="the span is empty"):
        await _revise(by_id, valid_to=_START)
    with pytest.raises(ValidationError, match="between 1970 and 2106"):
        await _revise(by_id, valid_to=datetime(2200, 1, 1))
    assert ch.inserts == []


@_BOTH_OPS
@pytest.mark.asyncio
async def test_a_closed_row_reads_half_open_through_the_past_time_rule(wired, by_id: bool) -> None:
    held = _row(valid_at=_START)
    ch = wired([_cand(_ID_A)], held)
    out = await _revise(by_id, valid_to=_END)
    closed = SimpleNamespace(**_written(ch)[0])
    rows = [held, closed]

    def ask(record_ns: int, world: datetime) -> Any:
        return decide(rows, record_ns, world, served=None, ends_apply=False)

    after = out.new_version
    second = timedelta(seconds=1)
    before_end = ask(after, _END - second)
    assert (before_end.verdict, before_end.row) == ("value", closed)
    at_end = ask(after, _END)
    assert (at_end.verdict, at_end.row) == ("ended", closed)
    # Read as recorded before the close, the row had no end.
    unclosed = ask(after - 1, _END)
    assert (unclosed.verdict, unclosed.row) == ("value", held)


@_BOTH_OPS
@pytest.mark.asyncio
async def test_a_validity_update_that_writes_nothing_still_answers_a_span(
    wired, by_id: bool
) -> None:
    """Fails when an answer that wrote nothing has no `span`: an SDK would raise its
    not-applied error for a memory that is only missing."""
    ch = wired([], None)
    out = await _revise(by_id, valid_to=_END)
    assert not out.updated and out.span == MemoryValiditySpan() and ch.inserts == []
    assert "span" not in (await _revise(by_id, tags=["t"])).model_dump()


@_BOTH_OPS
@pytest.mark.asyncio
async def test_a_resend_of_a_keyed_validity_update_answers_the_committed_span(
    wired, keyed, by_id: bool
) -> None:
    """Fails when the replay of a committed revision lacks the `span` the first send
    answered: an SDK would raise its not-applied error for a write that applied."""
    ch = wired([_cand(_ID_A)], _row(valid_at=_START))
    first = await _revise(by_id, valid_to=_END)
    version, _ = _written(ch)
    bounds = {name: version[name] for name in ("valid_at", "valid_to")}
    keyed["revision"] = (version["version"], version["content_sha256"], "body-hash", bounds)
    wrote = len(ch.inserts)

    again = await _revise(by_id, valid_to=_END)

    assert again.idempotent_replay == "committed" and len(ch.inserts) == wrote
    assert again.span == first.span == MemoryValiditySpan(valid_at=_START, valid_to=_END)


@pytest.mark.asyncio
async def test_a_pipeline_revision_keeps_the_row_s_span(wired) -> None:
    # revise_as_pipeline (and apply_everywhere, the decision extractor and the user
    # corrections, which build the update inputs) send none of the validity fields.
    ch = wired([], _row(valid_at=_START, valid_to=_END))
    out = await update_mod.revise_as_pipeline(
        "test",
        "personal",
        _ID_A,
        "Deploys happen on Thursday",
        if_match_sha256=served_content_sha256(_VALUE),
        if_match_files=[],
    )
    assert out.updated
    version, document = _written(ch)
    assert [(r["valid_at"], r["valid_to"]) for r in (version, document)] == [(_START, _END)] * 2


@_BOTH_OPS
@pytest.mark.asyncio
async def test_a_value_past_the_char_limit_is_refused_and_writes_nothing(
    wired, by_id: bool
) -> None:
    ch = wired([_cand(_ID_A)], _row())
    with pytest.raises(HTTPException) as refused:
        await _revise(by_id, value="Deploys happen on Thursday", char_limit=10)
    assert refused.value.status_code == 422
    assert refused.value.detail["code"] == "CHAR_LIMIT_EXCEEDED"
    assert ch.inserts == []
    # A limit the new value fits writes it.
    assert (await _revise(by_id, value="Thursday", char_limit=20)).updated
