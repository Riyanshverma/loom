"""Blacklist sweep: a pattern reaches the rows written before it.

`blacklist.add` refuses future writes (422 on `memory.set`, dropped entries on the bulk
path) and filters search. A row stored before the pattern existed stays in the table,
and readers that do not go through search still see it. The sweep finds the live rows a
pattern matches — inside the caller's org, and inside the namespace for a
namespace-scoped pattern — and tombstones them through the one by-id funnel that also
mirrors the tombstone onto the embeddings table. `memory_drops` records the rows removed
by namespace, so the ledger says what a Refuse removed, and the namespace's webhooks get
a `memory.tombstoned` event per row. It matches every row of the pattern's scope, the
namespace's derived shadow and, for an org pattern, every namespace of the org included,
and answers, announces and records only those the caller's label scope admits: a match
the caller cannot read is tombstoned unannounced and uncounted, as memory.delete removes
a version it does not serve. A token narrowed to one user never reaches a sweep (no
blacklist op is in NARROW_SAFE_OPS).

Matching is the SQL twin of `server.memory.app.blacklist_guard.find_match`:
`positionCaseInsensitiveUTF8(value, pattern) > 0` for a substring pattern (in any case, like
the in-process check) and `match(value, pattern)` for a regex, as written. Both regex
matchers run RE2, and the write path compiles with `.` matching a newline as ClickHouse
does, so a sweep tombstones the rows a write of the same value would be refused for. The
match reads with sequential consistency, and each head read for its tombstone is judged
again in process: one whose text a writer has changed since stays when the pattern no
longer matches it. The tombstone lands only over the head judged: a write, a copy or a
delete that lands first refuses it, and the sweep reads and judges the row again. A write
that read its key before the tombstone and lands after it starts over
(`store.write_fence.checked_write`), so it is checked against the pattern too.

Under the Postgres authority ClickHouse may trail it. The sweep first waits until
ClickHouse holds the memory rows committed in the pattern's scope (503
PROJECTION_BEHIND past the bound), then reaches the live heads ClickHouse keeps refusing
(a parked delivery) a page at a time, and the heads it judges are the authority's.
"""

from __future__ import annotations

import asyncio
import functools
import itertools
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from operator import itemgetter
from typing import Any

from server.core import governance_journal, label_scope, naming, pg
from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now
from server.core.error_summary import error_summary
from server.core.errors import LoomServerError, ValidationError, caller_text
from server.core.logging_config import log_value
from server.memory.app import webhooks
from server.memory.app.provenance import writer_actor
from server.memory.domain.expire_reasons import SWEEP_REASON_PREFIX
from server.memory.domain.protection import protected_sql
from server.memory.store import protection_gate
from server.memory.store.lifecycle import CONTENDED_TRIES
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.store.rows import MemoryRow, stored_value_text
from server.settings import settings

log = logging.getLogger(__name__)

# not a setting: the rows one insert tombstones. It holds the write fence of each of its
# keys until it ends, and compares each head on the event loop, so a whole sweep in one
# insert would stop the writes of its keys for as long as it runs and meet more moved heads.
PART_ROWS = 500

# A sweep judges a page of texts, which takes seconds under a costly regex: on a thread of
# its own, one sweep at a time in a process, so it holds neither the event loop nor the
# threads a write's check waits for (`blacklist_guard.MATCHER_THREADS`).
_JUDGE = ThreadPoolExecutor(max_workers=1, thread_name_prefix="loom-sweep")


@dataclass(frozen=True)
class SweepResult:
    pattern_id: str
    matched: int
    tombstoned: int
    truncated: bool
    error: str = ""
    protected: int = 0  # matched rows left, for only a person may delete them


def sweep_where(pattern_type: str, scope: str, namespace: str) -> tuple[str, dict[str, Any]]:
    """The predicate's variable part and its params (org/pattern added by caller). A
    namespace pattern matches the namespace and its derived shadow."""
    parts = ["org = {org:String}", "tombstoned_at IS NULL", "status != 'tombstoned'"]
    params: dict[str, Any] = {}
    if scope == "namespace":
        parts.append("namespace IN {names:Array(String)}")
        params["names"] = naming.key_names(namespace)
    if pattern_type == "regex":
        parts.append("match(value, {pat:String})")
    else:
        parts.append("positionCaseInsensitiveUTF8(value, {pat:String}) > 0")
    return " AND ".join(parts), params


