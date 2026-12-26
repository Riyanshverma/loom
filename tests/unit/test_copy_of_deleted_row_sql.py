"""A new version that carries a row's columns forward (a conflict mark, a touch, an unpin, a
rejection, an observation's tag), and a delete that lands after it read the row and before it
drew its version, on the real tables under clickhouse-local. The copy is the newer version, so
without the check at its insert the deleted row is live again."""

from __future__ import annotations

import functools
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryDeleteInput, MemoryTouchInput, MemoryUnpinInput
from server.memory.api.models_observe import ObserveCrystallizeInput
from server.memory.app import (
    auto_resolution,
    blacklist_guard,
    conflicts,
    namespace_rollback,
    observe,
)
from server.memory.app import handlers as hm
from server.memory.domain.expire_reasons import SWEEP_REASON_PREFIX
from server.memory.domain.observation_tags import CRYSTALLIZE_READY_TAG, OBSERVATION_TAG
from server.memory.domain.rollback import RollbackAction, RollbackPlan
from server.memory.store import conflicts as conflicts_store
from server.memory.store import lifecycle
from server.memory.store.pg_memory import SourceDeletedError
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl_less_vector_codec
from tests.unit.test_delete_version_sql import _ID, _row, ch  # noqa: F401 — fixture reuse
from tests.unit.test_label_columns_carried import _Embedder

pytestmark = [
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
    pytest.mark.asyncio,
    pytest.mark.usefixtures("no_blacklisted_values"),
]

# `no_blacklisted_values` replaces these.
_GUARD = {n: getattr(blacklist_guard, n) for n in ("capture_policy", "enforce_rows", "find_match")}

_IDS = {
    key: f"00000000-0000-0000-0000-0000000000{i:02d}"
    for i, key in enumerate(("new", "gone", "stays"), 1)
}


class _World:
    """Three rows, and a delete of `gone` right after the first read that finds it live."""

    def __init__(self, db: KeptCH, monkeypatch: pytest.MonkeyPatch) -> None:
        self.ch, self.monkeypatch = db, monkeypatch
        self.reads = 0  # by the op under test
        self.deleting = False  # the delete reads through the same functions
        self.delete: Callable[[], Awaitable[Any]] = self.merge_away

    async def store(self, **over: Any) -> None:
        drawn = time.time_ns() - 10_000_000_000
        rows = [
            _row(key, drawn) | {"memory_id": mid, "memory_key": key} | over
            for key, mid in _IDS.items()
        ]
        await self.ch.insert("loom.memory", rows)

    async def merge_away(self) -> None:
        """The tombstone a consolidation or a sweep writes: it refuses no later write of the
        text, as `memory.delete` does."""
        assert await lifecycle.tombstone_by_id("o", _IDS["gone"], namespace="n", ch=self.ch)

    async def forget(self) -> None:
        out = await hm.handle_memory_delete(MemoryDeleteInput(**_ID, memory_key="gone"))
        assert out.tombstoned

    def deleted_after(self, *readers: tuple[Any, str]) -> None:
        """Each `(module, name)` reads rows for the op under test."""
        for module, name in readers:
            read = getattr(module, name)

            async def then_delete(*args: Any, _read: Any = read, **kw: Any) -> Any:
                found = await _read(*args, **kw)
                if self.deleting:
                    return found
                self.reads += 1
                if self.reads == 1:
                    self.deleting = True
                    await self.delete()
                    self.deleting = False
                return found

            self.monkeypatch.setattr(module, name, then_delete)

    async def heads(self) -> dict[str, Any]:
        """Each key's newest version, a deleted one too."""
        keys = [("o", "n", _ID["agent"], "-", "-", key) for key in _IDS]
        heads = await memory_repo.memory_rows_by_identity_keys(
            keys, ch=self.ch, sequential=True, include_tombstoned=True
        )
        return {k[-1]: head for k, head in heads.items()}


