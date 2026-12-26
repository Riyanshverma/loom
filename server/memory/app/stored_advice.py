"""context.pack's advice, computed once for the deployment.

A namespace's health summary and an agent's mentor read each take seconds of scans. Kept
in one process's cache alone, each would be computed by every web worker, and again by
every process after a deploy. The answer is a row of `loom.stored_advice` that every
process reads (`get`). A row older than the TTL is computed again by one process at a
time, under the key's deployment lease, while the others serve it until it is twice the
TTL old. A process that finds no row it may serve computes its own.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple

from server.core import leases
from server.core.datetimes import naive_utc_now_ms
from server.memory.store import stored_advice as store
from server.memory.store.stored_advice import AdviceKey

__all__ = ["RECHECK_S", "Advice", "AdviceKey", "Computed", "get"]

log = logging.getLogger(__name__)

# not a setting: how long a computing process keeps a key from the others at most, far
# longer than a read or an audit takes; past it another process may compute the key too.
LEASE_TTL_S = 300
# not a setting: how long a process serves a row that another process is computing again
# before it reads the row again.
RECHECK_S = 30

type Body = dict[str, Any]
# A computed body, and whether every part of it was read: only a whole one is stored.
type Computed = tuple[Body, bool]


@dataclass(frozen=True)
class Advice[T]:
    value: T
    age_s: float  # seconds since its compute started; 0 when computed here
    keep_s: float  # how long the caller serves `value` before it asks again


async def get[T](
    key: AdviceKey,
    compute: Callable[[], Awaitable[Computed]],
    parse: Callable[[Body, datetime], T],
    *,
    ttl_s: float,
    retry_s: float,
) -> Advice[T]:
    """The key's advice and how long the caller keeps it:

    - stored and younger than `ttl_s`: served;
    - stored and younger than twice `ttl_s`: computed again under the key's lease; the
      stored one serves while another process holds it (`RECHECK_S` at most), while the
      lease store cannot answer, for `retry_s` after a compute that raised, and as long as
      it may after one that missed a part;
    - otherwise computed here: a compute that raises raises, and one that missed a part
      serves this process alone, unstored.

    A stored body `parse` cannot read counts as none; a failed read of the table raises,
    with no compute."""
    found = await _read(key, parse)
    if found is None or found.age_s >= 2 * ttl_s:  # nothing stored that may serve
        advice, _ = await _compute_and_store(key, compute, parse, ttl_s)
        return advice
    value, age_s = found
    if age_s < ttl_s:
        return Advice(value, age_s, ttl_s - age_s)
    left_s = 2 * ttl_s - age_s
    try:
        lease = await leases.take(_lease_name(key), ttl_s=LEASE_TTL_S)
    except leases.LeaseUnavailable as exc:
        log.warning(
            "stored advice %s of %s/%s lease unavailable: %s", key.kind, key.org, key.namespace, exc
        )
        return Advice(value, age_s, left_s)
    if lease is None:
        return Advice(value, age_s, min(RECHECK_S, left_s))
    try:
        advice, whole = await _compute_and_store(key, compute, parse, ttl_s)
    except Exception as exc:  # noqa: BLE001 — the stored advice serves while it may
        log.warning(
            "stored advice %s of %s/%s not computed: %s", key.kind, key.org, key.namespace, exc
        )
        keep_s = min(retry_s, left_s)
    else:
        if whole:
            return advice
        # Served as long as it may, which is under `ttl_s`: a step that keeps failing costs
        # each process one compute a TTL.
        keep_s = left_s
    finally:
        await leases.release_shielded(lease)
    return Advice(value, age_s, keep_s)


class _Stored[T](NamedTuple):
    value: T
    age_s: float  # seconds since its compute started


async def _read[T](key: AdviceKey, parse: Callable[[Body, datetime], T]) -> _Stored[T] | None:
    """The key's stored advice, or None when no row is stored or `parse` cannot read it."""
    found = await store.read(key)
    if found is None:
        return None
    computed_at, body = found
    try:
        value = parse(body, computed_at)
    except (KeyError, TypeError) as exc:
        # A body of another shape under the same kind: computed again and overwritten.
        log.warning(
            "stored advice %s of %s/%s unreadable: %r", key.kind, key.org, key.namespace, exc
        )
        return None
    return _Stored(value, max(0.0, (naive_utc_now_ms() - computed_at).total_seconds()))


def _lease_name(key: AdviceKey) -> str:
    # Hashed: an agent name has no length limit and may hold a NUL, which a lease name
    # cannot (`leases._storable`).
    parts = (key.kind, key.org, key.namespace, key.agent, str(key.window_seconds))
    digest = hashlib.sha256("\0".join(parts).encode()).hexdigest()
    return "stored_advice:" + digest[:32]


async def _compute_and_store[T](
    key: AdviceKey,
    compute: Callable[[], Awaitable[Computed]],
    parse: Callable[[Body, datetime], T],
    ttl_s: float,
) -> tuple[Advice[T], bool]:
    """The advice computed now, kept for `ttl_s`, and whether it is whole: only a whole one
    is stored."""
    computed_at = naive_utc_now_ms()
    body, whole = await compute()
    if whole:
        try:
            await store.write(key, computed_at, body)
        except Exception as exc:  # noqa: BLE001 — the advice computed still serves this process
            log.warning(
                "stored advice %s of %s/%s not stored: %s", key.kind, key.org, key.namespace, exc
            )
    return Advice(parse(body, computed_at), 0.0, ttl_s), whole
