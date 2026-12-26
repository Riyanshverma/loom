"""What a ClickHouse memory insert checks of its keys' current heads inside its fences
(`server/memory/store/write_fence.py::checked_write`): a write over a head a blacklist sweep
deleted since the write read it starts over, and a live copy of a row deleted since the copy
read it is refused, each before any other rule judges it."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import pytest

from server.memory.domain.expire_reasons import SWEEP_REASON_PREFIX, is_sweep_tombstone
from server.memory.store import MemoryRow, refusals, review_gate, suite_gate, write_fence
from server.memory.store.pg_memory import HeadMoved, SourceDeletedError
from server.memory.store.rows import IdentityKey, build_memory_version_row, identity_key
from server.memory.store.suite_gate import SuiteAnswer

_NOW = datetime(2026, 9, 12)
_DELETED = {"status": "tombstoned", "tombstoned_at": _NOW, "expire_reason": ""}
_SWEPT = _DELETED | {"expire_reason": f"{SWEEP_REASON_PREFIX}p1"}


def _row(version: int = 100, **over: Any) -> MemoryRow:
    base: dict[str, Any] = {
        "memory_id": "22222222-2222-2222-2222-222222222222",
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": "a secret",
        "confidence": 0.8,
        "version": version,
        "pinned": False,
        "created_at": _NOW,
        "expires_at": None,
    }
    return MemoryRow(**(base | over))


class _Fence:
    """`checked_write` over the heads `current` holds, its fences and rules faked."""

    def __init__(self) -> None:
        self.current: list[MemoryRow] = []
        self.admitted = 0

    async def write(self, row: MemoryRow, read: MemoryRow | None, **kw: Any) -> None:
        """One insert of `row` by a writer that read `read` as its key's head."""
        new = build_memory_version_row(row)
        async with write_fence.checked_write(
            [new],
            expected_heads=None,
            read_heads={identity_key(new): read},
            ch=None,  # type: ignore[arg-type]
            **kw,
        ):
            pass


@pytest.fixture
def fence(monkeypatch: pytest.MonkeyPatch) -> _Fence:
    f = _Fence()

    async def heads(keys: list[IdentityKey], **_: Any) -> dict[IdentityKey, MemoryRow]:
        return {key: head for head in f.current if (key := identity_key(head)) in keys}

    @asynccontextmanager
    async def section(_names: list[str], **_: Any) -> AsyncIterator[Any]:
        yield lambda _owes: None

    async def rules_for(*_: Any, **__: Any) -> review_gate.CommitRules:
        return review_gate.CommitRules({}, frozenset())

    async def no_suite(*_: Any) -> SuiteAnswer:
        return SuiteAnswer()

    async def allowed(_ch: Any, _rows: Any) -> None:
        return None

    def admit(*_: Any, **__: Any) -> None:
        f.admitted += 1

    monkeypatch.setattr(write_fence, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(write_fence.lease_writes, "fenced_many", section)
    monkeypatch.setattr(write_fence, "_lease_client", lambda ch: ch)
    monkeypatch.setattr(write_fence.review_gate, "rules_for", rules_for)
    monkeypatch.setattr(suite_gate, "read", no_suite)
    monkeypatch.setattr(write_fence, "admit", admit)
    monkeypatch.setattr(refusals, "fence_slots", lambda _rows: ())
    monkeypatch.setattr(refusals, "check_clickhouse", allowed)
    return f


@pytest.mark.parametrize("tombstone", [90, 100, 102], ids=["below", "level", "above"])
@pytest.mark.parametrize("read", [_row(100), None], ids=["over_a_row", "over_no_row"])
async def test_a_value_write_over_a_sweeps_tombstone_it_did_not_read_starts_over(
    fence: _Fence, tombstone: int, read: MemoryRow | None
) -> None:
    """Fails when the write lands on a key a sweep deleted since it read the key: below the
    tombstone it is hidden, above it the refused text is live. A check by version order or by
    version alone passes some of the three."""
    fence.current = [_row(tombstone, **_SWEPT)]
    with pytest.raises(HeadMoved):
        await fence.write(_row(101, value="another text"), read, starts_over=True)
    # Before the rules: one of them would refuse the write over a head it is about to read
    # again.
    assert fence.admitted == 0


async def test_a_write_that_read_the_tombstone_lands(fence: _Fence) -> None:
    """Fails when the check forgets what the write read: its second pass, and every later
    write to the key, would start over for good."""
    swept = _row(102, **_SWEPT)
    fence.current = [swept]
    await fence.write(_row(104), swept, starts_over=True)
    assert fence.admitted == 1


@pytest.mark.parametrize(
    "head",
    [
        # Left to the lift, which moves the write above it.
        _DELETED,
        # A row restored with the sweep's marker is live.
        {"expire_reason": f"{SWEEP_REASON_PREFIX}p1"},
    ],
    ids=["a_plain_delete", "a_live_row_with_the_marker"],
)
async def test_only_a_sweeps_tombstone_starts_a_write_over(
    fence: _Fence, head: Mapping[str, Any]
) -> None:
    fence.current = [_row(102, **head)]
    assert not is_sweep_tombstone(fence.current[0])
    await fence.write(_row(104), _row(100), starts_over=True)
    assert fence.admitted == 1


@pytest.mark.parametrize("tombstone", [90, 100, 102], ids=["below", "level", "above"])
@pytest.mark.parametrize("deleted", [_DELETED, _SWEPT], ids=["by_a_delete", "by_a_sweep"])
@pytest.mark.parametrize("status", ["active", "conflicted", "superseded"])
async def test_a_copy_of_a_row_deleted_since_it_was_read_is_refused(
    fence: _Fence, tombstone: int, deleted: Mapping[str, Any], status: str
) -> None:
    """Fails when a copy stores a deleted row live again, or raises what only a value write
    has a loop for: its caller would answer 500."""
    fence.current = [_row(tombstone, **deleted)]
    with pytest.raises(SourceDeletedError):
        await fence.write(_row(104, status=status), _row(100), copies=True)
    assert fence.admitted == 0


@pytest.mark.parametrize(
    ("current", "row", "read"),
    [
        (_row(102, **_DELETED), _row(104, **_DELETED), _row(100)),
        (_row(102, **_DELETED), _row(104), _row(102, **_DELETED)),
        (_row(102, **_DELETED), _row(104), None),
        (_row(102), _row(104), _row(100)),
        (None, _row(104), _row(100)),
    ],
    ids=["a_tombstone", "a_restore", "over_no_row", "a_row_rewritten", "a_row_not_found"],
)
async def test_every_other_copy_lands(
    fence: _Fence, current: MemoryRow | None, row: MemoryRow, read: MemoryRow | None
) -> None:
    """Fails when the check refuses a second delete, a restore over the tombstone it read, or
    a copy whose row nobody deleted."""
    fence.current = [current] if current is not None else []
    await fence.write(row, read, copies=True)
    assert fence.admitted == 1


async def test_a_wildcard_write_over_its_swept_key_lands_beside_another_agents_row(
    fence: _Fence,
) -> None:
    """A write under the agent `*` reads the row of whichever agent holds the key. Fails when
    that row is compared with the tombstone of the `*` key itself: it differs on every pass,
    so the write would answer 503 for good."""
    other = _row(100, agent="b", memory_id="33333333-3333-3333-3333-333333333333")
    fence.current = [other, _row(90, agent="*", **_SWEPT)]
    await fence.write(_row(104, agent="*"), other, starts_over=True)
    assert fence.admitted == 1