@pytest.fixture
def world(ch: KeptCH, monkeypatch: pytest.MonkeyPatch) -> _World:  # noqa: F811
    ch.create("SET enable_quantized_codec = 1", ddl_less_vector_codec("memory_embeddings"))
    return _World(ch, monkeypatch)


_BY_IDS = (lifecycle, "heads_by_ids_for_write")


async def test_a_conflict_mark_leaves_a_peer_deleted_after_it_read_it(world: _World) -> None:
    """Fails when the mark stores the deleted peer live again, or leaves the other peer
    unmarked. The delete lands after the peers' read, not after the new row's."""
    await world.store()
    world.reads = -1
    world.deleted_after(_BY_IDS)
    marked = await conflicts.mark_peers_conflicted(
        org="o", namespace="n", new_memory_id=_IDS["new"], peer_ids=[_IDS["gone"], _IDS["stays"]]
    )
    assert marked == "conflict" and world.reads == 2
    heads = await world.heads()
    assert heads["gone"].tombstoned_at is not None
    assert (heads["stays"].status, heads["stays"].conflict_with) == ("conflicted", [_IDS["new"]])


async def test_a_supersession_leaves_the_row_deleted_after_it_read_it(world: _World) -> None:
    """Fails when the deleted row comes back as superseded, is recorded as retired, or keeps
    the row beside it from being retired."""
    await world.store()
    world.deleted_after(_BY_IDS)
    old = (_IDS["gone"], _IDS["stays"])
    victims = [{"memory_id": mid, "superseded_by": _IDS["new"]} for mid in old]
    tracker = auto_resolution.RetirementTracker(behind=dict.fromkeys(old, 1e9))
    await tracker.retire(
        functools.partial(lifecycle.supersede_duplicates, "o", victims),
        org="o",
        namespace="n",
        ch=world.ch,
    )
    assert tracker.ids == {_IDS["stays"]} and world.reads == 2
    heads = await world.heads()
    assert heads["gone"].tombstoned_at is not None
    assert (heads["new"].status, heads["stays"].status) == ("active", "superseded")


async def test_a_touch_of_many_keys_leaves_the_one_deleted_after_it_read_it(
    world: _World,
) -> None:
    await world.store()
    world.deleted_after((memory_repo, "get_many_by_keys"))
    out = await hm.handle_memory_touch(
        MemoryTouchInput(**_ID, memory_keys=["gone", "stays"], ttl_seconds=3600)
    )
    assert {r.memory_key: r.touched for r in out.results} == {"gone": False, "stays": True}
    assert out.skipped_protected == [] and world.reads == 2
    heads = await world.heads()
    assert heads["gone"].tombstoned_at is not None and heads["stays"].expires_at is not None


async def test_a_rejection_leaves_the_session_copy_deleted_after_it_read_it(
    world: _World,
) -> None:
    """Three sessions hold one key. Fails when the deleted copy is live again as `rejected`,
    is named as written, or keeps the other two served."""
    drawn = time.time_ns() - 10_000_000_000
    sessions = [
        _row("a claim", drawn) | {"memory_id": mid, "session_id": f"s-{key}"}
        for key, mid in _IDS.items()
    ]
    await world.ch.insert("loom.memory", sessions)
    world.deleted_after(_BY_IDS)
    written = await lifecycle.reject_by_identity(
        "o", "n", _ID["agent"], "-", str(sessions[0]["memory_key"]), "wrong", ch=world.ch
    )
    assert sorted(written) == [_IDS["new"], _IDS["stays"]]
    rows = await world.ch.query_all(
        "SELECT toString(memory_id) AS id, status, tombstoned_at IS NULL AS live "
        "FROM loom.memory FINAL ORDER BY id"
    )
    assert [(r["id"], r["status"], bool(r["live"])) for r in rows] == [
        (_IDS["new"], "rejected", True),
        (_IDS["gone"], "tombstoned", False),
        (_IDS["stays"], "rejected", True),
    ]


