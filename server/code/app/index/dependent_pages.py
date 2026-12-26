"""Bounded reverse lookups for the dependents pass, in source-path order."""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass, field
from itertools import batched
from typing import Any

from server.code.domain.extract.py_member_reads import READ_DEPENDENCY
from server.code.domain.extract.treesitter import file_symbol_id
from server.core.ch import statement_ceilings
from server.core.ch_errors import (
    MEMORY_LIMIT_EXCEEDED_CODE,
    TOO_MANY_BYTES_CODE,
    TOO_MANY_ROWS_CODE,
    error_code,
)

logger = logging.getLogger("loom.code_index.dependents")

PYTHON_EXTS = (".py", ".pyi")

# One first page across the commit. Remaining groups start on a later drain.
PAGE_PATHS = 5000
PAGE_READS = 8
TARGETS_PER_READ = 1000
# A batch of ambiguous targets also ends at a target whose hash is a multiple of this.
# not a setting: a step's checkpoint names each lookup by its batch's targets, so another
# value moves where batches end and a retry misses each saved lookup whose batch moved.
_BATCH_END = 512
_TARGET_EDGES = ("calls", "inherits", "fixture_use", "reads", READ_DEPENDENCY)
_EDGE_KINDS = {
    "retired": _TARGET_EDGES,
    "readers": _TARGET_EDGES,
    "imports": ("includes",),
    "ambiguous": ("calls",),
}
# A read past its row, byte or memory ceiling, which a read of fewer targets can stay under.
# The client answers the server or the user running short of memory as `OverloadedError`,
# which carries no code, so a memory refusal that reaches the read is the read's own.
_OVER_CEILING = (TOO_MANY_ROWS_CODE, TOO_MANY_BYTES_CODE, MEMORY_LIMIT_EXCEEDED_CODE)


@dataclass(frozen=True)
class Scan:
    kind: str
    keys: tuple[str, ...]
    after: str = ""

    async def read(self, repo: Any, org: str, ns: str, limit: int) -> list[Page]:
        """Look ahead one path. A full last page needs no empty follow-up read. A target
        whose read alone is past the row, byte or memory ceiling gets a page of its own,
        with no paths and more to read: its lookup stays saved in `dependents_scans`, which
        makes graph answers lower bounds, and the drain reads it again in turn."""
        if self.kind == "retry":
            return [Page(self, list(self.keys[:limit]), len(self.keys) > limit)]
        paths, refused = await self._paths(repo, org, ns, self.keys, limit + 1)
        held = [Page(Scan(self.kind, (key,), self.after)) for key in refused]
        read = tuple(key for key in self.keys if key not in refused)
        if not read:
            return held
        return [Page(Scan(self.kind, read, self.after), paths[:limit], len(paths) > limit), *held]

    async def _paths(
        self, repo: Any, org: str, ns: str, keys: tuple[str, ...], limit: int
    ) -> tuple[list[str], list[str]]:
        """The first `limit` paths after the cursor that reach `keys`, in path order, and
        the keys the ceiling kept unread. A read past its row, byte or memory ceiling reads
        each half of `keys` instead: the first `limit` of the halves' paths together are the
        whole read's. One key whose read alone is past it is kept unread, and logged."""
        try:
            return await self._read(repo, org, ns, keys, limit), []
        except Exception as e:  # raised again unless a size ceiling refused it
            if error_code(e) not in _OVER_CEILING:
                raise
            if len(keys) == 1:
                logger.warning(
                    "code_ingest: dependents of %s target %s in %s/%s stay unread: "
                    "its read alone is past the row, byte or memory ceiling",
                    self.kind,
                    keys[0],
                    org,
                    ns,
                )
                return [], [keys[0]]
        half = len(keys) // 2
        first, refused = await self._paths(repo, org, ns, keys[:half], limit)
        second, more_refused = await self._paths(repo, org, ns, keys[half:], limit)
        return sorted({*first, *second})[:limit], refused + more_refused

    async def _read(
        self, repo: Any, org: str, ns: str, keys: tuple[str, ...], limit: int
    ) -> list[str]:
        # The sort key starts with the target. A path cursor alone cannot
        # bound the aggregation. A partial page must never advance the cursor.
        with statement_ceilings(
            max_execution_time=10,
            max_rows_to_read=2_000_000,
            max_bytes_to_read=256 * 1024 * 1024,
            max_memory_usage=256 * 1024 * 1024,
            max_result_bytes=16 * 1024 * 1024,
        ):
            if self.kind == "misses":
                return list(
                    await repo.live_miss_paths_for_names(
                        org, ns, list(keys), after=self.after, limit=limit
                    )
                )
            rows = await repo.live_edges_to_symbols(
                org,
                ns,
                list(keys),
                edge_kinds=list(_EDGE_KINDS[self.kind]),
                max_confidence=0.65 if self.kind == "ambiguous" else None,
                after=self.after,
                limit=limit,
            )
            return [str(row["path"]) for row in rows]


