"""A delete by id and the writes in flight around it, on the real loom.memory table under
clickhouse-local: a blacklist sweep, `memory.dedup_resolve`'s delete, and the writes that
land before, inside and after them. The sweep and the handlers are the real ones; the
webhooks and the drop rows are recorded."""

from __future__ import annotations

import asyncio
import contextvars
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException

from server.core.hashing import served_content_sha256
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_bulk import MemoryBulkSetInput
from server.memory.api.models_crud import (
    MemoryDeleteInput,
    MemoryDeleteVersionInput,
    MemorySetInput,
    MemoryUpdateByIdInput,
)
from server.memory.app import (
    after_write,
    blacklist_guard,
    blacklist_sweep,
    bulk_set,
    set_after_answer,
    set_commit,
    update,
    write,
    write_fence,
)
from server.memory.app import handlers as hm
from server.memory.store import blacklist as blacklist_repo
from server.memory.store import lifecycle
from server.memory.store.pg_memory import ContendedBeforeCommitError
from server.memory.store.rows import Identity
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec
from tests.unit.test_delete_version_sql import (  # noqa: F401 — fixture reuse
    _ID,
    _KEY,
    _MID,
    _read_back,
    _row,
    ch,
)

pytestmark = [
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
    pytest.mark.asyncio,
]

S = 1_000_000_000
Hook = Callable[[], Awaitable[None]]


async def _head(db: KeptCH, key: str = _KEY) -> Any:
    """The key's newest version, a deleted one too."""
    ident = ("o", "n", "okf-sync", "-", "-", key)
    heads = await memory_repo.memory_rows_by_identity_keys(
        [ident], ch=db, sequential=True, include_tombstoned=True
    )
    return heads.get(ident)


async def _live_vectors(db: KeptCH) -> list[dict[str, Any]]:
    return await db.query_all(
        "SELECT memory_key, version, content_sha256 FROM loom.memory_embeddings FINAL "
        "WHERE tombstoned_at IS NULL"
    )


def _once(op: Hook) -> Hook:
    ran = False

    async def go() -> None:
        nonlocal ran
        if not ran:
            ran = True
            await op()

    return go


class _World:
    """A sweep of the text "tuesdays", and what it announced and recorded."""

    def __init__(self, db: KeptCH, monkeypatch: pytest.MonkeyPatch) -> None:
        self.ch, self.monkeypatch = db, monkeypatch
        self.told: list[str] = []
        self.drops: list[int] = []

    async def sweep(
        self, *, during: Hook | None = None, pattern: str = "tuesdays"
    ) -> blacklist_sweep.SweepResult:
        """One sweep as a request of its own; `during` runs after it read and judged its
        rows, right before each insert it sends."""
        insert = lifecycle.insert_versions_over_heads

        async def paused(*args: Any, **kw: Any) -> int:
            if during is not None:
                await during()
            return await insert(*args, **kw)

        async def one() -> blacklist_sweep.SweepResult:
            return await blacklist_sweep.sweep_pattern(
                org="o",
                namespace="n",
                pattern_id="p1",
                pattern=pattern,
                pattern_type="substring",
                scope="namespace",
                ch=self.ch,
            )

        with self.monkeypatch.context() as m:
            m.setattr(lifecycle, "insert_versions_over_heads", paused)
            return await asyncio.get_running_loop().create_task(
                one(), context=contextvars.Context()
            )


@pytest.fixture
def world(ch: KeptCH, monkeypatch: pytest.MonkeyPatch) -> _World:  # noqa: F811
    ch.create(
        "SET enable_quantized_codec = 1",
        ddl_less_vector_codec("memory_embeddings"),
        ddl_less_vector_codec("memory_chunks"),
    )
    w = _World(ch, monkeypatch)

    async def announce(changes: Any) -> None:
        w.told += [str(c["memory_id"]) for event, c in changes if event == "memory.tombstoned"]

    monkeypatch.setattr("server.memory.app.webhooks.announce", announce)
    monkeypatch.setattr(
        "server.memory.app.drops.record_drop",
        lambda _org, _ns, stage, *_a, n=1, **_k: (
            w.drops.append(n) if stage == "blacklist.sweep" else None
        ),
    )
    return w


