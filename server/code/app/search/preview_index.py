"""Scoped lexical postings for repeated previews on a small embedded repository."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

from server.code.app.index import erasing
from server.code.store.index import CodeRepo
from server.code.store.index.preview_parts import Inventory, inventory
from server.code.store.index.preview_reads import Key, PreviewRepo
from server.code.store.index.preview_rows import Candidates, candidates
from server.core.ttl_cache import TtlCache
from server.core.vectors.code_tables import DEFAULT_TABLE, code_vector_table
from server.settings import settings

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Entry:
    state: Inventory
    started: int
    data: Candidates | None


_entries: TtlCache[Key, _Entry] = TtlCache(120, name="code.preview_index", maxsize=3)


class PreviewCache:
    def __init__(self, entries: TtlCache[Key, _Entry]) -> None:
        self.entries = entries
        self.building = False

    async def _check(self, repo: CodeRepo, key: Key, started: int) -> Inventory | None:
        org, ns, _ = key
        state, erased = await asyncio.gather(
            inventory(repo._ch), erasing.being_erased(org, ns, since=started)
        )
        return None if erased else state

    async def for_request(self, repo: CodeRepo, key: Key) -> CodeRepo:
        now = time.monotonic()
        saved = self.entries.get(key)
        started = saved.started if saved else int(time.time())
        generation = self.entries.generation
        state = await self._check(repo, key, started)
        if state is None:
            self.entries.pop(key)
            return repo
        if generation != self.entries.generation:
            return repo
        if saved and saved.state == state and self.entries.get(key) is saved:
            return PreviewRepo(repo, key, state, saved.data) if saved.data else repo
        if self.building:
            return repo
        # Other readers can still search normally while a fill is running.
        self.building = True
        try:
            data = await candidates(repo._ch, *key, state)
            if data is not None and state != await self._check(repo, key, started):
                return repo
            if generation != self.entries.generation:
                return repo
            entry = _Entry(state, started, data)
            self.entries.put(key, entry, started=now, generation=generation)
            return PreviewRepo(repo, key, state, data) if data else repo
        finally:
            self.building = False


_cache = PreviewCache(_entries)


async def prepare(repo: CodeRepo, org: str, ns: str, model: str) -> CodeRepo:
    # Only the embedded engine owns one local, exclusive data directory.
    if settings.storage != "chdb" or model != "local" or code_vector_table(model) != DEFAULT_TABLE:
        return repo
    try:
        return await _cache.for_request(repo, (org, ns, model))
    except Exception as exc:  # noqa: BLE001 — failed preparation leaves the regular reads available
        log.debug("Code preview preparation unavailable (%s)", type(exc).__name__)
        return repo
