"""Serialize ClickHouse head checks and memory inserts across serving processes."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any

from server.core import lease_writes
from server.core.ch import write_attempts, write_limit_s
from server.core.leases import SlotGroup
from server.core.naming import is_shadow
from server.core.repo_base import _CHClient
from server.memory.domain.admission import admit, other_names
from server.memory.domain.expire_reasons import is_sweep_tombstone
from server.memory.domain.proposal_review import other_name
from server.memory.store import protection_gate, review_gate, suite_gate
from server.memory.store.pg_memory import AdmissionContendedError, HeadMoved, SourceDeletedError
from server.memory.store.reads import memory_rows_by_identity_keys
from server.memory.store.rows import IdentityKey, MemoryRow, identity_key, memory_head_state
from server.observability.otel import traced


def _lease_client(ch: _CHClient) -> _CHClient:
    return ch


def _admission_wait_s() -> float:
    return write_limit_s()


def _deletion_wait_s() -> float:
    """A forget's ordered take always waits: one that may not wait refuses at once."""
    return write_limit_s()


def lease_name(key: IdentityKey) -> str:
    encoded = json.dumps(key, ensure_ascii=True, separators=(",", ":")).encode()
    return "memory_insert/" + hashlib.sha256(encoded).hexdigest()


def _unread_deletion(key: IdentityKey, live: MemoryRow | None, read: MemoryRow | None) -> bool:
    """Whether the key's head `live` is a tombstone its writer did not read. The version
    alone does not say so: a live row and a tombstone can hold one version. A write under
    the wildcard agent can read another agent's row as its head, which says nothing of the
    wildcard key's own."""
    if live is None or live.tombstoned_at is None:
        return False
    if read is None:
        return True
    return identity_key(read) == key and (
        read.tombstoned_at is None or read.version != live.version
    )


def _check_deletions(
    rows: Sequence[Mapping[str, Any]],
    current: Mapping[IdentityKey, MemoryRow],
    read_heads: Mapping[IdentityKey, MemoryRow | None],
    *,
    starts_over: bool,
    copies: bool,
) -> None:
    """Refuse a write over a tombstone it did not read, as `checked_write` says of
    `starts_over` and `copies`. Called before `admit`, which would judge the write over a
    head it is about to read again."""
    for key, read in read_heads.items() if starts_over else ():
        live = current.get(key)
        if live is not None and is_sweep_tombstone(live) and _unread_deletion(key, live, read):
            raise HeadMoved
    for row in rows if copies else ():
        key = identity_key(row)
        read = read_heads.get(key)
        if (
            read is not None
            and row.get("tombstoned_at") is None
            and _unread_deletion(key, current.get(key), read)
        ):
            raise SourceDeletedError("the memory was deleted while it was read")