def _matcher(pattern: str, pattern_type: str) -> Callable[[str], bool]:
    """The sweep's ClickHouse predicate on a value's stored text: a substring in any case,
    or the RE2 pattern the write path runs (`.` matching a newline, as ClickHouse's `match`
    has it)."""
    if pattern_type == "regex":
        from server.memory.app.blacklist_guard import compile_regex

        compiled = compile_regex(pattern)
        return lambda text: compiled.search(text) is not None
    folded = pattern.lower()
    return lambda text: folded in text.lower()


def sweep_error_text(e: Exception) -> str:
    """A failure as the sweep answers it, "<code>: <message>": a Loom error's own code and
    message, SWEEP_FAILED for any other (the server log has its summary)."""
    if isinstance(e, LoomServerError):
        return f"{e.code}: {e}"[:200]
    return "SWEEP_FAILED: the sweep did not finish; the server log has the cause"


@dataclass
class _Tombstoner:
    """A sweep's tombstones, a namespace at a time (one restored from another's snapshot
    keeps the memory ids) and `PART_ROWS` rows at a time, each part the caller may read
    announced as it lands and the namespace's recorded in one drop row. A tombstone lands
    only over the head it judged, so `landed` holds the rows deleted and no other. A row the
    namespace's protection keeps from the caller stays (`protected`, of the rows the caller
    reads). A row whose head kept moving stays too, and `refused` holds its refusal for the
    sweep to raise once it has judged every other row."""

    org: str
    pattern_id: str
    ch: Any
    skip: Callable[[MemoryRow], bool]
    when: datetime = field(default_factory=naive_utc_now)
    landed: list[tuple[str, str]] = field(default_factory=list)  # (namespace, memory_id)
    protected: set[tuple[str, str]] = field(default_factory=set)
    refused: AdmissionContendedError | None = None

    @property
    def reason(self) -> str:
        return f"{SWEEP_REASON_PREFIX}{self.pattern_id}"[:512]

    async def tombstone(self, ids: set[tuple[str, str]], *, announced: bool = True) -> None:
        """Tombstone `ids`, (namespace, memory_id) pairs; unless `announced`, rows the
        caller may not read: no webhook, drop row, count or failure names them. Those a
        failure leaves stay live for the next sweep, as a delete leaves a version it does
        not serve."""
        from server.memory.app.drops import record_drop

        for ns, group in itertools.groupby(sorted(ids), key=itemgetter(0)):
            matched = [mid for _, mid in group]
            before = len(self.landed)
            try:
                for part in itertools.batched(matched, PART_ROWS):
                    await self._tombstone_part(ns, list(part), announced=announced)
            except Exception as e:
                if announced:
                    raise
                # an error would say such matches exist
                self._log_unread(error_summary(e))
            finally:
                # In a failure too: the ledger names what the parts before it removed.
                if n := len(self.landed) - before:
                    record_drop(self.org, ns, "blacklist.sweep", f"pattern:{self.pattern_id}", n=n)

    async def _tombstone_part(self, ns: str, ids: list[str], *, announced: bool) -> None:
        """Tombstone the rows of a part. A part with a head that moved since it was read
        lands nothing: it is read and judged again in halves, down to the row that moved,
        which gets `CONTENDED_TRIES` tries. A busy fence is no moved head: it ends the sweep,
        since each try waits up to the write limit."""
        waiting = [(ids, 1)]
        while waiting:
            part, tried = waiting.pop()
            write = functools.partial(self._tombstone_in, ns, part, announced=announced)
            try:
                done = await protection_gate.rejudged(write)
            except AdmissionContendedError as e:
                if len(part) > 1:
                    half = len(part) // 2
                    waiting += [(part[half:], 1), (part[:half], 1)]
                elif tried < CONTENDED_TRIES:
                    waiting.append((part, tried + 1))
                elif announced:
                    self.refused = e
                else:
                    self._log_unread(error_summary(e))
                continue
            if announced:
                # Before the events: a cancel between the two leaves no landed row unnamed.
                self.landed.extend((ns, str(change["memory_id"])) for change in done)
                await webhooks.announce([("memory.tombstoned", change) for change in done])

    def _log_unread(self, why: str) -> None:
        log.warning(
            "blacklist sweep %s: matches the caller does not read stay: %s",
            log_value(self.pattern_id),
            why,
        )

    async def _tombstone_in(
        self, ns: str, ids: list[str], *, announced: bool
    ) -> list[dict[str, Any]]:
        """One pass over the matches of a namespace: the rows it tombstoned. A protected
        row stays, counted once the pass lands (a refused one is judged again), and
        answered only when the caller reads it (`announced`)."""
        import server.memory.store as memory_repo

        leaves = await protection_gate.skipper(self.org, ns, "delete", counted=False, ch=self.ch)
        kept: set[tuple[str, str]] = set()

        def stays(head: MemoryRow) -> bool:
            if self.skip(head):
                return True
            if left := leaves(head):
                kept.add((ns, str(head.memory_id)))
            return left

        # `stays` judges the current text, and after a refused commit the version that
        # commit judged.
        done = await memory_repo.tombstone_cascade_by_ids(
            self.org,
            ids,
            when=self.when,
            update=lambda _e: {"expire_reason": self.reason},
            ch=self.ch,
            namespace=ns,
            skip=stays,
            skip_on=_JUDGE,
        )
        if kept:
            protection_gate.count_skipped("delete", len(kept))
        if announced:
            self.protected |= kept
        return done