async def test_a_session_end_flush_leaves_the_observation_deleted_after_it_read_it(
    world: _World,
) -> None:
    """Fails when one expired observation keeps the rest of its write from the extraction
    worker."""
    await world.store(memory_type="episodic", tags=[OBSERVATION_TAG])
    world.monkeypatch.setattr(observe, "get_client", lambda: world.ch)
    world.deleted_after((memory_repo, "get_many_by_keys"))
    out = await observe.handle_observe_crystallize(ObserveCrystallizeInput(**_ID))
    assert out.enqueued == 2 and world.reads == 2
    heads = await world.heads()
    assert heads["gone"].tombstoned_at is not None
    assert all(CRYSTALLIZE_READY_TAG in heads[key].tags for key in ("new", "stays"))


async def test_duplicates_made_active_leave_the_one_deleted_after_it_was_read(
    world: _World,
) -> None:
    await world.store(status="duplicate")
    world.deleted_after(_BY_IDS)
    made = await conflicts_store.mark_active_by_ids(
        "o", [_IDS["gone"], _IDS["stays"]], namespace="n", ch=world.ch
    )
    heads = await world.heads()
    assert (made, heads["stays"].status) == (1, "active")
    assert heads["gone"].tombstoned_at is not None


async def _touch() -> None:
    await hm.handle_memory_touch(MemoryTouchInput(**_ID, memory_key="gone", ttl_seconds=3600))


async def _unpin() -> None:
    await hm.handle_memory_unpin(MemoryUnpinInput(**_ID, memory_key="gone"))


@pytest.mark.parametrize("deleted", ["merged away", "forgotten"])
@pytest.mark.parametrize("copy", [_touch, _unpin])
async def test_a_copy_of_one_row_deleted_after_it_read_it_answers_503(
    world: _World, copy: Callable[[], Awaitable[None]], deleted: str
) -> None:
    """Fails when the copy lands, or when one of a text `memory.delete` refused is told that
    the caller sent a refused value: it sent none."""
    await world.store(pinned=copy is _unpin)
    if deleted == "forgotten":
        world.delete = world.forget
    world.deleted_after((memory_repo, "get_by_key" if copy is _touch else "get_by_id"))
    with pytest.raises(SourceDeletedError) as refused:
        await copy()
    assert (refused.value.status_code, refused.value.code) == (503, "ADMISSION_CONTENDED")
    assert (await world.heads())["gone"].tombstoned_at is not None


async def test_a_touch_of_one_row_deleted_after_it_read_it_can_be_sent_again(
    world: _World,
) -> None:
    """Fails when the answer says both when to send it again and not to: a touch is not
    idempotent, and this one wrote nothing."""
    await world.store()
    world.deleted_after((memory_repo, "get_by_key"))
    with pytest.raises(SourceDeletedError) as refused:
        await _touch()
    assert refused.value.extra["retryable"] is True


async def _roll_back(world: _World) -> tuple[Any, namespace_rollback.Applied]:
    """`gone` back at the version stored before its value changed, with the delete between the
    read and the insert of the pass that writes, not in the check before it."""
    await world.store()
    then = (await world.heads())["gone"]
    await world.ch.insert(
        "loom.memory",
        [memory_repo.build_memory_version_row(then, version=then.version + 1, value="later")],
    )
    world.monkeypatch.setattr("server.embedding.get_embedder", _Embedder)
    world.reads = -1
    world.deleted_after((memory_repo, "memory_rows_by_identity_keys"))
    action = RollbackAction(
        agent=_ID["agent"],
        user_id="-",
        session_id="-",
        memory_key="gone",
        action="reinstate",
        version_from=then.version + 1,
        version_to=then.version,
    )
    applied = namespace_rollback.Applied()
    await namespace_rollback.apply_rollback(
        "o",
        "n",
        RollbackPlan(reinstate=[action], remove=[]),
        applied_at=datetime.now(UTC),
        ch=world.ch,
        applied=applied,
    )
    return then, applied