def _set_input(**fields: Any) -> MemorySetInput:
    return MemorySetInput(
        **{
            **_ID,
            "memory_key": _KEY,
            "value": "Thursdays",
            "memory_type": "procedural",
            "wait_for_verdict": True,
            **fields,
        }
    )


async def _set(world: _World, *, before_insert: Hook | None = None, **fields: Any) -> Any:
    """memory.set through its phases; `before_insert` runs once its row is built and
    embedded, right before the insert of each pass."""
    monkeypatch = world.monkeypatch

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    def after_the_hook(land: Callable[..., Awaitable[Any]], hook: Hook) -> Any:
        async def paused(*args: Any, **kw: Any) -> Any:
            await hook()
            return await land(*args, **kw)

        return paused

    monkeypatch.setattr(write, "get_client", lambda: world.ch)
    monkeypatch.setattr("server.memory.app.set_commit._project_set_entities_fail_open", nothing)
    if before_insert is not None:
        for module, name in (
            (write, "_set_dual_write"),
            (set_commit, "_land_plain_clickhouse"),  # a row with no vector
            (set_after_answer, "_land_plain_clickhouse"),  # one embedded after its answer
        ):
            monkeypatch.setattr(module, name, after_the_hook(getattr(module, name), before_insert))
    return await write._memory_set_phases(_set_input(**fields))


# ------------------------------------------------- a write that lands inside the sweep


@pytest.mark.usefixtures("no_blacklisted_values")
@pytest.mark.parametrize("skew", [0, 60 * S, -5 * S], ids=["level", "ahead", "behind"])
async def test_a_rewrite_inside_a_sweep_stays_and_is_not_counted(
    ch: KeptCH,  # noqa: F811
    world: _World,
    skew: int,
) -> None:
    """Fails when a sweep's tombstone lands over a head it did not judge, or when a row a
    rewrite keeps live is counted, announced or recorded as deleted."""
    await ch.insert("loom.memory", [_row("Tuesdays", time.time_ns() - 10 * S)])

    async def rewrite() -> None:
        await ch.insert("loom.memory", [_row("Thursdays", time.time_ns() + skew)])

    out = await world.sweep(during=_once(rewrite))
    got = await _read_back(ch)
    assert got is not None and got.value == "Thursdays"
    assert (out.matched, out.tombstoned, out.error) == (1, 0, "")
    assert world.told == [] and sum(world.drops) == 0


@pytest.mark.usefixtures("no_blacklisted_values")
@pytest.mark.parametrize("skew", [0, 60 * S, -5 * S], ids=["level", "ahead", "behind"])
async def test_a_copy_of_the_swept_text_inside_a_sweep_is_judged_again(
    ch: KeptCH,  # noqa: F811
    world: _World,
    skew: int,
) -> None:
    """Fails when a touch, an unpin or a conflict mark that carries the refused text over
    the row the sweep read leaves it live, answered as deleted."""
    await ch.insert("loom.memory", [_row("Tuesdays", time.time_ns() - 10 * S)])

    async def touch() -> None:
        await ch.insert("loom.memory", [_row("Tuesdays", time.time_ns() + skew)])

    out = await world.sweep(during=_once(touch))
    assert await _read_back(ch) is None
    assert (out.matched, out.tombstoned, out.error) == (1, 1, "")
    assert world.told == [_MID] and world.drops == [1]


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_row_deleted_inside_a_sweep_is_counted_by_its_delete_alone(
    ch: KeptCH,  # noqa: F811
    world: _World,
) -> None:
    """Fails when a sweep counts and announces a row `memory.delete` removed first, which
    the delete announced itself."""
    await ch.insert("loom.memory", [_row("Tuesdays", time.time_ns() - 10 * S)])

    async def delete() -> None:
        await hm.handle_memory_delete(MemoryDeleteInput(**_ID, memory_key=_KEY))

    out = await world.sweep(during=_once(delete))
    assert (out.matched, out.tombstoned) == (1, 0)
    assert world.told == [_MID] and sum(world.drops) == 0  # the delete's own event


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_one_row_that_keeps_moving_leaves_the_others_deleted(
    ch: KeptCH,  # noqa: F811
    world: _World,
) -> None:
    """Fails when one contended head refuses the rows read beside it, or a sweep retries it
    without a bound."""
    drawn = time.time_ns() - 10 * S
    ids = [_MID, *(f"00000000-0000-0000-0000-0000000001{i:02d}" for i in range(4))]
    rows = [
        {
            **_row("Tuesdays", drawn),
            "memory_id": mid,
            "memory_key": _KEY if mid == _MID else f"k{i}",
        }
        for i, mid in enumerate(ids)
    ]
    await ch.insert("loom.memory", rows)

    async def move() -> None:
        head = await _head(ch)
        await ch.insert("loom.memory", [_row("Tuesdays", head.version + 2)])

    out = await world.sweep(during=move)
    assert (out.matched, out.tombstoned) == (5, 4)
    assert out.error.startswith("ADMISSION_CONTENDED")
    assert sorted(world.told) == sorted(ids[1:]) and world.drops == [4]
    got = await _read_back(ch)
    assert got is not None and got.value == "Tuesdays"