async def _tombstone_parked(
    tombstoner: _Tombstoner,
    matches: Callable[[str], bool],
    *,
    scoped: str | None,
    reader: label_scope.LabelScope,
    seen: set[tuple[str, str]],
    limit: int,
) -> None:
    """Under Postgres: tombstone every parked head of the pattern's scope it matches (a
    namespace pattern's namespace and its derived shadow, or every namespace of the org),
    `limit` a page, but those ClickHouse matched (`seen`). Each is judged here, from the
    text the page read; the cascade judges its own read. Only one the caller's scope
    admits, by its name and label columns, is answered for."""
    from server.memory.store import pg_memory

    names = None if scoped is None else naming.key_names(scoped)
    after: tuple[str, int] | None = None
    while True:
        page = await pg_memory.parked_heads(tombstoner.org, names, after=after, limit=limit)
        unseen = [h for h in page if (h.namespace, h.memory_id) not in seen]
        held = await asyncio.get_running_loop().run_in_executor(
            _JUDGE, lambda rows: [h for h in rows if matches(h.value_text)], unseen
        )
        matched = {(h.namespace, h.memory_id): label_scope.admits(h, reader) for h in held}
        await tombstoner.tombstone({m for m, read in matched.items() if read})
        await tombstoner.tombstone({m for m, read in matched.items() if not read}, announced=False)
        if len(page) < limit:
            return
        after = (page[-1].namespace, page[-1].seq)