async def test_a_rollback_reinstates_a_row_deleted_after_it_read_it(world: _World) -> None:
    """Fails when the deletion refuses the rollback, whose version is asked for by name."""
    then, applied = await _roll_back(world)
    assert (applied.reinstated, world.reads) == (1, 2)
    head = (await world.heads())["gone"]
    assert (head.tombstoned_at, head.value_text) == (None, then.value_text)


async def _sweep(world: _World) -> None:
    head = (await world.heads())["gone"]
    now = datetime.now(UTC).replace(tzinfo=None)
    reason = f"{SWEEP_REASON_PREFIX}p"
    deleted = {"tombstoned_at": now, "status": "tombstoned", "expire_reason": reason}
    row = memory_repo.build_memory_version_row(head, version=time.time_ns(), **deleted)
    await world.ch.insert("loom.memory", [row])


def _stored_patterns(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The guard's own check over the patterns of the list returned, (text, type) each. Its
    cache holds what the list had at the first check, within the interval that throttles a
    read of the version: only a write that asks for it reads the list again."""
    stored: list[tuple[str, str]] = []

    async def watermark(**_: Any) -> tuple[int, int]:
        return len(stored), len(stored)

    async def active(**_: Any) -> list[dict[str, Any]]:
        scope = {"org": "o", "namespace": "n", "scope": "namespace", "reason": ""}
        return [
            scope | {"pattern_id": f"p{at}", "pattern": text, "pattern_type": kind}
            for at, (text, kind) in enumerate(stored)
        ]

    for name, real in _GUARD.items():
        monkeypatch.setattr(blacklist_guard, name, real)
    monkeypatch.setattr(blacklist_guard, "note_hit", AsyncMock())
    monkeypatch.setattr(blacklist_guard._repo, "version_watermark", watermark)
    monkeypatch.setattr(blacklist_guard._repo, "active_patterns", active)
    monkeypatch.setattr(blacklist_guard, "_dirty", True)
    monkeypatch.setattr(blacklist_guard, "_cache", {})
    monkeypatch.setattr(blacklist_guard, "_read_again_at", 0.0)
    monkeypatch.setattr(settings, "blacklist_version_check_interval_seconds", 3600.0)
    monkeypatch.setattr(settings, "blacklist_cache_ttl_seconds", 3600)
    return stored


async def test_a_rollback_checks_the_patterns_of_a_sweep_that_ran_since(world: _World) -> None:
    """Fails when the rollback stores the text again of a pattern another server added, and
    swept for, after the check before the first write."""
    stored = _stored_patterns(world.monkeypatch)

    async def add_and_sweep() -> None:
        stored.append(("gone", "substring"))
        await _sweep(world)

    world.delete = add_and_sweep
    with pytest.raises(HTTPException) as refused:
        await _roll_back(world)
    assert refused.value.detail["code"] == "BLACKLISTED"
    assert [r["memory_key"] for r in refused.value.detail["refused_rows"]] == ["gone"]
    assert (await world.heads())["gone"].tombstoned_at is not None


async def test_a_rollback_pays_for_its_regex_checks_once(world: _World) -> None:
    """Fails when the second check of a swept row is charged beside the first: a rollback
    that passed the first check is refused as too long to check, after batches landed. The
    pattern the sweep ran for is gone, so the text comes back."""
    _stored_patterns(world.monkeypatch).append(("never [a-z]+ matched", "regex"))
    world.delete = functools.partial(_sweep, world)
    work = [0]
    token = blacklist_guard._request_work.set(work)
    try:
        then, applied = await _roll_back(world)
    finally:
        blacklist_guard._request_work.reset(token)
    program = blacklist_guard.compile_regex("never [a-z]+ matched").programsize
    assert (applied.reinstated, work[0]) == (1, program * len(then.value_text))