@pytest.mark.usefixtures("no_blacklisted_values")
@pytest.mark.parametrize("keeps", [False, True], ids=["rewritten", "touched"])
async def test_a_delete_by_id_judges_a_row_that_moved_again(
    ch: KeptCH,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    keeps: bool,
) -> None:
    """Fails when `memory.dedup_resolve`'s delete answers a row it did not delete, or gives
    up on a row that moved once."""
    await ch.insert("loom.memory", [_row("Tuesdays", time.time_ns() - 10 * S)])
    insert = lifecycle.insert_versions_over_heads
    value = "Tuesdays" if keeps else "Thursdays"

    async def move() -> None:
        await ch.insert("loom.memory", [_row(value, time.time_ns())])

    moved = _once(move)

    async def paused(*args: Any, **kw: Any) -> int:
        await moved()
        return await insert(*args, **kw)

    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", paused)
    done = await lifecycle.tombstone_by_id(
        "o", _MID, namespace="n", ch=ch, skip=lambda head: head.value == "Thursdays"
    )
    got = await _read_back(ch)
    if keeps:
        assert [c["memory_id"] for c in done] == [_MID] and got is None
    else:
        assert done == [] and got is not None and got.value == "Thursdays"


# --------------------------------------------------- a write in flight across the sweep


@pytest.mark.usefixtures("no_blacklisted_values")
@pytest.mark.parametrize("skew", [0, 60 * S, -60 * S], ids=["level", "ahead", "behind"])
async def test_a_set_in_flight_during_a_sweep_lands_above_its_tombstone(
    ch: KeptCH,  # noqa: F811
    world: _World,
    skew: int,
) -> None:
    """Fails when a clean rewrite that read its key before a sweep deleted it is hidden
    under the sweep's tombstone, on a clock level with the sweep's, ahead of it or behind
    it. The write is a new memory: it carries nothing of the row the sweep deleted."""
    await ch.insert("loom.memory", [_row("Tuesdays", time.time_ns() - 10 * S)])
    swept: list[int] = []
    clock = write.next_version
    world.monkeypatch.setattr(write, "next_version", lambda: clock() + skew)

    async def sweep() -> None:
        swept.append((await world.sweep()).tombstoned)

    out = await _set(world, before_insert=_once(sweep))
    tombstone = max(
        int(r["version"])
        for r in await ch.query_all(
            "SELECT version FROM loom.memory_versions WHERE tombstoned_at IS NOT NULL"
        )
    )
    got = await _read_back(ch)
    assert swept == [1]
    assert got is not None and got.value == "Thursdays"
    assert got.version == out.version > tombstone
    assert str(got.memory_id) == str(out.memory_id) != _MID
    assert [int(v["version"]) for v in await _live_vectors(ch)] == [out.version]


_PLAIN = [
    pytest.param({"memory_type": "episodic"}, id="not_searched"),
    pytest.param({"memory_type": "semantic", "sensitivity": "high"}, id="high"),
]