@asynccontextmanager
async def checked_write(
    rows: Sequence[Mapping[str, Any]],
    *,
    expected_heads: Mapping[IdentityKey, MemoryRow | None] | None,
    ch: _CHClient,
    read_heads: Mapping[IdentityKey, MemoryRow | None] | None = None,
    starts_over: bool = False,
    copies: bool = False,
    refuse_values: bool = False,
) -> AsyncIterator[None]:
    """Every value writer takes these fences too, closing the check/insert window.

    A failed send retains its Keeper holders until all admitted inserts expire;
    an old process cannot send an insert after another holder starts its check.
    A write that fails having started no attempt, or with every attempt it started
    known to have written nothing (`ch.write_attempts`), has no insert that can still
    land, and releases them at once: an attempt that ended at the driver's read of the
    column types sent no batch, and one whose batch ClickHouse refused before the
    statement ran wrote none of it. The count is read when the block fails, so it holds
    for a block that awaits each statement it sends and starts no task, as this one
    does: the fence's own send (`refusals.record_clickhouse`) and the one caller's body
    (`insert_memory_versions`), one insert each. It sees the sends of the client and its
    driver alone, so nothing between Loom and ClickHouse may send a request again by
    itself.
    An expected head no row writes is a guard: fenced and checked, not written.
    `read_heads`: the head each writer read, a deleted one too, None for none; one of them,
    or its key's head, that holds a capture timer is checked as an expected head is.
    `starts_over`: the caller reads its heads and the patterns again on `HeadMoved`, raised
    for a key whose head is a blacklist sweep's tombstone the write did not read. The write
    may hold the text the sweep refuses, checked before the pattern was added, or a clean
    rewrite its tombstone would hide. A plain delete's is left to `app/write_fence.py`,
    which lifts the write above it.
    `copies`: each row carries what its head in `read_heads` holds. One written live over a
    head deleted since would bring the deleted text back, so it raises `SourceDeletedError`.
    A row stored in a derived shadow takes the fence of its key under the target too, so a
    check that reads a key under both names (`admission.other_names`) excludes a write
    under either. A row of the target takes its own fence alone.
    """
    keys = {identity_key(r) for r in rows}
    if expected_heads is not None and not keys.issubset(expected_heads):
        raise ValueError("expected heads must include every inserted key")
    checked_heads = dict(expected_heads or {})
    fenced_keys = keys.union(checked_heads, read_heads or {})
    from server.memory.store import refusals

    names = {lease_name(key) for key in fenced_keys}
    names.update(lease_name(other_name(k)) for k in keys if is_shadow(k[1]))
    gates: Sequence[str] = ()
    slots: Sequence[SlotGroup]
    if refuse_values:
        # A forget: the gate and every stripe of the scope its refusal binds, taken in
        # order and held while it waits for the writes in flight there.
        forget = refusals.forget_fence(rows)
        names.update(forget.names)
        gates, slots, wait_s = forget.gates, forget.slots, _deletion_wait_s()
    else:
        # A value write: its key fences and one free stripe of each scope of its rows.
        slots, wait_s = refusals.fence_slots(rows), _admission_wait_s()
    # Before the fences: no fence is held across the read of the rules or the suites.
    writer = review_gate.writer()
    with traced("memory.write.rules"):
        rules = await review_gate.rules_for(rows, writer=writer, ch=ch)
    with traced("memory.write.suites"):
        required = await suite_gate.read(rows, ch)
    async with (
        protection_gate.refusals(),
        lease_writes.fenced_many(
            sorted(names), gates=gates, slots=slots, ch=_lease_client(ch), wait_s=wait_s
        ) as mark,
    ):
        with traced("memory.write.heads"):
            current = await memory_rows_by_identity_keys(
                list(fenced_keys.union(other_names(rows, *rules, required))),
                ch=ch,
                sequential=True,
                include_tombstoned=True,
            )
        _check_deletions(rows, current, read_heads or {}, starts_over=starts_over, copies=copies)
        admit(
            rows,
            current,
            writer=writer,
            rules=rules.review,
            protection=rules.protection,
            suite=required,
        )
        # A concurrent capture can start a timer where there was none, or
        # replace it with an interval of the same length starting later. A
        # concurrent sweep can end it. Unrelated keys keep their write rules.
        for key, read in (read_heads or {}).items():
            live = current.get(key)
            if (read is not None and read.capture_demote_days is not None) or (
                live is not None and live.capture_demote_days is not None
            ):
                checked_heads[key] = read
        if checked_heads:
            # Clock skew lets independent writers choose the same head+2 version.
            if any(
                memory_head_state(current.get(key)) != memory_head_state(head)
                for key, head in checked_heads.items()
            ):
                raise AdmissionContendedError("the memory changed while it was read")
        with traced("memory.write.refusals"):
            await refusals.check_clickhouse(ch, rows)
        mark(True)
        with write_attempts() as attempts:
            try:
                if refuse_values:
                    await refusals.record_clickhouse(ch, rows)
                yield
            except BaseException:
                # Per attempt, read once the body failed: see the docstring.
                if attempts.none_may_land():
                    mark(False)
                raise
        mark(False)
