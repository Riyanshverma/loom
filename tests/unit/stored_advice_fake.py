"""`loom.stored_advice` and its key leases as every process of one deployment shares them,
on a test's clock, for the tests of `server.memory.app.stored_advice` and its callers."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core import leases
from server.memory.app import stored_advice
from server.memory.store import stored_advice as store
from tests.unit.clock_fake import ManualClock

_EPOCH = datetime(2026, 1, 1)


class StoredAdvice:
    """The rows, each body passed through JSON as the table holds it, and the leases.
    `install` puts them and the clock in place of the real ones."""

    def __init__(self, clock: ManualClock) -> None:
        self.clock = clock
        self.rows: dict[stored_advice.AdviceKey, tuple[datetime, Any]] = {}
        self.held = False  # another process holds every lease
        self.lease_store_down = False
        self.taken: list[str] = []
        self.released: list[str] = []
        self.reads = 0

    def install(self, monkeypatch: pytest.MonkeyPatch) -> StoredAdvice:
        monkeypatch.setattr(store, "read", self.read)
        monkeypatch.setattr(store, "write", self.write)
        monkeypatch.setattr(leases, "take", self.take)
        monkeypatch.setattr(leases, "release_shielded", self.release_shielded)
        monkeypatch.setattr(stored_advice, "naive_utc_now_ms", lambda: self.at(0))
        return self

    def at(self, age_s: float) -> datetime:
        """The time `age_s` seconds before the clock's."""
        return _EPOCH + timedelta(seconds=self.clock.t - age_s)

    def put(self, key: stored_advice.AdviceKey, age_s: float, body: Any) -> None:
        self.rows[key] = (self.at(age_s), _through_json(body))

    async def read(self, key: stored_advice.AdviceKey) -> tuple[datetime, Any] | None:
        self.reads += 1
        if key not in self.rows:
            return None
        computed_at, body = self.rows[key]
        return computed_at, _through_json(body)

    async def write(self, key: stored_advice.AdviceKey, computed_at: datetime, body: Any) -> None:
        self.rows[key] = (computed_at, _through_json(body))

    async def take(self, name: str, *, ttl_s: float) -> str | None:
        if self.lease_store_down:
            raise leases.LeaseUnavailable(name)
        if self.held:
            return None
        self.taken.append(name)
        return name

    async def release_shielded(self, lease: Any) -> None:
        self.released.append(lease)


def _through_json(body: Any) -> Any:
    return json.loads(json.dumps(body))