@pytest.mark.usefixtures("no_blacklisted_values")
@pytest.mark.parametrize("fields", _PLAIN)
async def test_a_set_with_no_vector_in_flight_during_a_sweep_lands_above_its_tombstone(
    ch: KeptCH,  # noqa: F811
    world: _World,
    fields: dict[str, Any],
) -> None:
    """As for an embedded write: the row a write with no vector inserts is checked too."""
    await ch.insert("loom.memory", [_row("Tuesdays", time.time_ns() - 10 * S)])

    async def sweep() -> None:
        assert (await world.sweep()).tombstoned == 1

    out = await _set(world, before_insert=_once(sweep), **fields)
    got = await _read_back(ch)
    assert got is not None and got.value == "Thursdays" and got.version == out.version


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_set_that_answers_first_lands_above_a_sweeps_tombstone(
    ch: KeptCH,  # noqa: F811
    world: _World,
) -> None:
    """Fails when a write that answers before its verdict is hidden under the tombstone of
    a row stored and swept since it read its key, or when a pass that starts over keeps
    its place among the writes admitted to answer first."""

    async def stored_and_swept() -> None:
        await ch.insert("loom.memory", [_row("Tuesdays", time.time_ns())])
        assert (await world.sweep()).tombstoned == 1

    out = await _set(world, before_insert=_once(stored_and_swept), wait_for_verdict=False)
    assert out.conflict_verdict == "pending"
    got = await _read_back(ch)
    assert got is not None and got.value == "Thursdays" and got.version == out.version
    await after_write.drain(timeout_s=10)
    assert set_after_answer._admitted == 0


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_set_begun_after_a_sweep_from_a_clock_ahead_is_served(
    ch: KeptCH,  # noqa: F811
    world: _World,
) -> None:
    """Fails when a write does not read the tombstone it goes over: the sweep went above a
    head from a clock a minute ahead, so a version drawn here is below its tombstone."""
    await ch.insert("loom.memory", [_row("Tuesdays", time.time_ns() + 60 * S)])
    assert (await world.sweep()).tombstoned == 1
    out = await _set(world)
    got = await _read_back(ch)
    assert got is not None and got.value == "Thursdays" and got.version == out.version