@dataclass
class Page:
    scan: Scan
    paths: list[str] = field(default_factory=list)
    more: bool = True

    def resume(self, unqueued: set[str]) -> Scan | None:
        """Only step past a path once its repair or its queue entry is durable."""
        if self.scan.kind == "retry":
            # Retried paths are staged directly, with no reverse lookup.
            rest = self.scan.keys[len(self.paths) :]
            return Scan("retry", rest) if rest else None
        after = self.scan.after
        for path in self.paths:
            if path in unqueued:
                break
            after = path
        else:
            if not self.more:
                return None
        return Scan(self.scan.kind, self.scan.keys, after)


async def first_pages(
    repo: Any,
    org: str,
    ns: str,
    *,
    modules: list[str],
    tomb_ids: list[str],
    ambiguous_ids: list[str],
    names: list[str],
    miss_paths: list[str],
    misses_full: bool,
    stop_after: float | None,
) -> list[Page]:
    """Keep the closure pass's paths if all its sites fit. Otherwise look
    up the paths still declined after the closure writes, in cursor order."""
    pages: list[Page] = []
    if names and not misses_full and len(names) <= TARGETS_PER_READ:
        pages.append(Page(Scan("misses", tuple(names)), sorted(set(miss_paths)), False))
        names = []
    files = {p: file_symbol_id(p) for p in modules}
    readers = [key for p, key in files.items() if p.endswith(PYTHON_EXTS)]
    remaining, reads = PAGE_PATHS, PAGE_READS
    for kind, targets in (
        ("retired", tomb_ids),
        ("ambiguous", ambiguous_ids),
        ("imports", list(files.values())),
        ("readers", readers),
        ("misses", names),
    ):
        # Ambiguous targets come from the live name table, which changes while a step waits.
        if kind == "ambiguous":
            batches = target_batches(targets)
        else:
            batches = list(batched(targets, TARGETS_PER_READ))
        for batch in batches:
            scan = Scan(kind, batch)
            if (
                not reads
                or not remaining
                or (stop_after is not None and time.monotonic() >= stop_after)
            ):
                pages.append(Page(scan))
                continue
            for page in await scan.read(repo, org, ns, remaining):
                pages.append(page)
                remaining -= len(page.paths)
            reads -= 1
    return pages


def target_batches(targets: list[str]) -> list[tuple[str, ...]]:
    """`targets` in batches of up to `TARGETS_PER_READ`, each ending at the limit or at a
    target whose hash is a multiple of `_BATCH_END`. Where a batch ends depends on the
    targets in it, not on how many come before, so a target added or removed changes its
    own batch, and the next only when the target ended its batch or while batches end at
    the limit. A step's retry then finds the other batches it saved as they were
    (`dependents._admit_scans`)."""
    batches: list[tuple[str, ...]] = []
    batch: list[str] = []
    for target in targets:
        batch.append(target)
        if len(batch) == TARGETS_PER_READ or _ends_batch(target):
            batches.append(tuple(batch))
            batch = []
    if batch:
        batches.append(tuple(batch))
    return batches


def _ends_batch(target: str) -> bool:
    return int.from_bytes(hashlib.sha256(target.encode()).digest()[:4]) % _BATCH_END == 0