async def sweep_pattern(
    *,
    org: str,
    namespace: str,
    pattern_id: str,
    pattern: str,
    pattern_type: str,
    scope: str,
    limit: int | None = None,
    ch: Any = None,
) -> SweepResult:
    """Tombstone the live rows the pattern matches: up to `limit` that ClickHouse matched
    and the caller reads, `truncated` when there are more, as many it does not read, and
    under Postgres every live head whose row ClickHouse keeps refusing, a page at a
    time (so a sweep takes longer with the parked backlog `GET /v1/health?include=postgres`
    reports). A failed match query is answered in `error`, as is a failure after a row
    may have landed, with what is known to have; one while tombstoning before that
    raises. A failure over matches the caller does not read is answered as if they had not
    matched: they stay for the next sweep."""
    if limit is None:
        limit = settings.memory_blacklist_sweep_limit
    from server.core.repo_base import _default_client
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_memory

    # A regex the write path cannot run is the caller's to fix, and the reason names only
    # the pattern.
    try:
        matches = _matcher(pattern, pattern_type)
    except ValidationError as e:
        return SweepResult(pattern_id, 0, 0, False, error=e.message[:200])
    ch = ch or _default_client()
    authority = pg.enabled()
    where, params = sweep_where(pattern_type, scope, namespace)
    params.update({"org": org, "pat": pattern, "lim": int(limit) + 1})
    scoped = namespace if scope == "namespace" else None
    # Each match is judged by the caller's label scope: one it may not read is removed
    # too, and never answered or announced.
    reader = await label_scope.scope(org, None if scoped is None else [scoped])
    served = label_scope.namespaces_sql(reader, params)
    # The rows the match reads: the namespace's and its derived shadow's (`sweep_where`).
    await pg_validation.admit(
        org, None if scoped is None else naming.key_names(scoped), owed=pg_memory.MEMORY_ROW
    )
    try:
        # A write acts on what it reads: a row published moments ago is matched too.
        with sequential_reads():
            # A page of the matches the caller reads and one of the rest, so a match it
            # cannot read never takes a read one's place or reads as more to sweep.
            rows = await ch.query_all(
                f"""
                SELECT memory_id, namespace, {served} AS served FROM loom.memory FINAL
                WHERE {where}
                -- the rows a person stands behind come last: the sweep leaves them where
                -- the rule is on
                ORDER BY {protected_sql()}
                LIMIT {{lim:UInt32}} BY served
                """,
                params=params,
            )
    except Exception as e:  # noqa: BLE001 — a failed sweep must not fail the add
        log.warning(
            "blacklist sweep %s: match query failed: %s",
            log_value(pattern_id),
            error_summary(e),
        )
        # The driver's text can carry the statement and the server's address.
        return SweepResult(
            pattern_id, 0, 0, False, error=f"the match query failed ({caller_text(e)})"
        )

    def no_match(head: Any) -> bool:
        return not matches(stored_value_text(head))

    read = [(str(r["namespace"]), str(r["memory_id"])) for r in rows if r["served"]]
    unread = [(str(r["namespace"]), str(r["memory_id"])) for r in rows if not r["served"]]
    truncated = len(read) > limit
    found, hidden = set(read[:limit]), set(unread[:limit])
    tombstoner = _Tombstoner(org, pattern_id, ch, no_match)

    def result(error: str = "") -> SweepResult:
        # What ClickHouse matched that the caller reads, and the parked heads it tombstoned or
        # left protected.
        landed = tombstoner.landed
        unseen = sum(row not in found for row in landed)
        kept = tombstoner.protected
        unseen += len(kept - found)
        return SweepResult(
            pattern_id, len(found) + unseen, len(landed), truncated, error, protected=len(kept)
        )

    if not found and not hidden and not authority:  # nothing to tombstone or record
        return result()
    # The record names the pattern, which the journal seals: replayed, it tombstones what
    # the pattern matches. A long one is named by its SHA-256; its row keeps the text.
    # Under Postgres the parked heads are judged page by page inside it, so a sweep there
    # that matches nothing is recorded too.
    removal = governance_journal.removal(
        "blacklist.sweep",
        org=org,
        namespace=namespace,
        body={
            "pattern_id": pattern_id,
            **governance_journal.text_field("pattern", pattern),
            "pattern_type": pattern_type,
            "scope": scope,
        },
        actor=writer_actor(),
        filed_on="namespace" if scope == "namespace" else "org",
    )
    try:
        async with removal:
            await tombstoner.tombstone(found)
            await tombstoner.tombstone(hidden, announced=False)
            if authority:
                seen = found | hidden
                await _tombstone_parked(
                    tombstoner, matches, scoped=scoped, reader=reader, seen=seen, limit=limit
                )
            if tombstoner.refused is not None:
                raise tombstoner.refused
    except Exception as e:  # once a row may have landed, the answer names what did
        if not found and not authority:
            # On ClickHouse the removal was for matches the caller does not read alone: it
            # answers as a sweep that matched nothing, since an error would say they exist.
            log.warning(
                "blacklist sweep %s: matches the caller does not read stay: %s",
                log_value(pattern_id),
                error_summary(e),
            )
            return result()
        # By the rows the caller reads alone: which answer it gets would else say that it
        # has matches it cannot read.
        if not tombstoner.landed and not pg.may_have_committed(e):
            raise
        # A summary only: the rows this path writes match the pattern, often a secret.
        log.warning(
            "blacklist sweep %s: stopped after %d: %s",
            log_value(pattern_id),
            len(tombstoner.landed),
            error_summary(e),
        )
        return result(sweep_error_text(e))
    return result()