@pytest.fixture
def guard(ch: KeptCH, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: F811
    """The real pattern check over loom.blacklist, its cache loaded and inside its check
    interval. The value returned adds a pattern as another replica's `blacklist.add` does:
    the row, then the watermark, and nothing in this process."""
    ch.create(ddl("blacklist"), ddl("blacklist_version"))
    monkeypatch.setattr(blacklist_guard, "get_client", lambda: ch)
    monkeypatch.setattr(blacklist_guard.settings, "blacklist_version_check_interval_seconds", 3600)
    monkeypatch.setattr(blacklist_guard.settings, "blacklist_cache_ttl_seconds", 3600)
    for name, value in (
        ("_dirty", True),
        ("_cache", {}),
        ("_installed", -1),
        ("_invalidated", -1),
        ("_cached_version", (-1, -1)),
        ("_last_version_check", 0.0),
        ("_loaded_at", 0.0),
    ):
        monkeypatch.setattr(blacklist_guard, name, value)

    async def add(pattern: str) -> None:
        await blacklist_repo.insert_row(
            {
                "pattern_id": "00000000-0000-0000-0000-0000000000f1",
                "org": "o",
                "namespace": "n",
                "pattern": pattern,
                "pattern_type": "substring",
                "scope": "namespace",
                "reason": "",
                "created_by": "human:a",
                "hit_count": 0,
                "created_at": datetime.now(UTC).replace(tzinfo=None, microsecond=0),
                "tombstoned_at": None,
            },
            ch=ch,
        )
        await blacklist_repo.insert_version(time.time_ns(), updated_by="add:a", ch=ch)

    return add


@pytest.mark.parametrize("fields", [pytest.param({}, id="embedded"), *_PLAIN])
async def test_a_set_in_flight_with_the_refused_text_answers_422(
    ch: KeptCH,  # noqa: F811
    world: _World,
    guard: Any,
    fields: dict[str, Any],
) -> None:
    """Fails when a write that starts over is checked against the patterns this process
    read before the sweep's was added: inside the check interval it would land the refused
    text above the tombstone."""
    await ch.insert("loom.memory", [_row("Tuesdays", time.time_ns() - 10 * S)])

    async def refuse() -> None:
        await guard("tuesdays")
        assert (await world.sweep()).tombstoned == 1

    with pytest.raises(HTTPException) as refused:
        await _set(world, before_insert=_once(refuse), value="Tuesdays again", **fields)
    assert refused.value.status_code == 422
    assert refused.value.detail["code"] == "BLACKLISTED"
    assert await _read_back(ch) is None


async def test_a_bulk_entry_in_flight_with_the_refused_text_is_skipped(
    ch: KeptCH,  # noqa: F811
    world: _World,
    guard: Any,
) -> None:
    """As for memory.set, for a batch: the entry of the swept key is refused, and the entry
    of another key is written once."""
    await ch.insert("loom.memory", [_row("Tuesdays", time.time_ns() - 10 * S)])

    async def refuse() -> None:
        await guard("tuesdays")
        assert (await world.sweep()).tombstoned == 1

    out, passes = await _bulk(world, _once(refuse), "Tuesdays again")
    assert passes == 2
    assert out.skipped_blacklisted == [_KEY]
    assert await _read_back(ch) is None
    other = await _head(ch, "other")
    assert other is not None and other.value == "Fridays"


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_conditional_set_in_flight_during_a_sweep_answers_409(
    ch: KeptCH,  # noqa: F811
    world: _World,
) -> None:
    """Fails when a write whose precondition read the row the sweep deleted answers success
    for a row its tombstone hides, or lands over the deletion."""
    await ch.insert("loom.memory", [_row("Tuesdays", time.time_ns() - 10 * S)])

    async def sweep() -> None:
        assert (await world.sweep()).tombstoned == 1

    with pytest.raises(HTTPException) as refused:
        await _set(
            world,
            before_insert=_once(sweep),
            if_match_sha256=served_content_sha256("Tuesdays"),
        )
    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "PRECONDITION_FAILED"
    assert await _read_back(ch) is None


async def _bulk(world: _World, before_insert: Hook, value: str, **entry: Any) -> tuple[Any, int]:
    """memory.bulk_set of the key and of another, and its passes; `before_insert` runs
    right before the inserts of each."""
    monkeypatch = world.monkeypatch
    monkeypatch.setattr(bulk_set, "get_client", lambda: world.ch)
    insert = bulk_set._insert_batch
    passes = 0

    async def paused(*args: Any, **kw: Any) -> None:
        nonlocal passes
        passes += 1
        await before_insert()
        await insert(*args, **kw)

    monkeypatch.setattr(bulk_set, "_insert_batch", paused)
    fields = {"memory_type": "procedural", **entry}
    out = await bulk_set.handle_memory_bulk_set(
        MemoryBulkSetInput(
            org="o",
            namespace="n",
            agent="okf-sync",
            entries=[
                {"memory_key": _KEY, "value": value, **fields},
                {"memory_key": "other", "value": "Fridays", **fields},
            ],
        )
    )
    return out, passes


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_bulk_entry_in_flight_during_a_sweep_is_checked_again(
    ch: KeptCH,  # noqa: F811
    world: _World,
) -> None:
    """Fails when a batch's clean rewrite of a key a sweep deleted meanwhile is hidden, or
    when the entries of its other keys are written by both passes."""
    await ch.insert("loom.memory", [_row("Tuesdays", time.time_ns() - 10 * S)])

    async def sweep() -> None:
        assert (await world.sweep()).tombstoned == 1

    out, passes = await _bulk(world, _once(sweep), "Thursdays")
    got = await _read_back(ch)
    assert passes == 2
    assert got is not None and got.value == "Thursdays"
    assert {r.memory_key: r.version for r in out.written}[_KEY] == got.version
    others = await ch.query_all(
        "SELECT version FROM loom.memory_versions WHERE memory_key = 'other'"
    )
    assert len(others) == 1


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_set_that_starts_over_embeds_once(
    ch: KeptCH,  # noqa: F811
    world: _World,
) -> None:
    """Fails when a write that starts over sends its text to the embedding provider again."""
    await ch.insert("loom.memory", [_row("Tuesdays", time.time_ns() - 10 * S)])
    asked: list[str] = []

    class Counting:
        model_name, dim, max_input_tokens = "m", 3072, None

        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            asked.extend(texts)
            return [[1.0] + [0.0] * (self.dim - 1) for _ in texts]

    world.monkeypatch.setattr(write, "get_embedder", Counting)

    async def sweep() -> None:
        assert (await world.sweep()).tombstoned == 1

    out = await _set(world, before_insert=_once(sweep))
    got = await _read_back(ch)
    assert got is not None and got.version == out.version
    # The replaced text rides the first pass alone: the second replaces no live row.
    assert sorted(asked) == sorted(set(asked)) and "Thursdays" in " ".join(asked)


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_set_whose_key_is_swept_at_every_pass_answers_503(
    ch: KeptCH,  # noqa: F811
    world: _World,
) -> None:
    """Fails when a write keeps starting over without a bound, or stores a row it then
    refuses."""
    await ch.insert("loom.memory", [_row("Tuesdays", time.time_ns() - 10 * S)])
    passes = 0

    async def restated_and_swept() -> None:
        nonlocal passes
        passes += 1
        head = await _head(ch)
        await ch.insert("loom.memory", [_row("Tuesdays", head.version + 2)])
        assert (await world.sweep()).tombstoned == 1

    with pytest.raises(ContendedBeforeCommitError):
        await _set(world, before_insert=restated_and_swept)
    assert passes == write.settings.pg_admission_rounds
    assert await _read_back(ch) is None


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_wildcard_write_reads_a_live_proposal_before_a_newer_deleted_head(
    ch: KeptCH,  # noqa: F811
) -> None:
    """Fails when, with deleted heads read too, a newer deleted head of one agent hides the
    live row of another from a write under the agent `*`: a row waiting for its review is not
    served, so the served-first order alone puts the deleted one before it."""
    now = time.time_ns()
    waiting = {"agent": "b", "status": "proposed"}
    deleted = {"agent": "c", "status": "tombstoned", "tombstoned_at": datetime(2026, 9, 12)}
    rows = [
        {**_row("Tuesdays", now - 20 * S), **waiting},
        {**_row("Tuesdays", now), **deleted, "memory_id": "00000000-0000-0000-0000-0000000001ff"},
    ]
    await ch.insert("loom.memory", rows)
    [head] = await memory_repo.live_heads_of_key(
        Identity(org="o", namespace="n", agent="*"),
        _KEY,
        scope=WHOLE_NAMESPACE,
        strong=True,
        include_tombstoned=True,
        ch=ch,
    )
    assert (head.agent, head.tombstoned_at) == ("b", None)


# ------------------------------------------------------------- the vectors of a deleted row


async def _update(world: _World, value: str) -> Any:
    world.monkeypatch.setattr(update, "get_client", lambda: world.ch)
    return await update.handle_memory_update_by_id(
        MemoryUpdateByIdInput(org="o", memory_id=_MID, value=value), in_namespace="n"
    )


def _vector(version: int, value: str = "Tuesdays") -> dict[str, Any]:
    dim = 3072
    return memory_repo.build_embedding_row(
        **_ID,
        memory_key=_KEY,
        memory_type="semantic",
        version=version,
        embedding_model="m",
        embedding_dim=dim,
        embedding=[0.1] * dim,
        memory_key_embedding=[0.1] * dim,
        memory_key_embedding_dim=dim,
        content_sha256=_row(value, 1)["content_sha256"],
        status="active",
    )


@pytest.mark.copy_head_check
@pytest.mark.usefixtures("no_blacklisted_values")
@pytest.mark.parametrize("by", ["sweep", "delete"])
async def test_a_deletion_retires_a_vector_copied_above_its_tombstone(
    ch: KeptCH,  # noqa: F811
    world: _World,
    by: str,
) -> None:
    """Fails when the text of a deleted memory stays a search candidate through a copy of its
    vector, such as a verdict's, whose version is above the deletion's."""
    drawn = time.time_ns() - 10 * S
    await ch.insert("loom.memory", [_row("Tuesdays", drawn)])
    await ch.insert("loom.memory_embeddings", [_vector(drawn)])
    await ch.insert("loom.memory_embeddings", [_vector(time.time_ns() + 60 * S)])
    if by == "sweep":
        assert (await world.sweep()).tombstoned == 1
    else:
        await hm.handle_memory_delete(MemoryDeleteInput(**_ID, memory_key=_KEY))
    assert (await _head(ch)).tombstoned_at is not None
    assert await _live_vectors(ch) == []


@pytest.mark.copy_head_check
@pytest.mark.usefixtures("no_blacklisted_values")
@pytest.mark.parametrize("by", ["sweep", "delete"])
async def test_a_deletion_keeps_the_vector_of_a_newer_live_write(
    ch: KeptCH,  # noqa: F811
    world: _World,
    by: str,
) -> None:
    """Fails when a deletion that finds a vector above its tombstone retires it without
    reading whose it is: a write that landed after the deletion keeps its own."""
    drawn = time.time_ns() - 10 * S
    await ch.insert("loom.memory", [_row("Tuesdays", drawn)])
    await ch.insert("loom.memory_embeddings", [_vector(drawn)])
    insert = ch.insert
    newer: list[int] = []

    async def then_a_write(table: str, rows: Any, **kw: Any) -> Any:
        done = await insert(table, rows, **kw)
        if table == "loom.memory" and not newer:
            newer.append((await _head(ch)).version + 2)
            await insert("loom.memory", [_row("Thursdays", newer[0])])
            await insert("loom.memory_embeddings", [_vector(newer[0], "Thursdays")])
        return done

    world.monkeypatch.setattr(ch, "insert", then_a_write)
    if by == "sweep":
        assert (await world.sweep()).tombstoned == 1
    else:
        await hm.handle_memory_delete(MemoryDeleteInput(**_ID, memory_key=_KEY))
    got = await _read_back(ch)
    assert got is not None and got.value == "Thursdays"
    assert [int(v["version"]) for v in await _live_vectors(ch)] == newer


@pytest.mark.copy_head_check
@pytest.mark.usefixtures("no_blacklisted_values")
@pytest.mark.parametrize("write_op", ["memory.set", "memory.bulk_set", "memory.update_by_id"])
async def test_a_writes_own_vector_that_lands_after_the_sweeps_mirror_is_retired(
    ch: KeptCH,  # noqa: F811
    world: _World,
    write_op: str,
) -> None:
    """Fails when a write's vector outlives its memory: the sweep deleted the row between
    the write's two inserts, and read the key's vectors before the second."""
    await ch.insert("loom.memory", [_row("Mondays", time.time_ns() - 10 * S)])
    insert = ch.insert
    swept: list[int] = []

    async def sweep() -> None:
        swept.append((await world.sweep(pattern="thursdays")).tombstoned)

    sweeps = _once(sweep)

    async def sweep_first(table: str, rows: Any, **kw: Any) -> Any:
        if table == "loom.memory_embeddings":
            await sweeps()
        return await insert(table, rows, **kw)

    async def nothing() -> None:
        return None

    world.monkeypatch.setattr(ch, "insert", sweep_first)
    if write_op == "memory.set":
        await _set(world, memory_type="semantic")
    elif write_op == "memory.bulk_set":
        await _bulk(world, nothing, "Thursdays", memory_type="semantic")
    else:
        await _update(world, "Thursdays")
    assert swept == [1] and (await _head(ch)).tombstoned_at is not None
    assert [v["memory_key"] for v in await _live_vectors(ch)] == (
        ["other"] if write_op == "memory.bulk_set" else []
    )


@pytest.mark.copy_head_check
@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_lifted_writes_vector_that_lands_after_a_sweeps_mirror_is_retired(
    ch: KeptCH,  # noqa: F811
    world: _World,
) -> None:
    """Fails when a write moved above the tombstone of an older version leaves a live vector
    of a row a sweep deleted between the two inserts of the move."""
    drawn = time.time_ns() - 10 * S
    await ch.insert("loom.memory", [_row("Mondays", drawn - S)])
    old = MemoryDeleteVersionInput(**_ID, memory_key=_KEY, version=drawn - S)
    await hm.handle_memory_delete_version(old)
    written, vector = _row("Thursdays", drawn), _vector(drawn, "Thursdays")
    await ch.insert("loom.memory", [written])
    # That deletion retired the write's first vector too, so the sweep finds none.
    retired = {"version": (await _head(ch)).version, "tombstoned_at": datetime(2026, 9, 12)}
    await ch.insert("loom.memory_embeddings", [vector, {**vector, **retired}])
    insert = ch.insert
    swept: list[int] = []

    async def sweep() -> None:
        swept.append((await world.sweep(pattern="thursdays")).tombstoned)

    sweeps = _once(sweep)

    async def sweep_first(table: str, rows: Any, **kw: Any) -> Any:
        if table == "loom.memory_embeddings":
            await sweeps()
        return await insert(table, rows, **kw)

    world.monkeypatch.setattr(ch, "insert", sweep_first)
    assert await write_fence.lift_after_insert("o", "n", [written], [vector], ch=ch)
    assert swept == [1] and (await _head(ch)).tombstoned_at is not None
    assert await _live_vectors(ch) == []
