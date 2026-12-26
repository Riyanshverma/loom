"""Search under the Postgres authority: ClickHouse ranks, Postgres says what is current.

A read at the barrier (`admit`: every revision through each namespace's generation is in
ClickHouse, or 503 PROJECTION_BEHIND) waits for what is owed. A `memory.search` reads its
namespaces' gap from Postgres instead (`server.memory.app.search.overlay`) and waits here
only for a namespace past the overlay's cap that holds an owed delivery and the markers its
overlay does not stand for (`admit_seen`). Each memory hit is served only while the head of
its own key still shows what its document was built from (`validate`, `stale_flags`); a page
is refilled once from the ranked remainder and counts what it dropped (`stale_dropped`).
What is checked and what is not: docs/architecture/storage-authority.md, "Search".
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from server.core import pg, unconfirmed
from server.core.ch import sequential_reads
from server.core.hashing import hash_text
from server.memory.app.pg_admission import ProjectionBehindError, wait_confirmed, wait_searchable
from server.memory.app.search.telemetry import record_page
from server.memory.app.set_chunks import set_chunk_identities
from server.memory.domain.context_block import without_held_values
from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.domain.search_types import hit_row, hit_row_key, is_replaced, is_shared_row
from server.memory.store import pg_memory
from server.observability import degradations, pg_pipeline
from server.settings import settings

if TYPE_CHECKING:
    from server.memory.app.search.context import SearchContext


async def admit(
    org: str,
    namespaces: Sequence[str] | None,
    cap_s: float | None = None,
    owed: int = pg_memory.SEARCHED,
    *,
    parked: pg_memory.Parked | None = None,
) -> bool:
    """Whether the rest of the read goes sequentially, which the barrier's one statement
    decides: a revision of these namespaces (all the org's when None) still owes ClickHouse
    one of the `owed` targets, or, on a replicated ClickHouse, one of them holds an
    unconfirmed marker (`server.core.unconfirmed`): the statement captures the newest. What
    is owed is waited for first, no longer than LOOM_PG_PROJECTION_WAIT_MS (and `cap_s`, a
    re-entrant pass's time left). A wait is recorded in `loom.pg.search_wait_ms` under the
    op the request invoked. A marker on SharedMergeTree makes the read sequential, which
    sees every acknowledged insert; on self-managed replicas the wait confirms the markers
    up to it, and those its own publication of what is owed leaves (`wait_confirmed`).
    With `parked` (a search's), the statement also looks for a parked delivery of these
    namespaces owing one of `owed` (`pg_memory.Parked`): nothing waits for it, so the
    search reads without its rows and its answer names `memory.search: writes_parked` in
    `degraded`. A delivery waited for can park during the wait, which then ends without
    it, so the namespaces waited for are probed again."""
    if not pg.enabled():
        return False
    listing = await unconfirmed.listing()
    seen = await pg_memory.barrier(org, namespaces, owed, parked=parked, marked=listing is not None)
    if seen.parked:
        note_parked()
    return await admit_seen(org, namespaces, seen, listing, cap_s, owed, parked=parked)


async def admit_seen(
    org: str,
    namespaces: Sequence[str] | None,
    seen: pg_memory.Barrier,
    listing: unconfirmed.Listing | None,
    cap_s: float | None,
    owed: int = pg_memory.SEARCHED,
    *,
    parked: pg_memory.Parked | None = None,
    require_published_history: bool = False,
) -> bool:
    """The wait `admit` describes, for what a statement of the barrier's kind saw (`seen`,
    read under `listing`), and whether the rest of the read goes sequentially. The search
    overlay's gap read (`server.memory.app.search.overlay`) waits here too, for the
    namespaces past its cap that hold an owed delivery, and confirms the markers of
    `namespaces`, those it does not overlay, up to `seen.marked`.
    The proposal queue requires every delivery through that generation, including
    any that parked while the wait ran."""
    confirming = listing if listing is not None and not listing.shared else None
    if not seen.behind and not (confirming and seen.marked):
        return bool(seen.marked)
    started = time.monotonic()
    wait_s = settings.pg_projection_wait_ms / 1000
    deadline = started + (wait_s if cap_s is None else min(wait_s, cap_s))
    failure = "deadline"
    try:
        for namespace, through in sorted(seen.behind.items()):
            await wait_searchable(org, namespace, through, deadline=deadline, owed=owed)
            # A release can publish a parked delivery with a new replica marker.
            # Check both delivery states before confirming those markers.
            if require_published_history and await pg_memory.search_backlog(
                org, namespace, through, owed, include_parked_history=True
            ):
                failure = "unpublished"
                raise ProjectionBehindError(
                    "A memory delivery has not reached the proposal queue yet."
                )
        if confirming is not None:
            await wait_confirmed(
                org, namespaces, seen.marked, seen.behind, confirming, deadline=deadline
            )
    except ProjectionBehindError:
        pg_pipeline.record_search_wait(failure, _ms_since(started))
        raise
    pg_pipeline.record_search_wait("passed", _ms_since(started))
    if (
        parked
        and not seen.parked
        and await pg_memory.parked_in(org, list(seen.behind), owed, parked)
    ):
        note_parked()
    return True


def note_parked() -> None:
    degradations.partial("memory.search", "writes_parked")


def _ms_since(started: float) -> float:
    return (time.monotonic() - started) * 1000


# The wait's name in a report's `skipped` lines and, for audit and validate, coverage.
PROJECTION = "projection"
# A nested report may also read a shadow the enclosing report did not wait for.
# A covered org with no set of names means its caller found Postgres down.
_published: ContextVar[tuple[str, frozenset[str] | None] | None] = ContextVar(
    "pg_published_reads", default=None
)


_UNPUBLISHED = {
    ProjectionBehindError.code: "ClickHouse has not yet published every write the "
    "namespace committed; the report reads what it holds",
    pg.PostgresUnavailableError.code: "the Postgres authority did not answer; the report "
    "reads what ClickHouse holds, which may miss committed writes",
    pg.PgPoolBusyError.code: "every Postgres connection of this process stayed in use; the "
    "report reads what ClickHouse holds, which may miss committed writes",
}


@asynccontextmanager
async def published_reads(
    org: str,
    namespaces: Sequence[str],
    skip: Callable[[str], None] | None = None,
    *,
    down: bool = False,
) -> AsyncIterator[None]:
    """A report's reads of ClickHouse under Postgres: they start once ClickHouse holds
    every revision committed in `namespaces` so far (`admit`; a parked delivery is not
    waited for) and read sequentially when the barrier says so (a delivery owed or an
    unconfirmed marker). Past the wait, with Postgres down or with this process's
    pool full, the call fails with that 503, or, given `skip`, reads what ClickHouse holds
    and reports why through `skip`. A nested read waits only for additional
    namespaces. A caller that found Postgres down can suppress the wait with
    `down`. On ClickHouse, the reads as they are."""
    covered = _published.get()
    prior: frozenset[str] = frozenset()
    if covered is not None and covered[0] == org:
        if covered[1] is None:
            yield
            return
        prior = covered[1]
        namespaces = [name for name in namespaces if name not in prior]
        if not namespaces:
            yield
            return
    sequential = True
    if not down:
        try:
            sequential = await admit(org, namespaces)
        except (ProjectionBehindError, pg.PostgresUnavailableError, pg.PgPoolBusyError) as e:
            if skip is None:
                raise
            skip(f"{e.code}: {_UNPUBLISHED[e.code]}")
    token = _published.set((org, None if down else prior.union(namespaces)))
    try:
        with sequential_reads() if sequential else nullcontext():
            yield
    finally:
        _published.reset(token)


def _judged_by_authority(hit: Any) -> bool:
    """A hit the Postgres authority can judge: a fact or anchor row of `loom.memory`, not
    a promoted `_shared` row."""
    return hit.source in ("fact", "anchor") and not is_shared_row(hit)


def doc_key(h: Any, namespace: str) -> tuple[str, str, str, str, str]:
    """A hit's (namespace, agent, user_id, session_id, memory_key), the namespace the one
    its row is in (`stored_namespace`): a labelled row's head is in its target's derived
    shadow, not in the target the hit is served under. Requires `_row_identity`."""
    return (hit_row(h, namespace)[0], *h._row_identity, h.memory_key)


def doc_version(h: Any) -> int:
    """The version of the stored row a hit's document was built from."""
    return int(h.version or h._row_version)


def doc_sha256(h: Any) -> str:
    """The content hash of the stored row a hit's text came from, which the head must
    hold; '' where the leg read none, where it is no content hash, and for a hit showing
    a chunk's passage, which the chunk is judged by. A hit read back from a parked page
    has none here: the page keeps it as the hit's guidance digest (`search_pages.parked_row`)
    and the page's head read drops a hit whose head holds another
    (`guidance._head_holds_hit`)."""
    sha = hash_text(h._row_content_sha256)
    return sha if h._row_chunk is None and is_content_hash(sha) else ""


async def stale_flags(org: str, namespace: str, hits: list[Any]) -> list[bool]:
    """For each hit, whether the authority no longer serves it; none without the
    Postgres authority."""
    if not pg.enabled() or not hits:
        return [False] * len(hits)
    judged = [_judged_by_authority(h) for h in hits]
    # A chunk made into its row's hit shows the chunk's type: its row is checked by any type.
    full = {
        i: (
            *doc_key(h, namespace),
            "" if h._chunk_typed else h.memory_type,
            doc_version(h),
            doc_sha256(h),
        )
        for i, h in enumerate(hits)
        if judged[i] and h._row_identity is not None
    }
    # A hit showing a set chunk's passage: its writer's current value must still cut it.
    chunked = {
        i: (
            hit_row(h, namespace)[0],
            h._row_chunk[0],
            h._row_chunk[1],
            h.memory_key,
        )
        for i, h in enumerate(hits)
        if judged[i] and h._row_chunk is not None
    }
    live, heads = await asyncio.gather(
        pg_memory.live_versions(org, list(set(full.values()))),
        pg_memory.chunk_heads(org, list(set(chunked.values()))),
    )
    # Cut each writer's heads once, as far as the furthest chunk the page shows, so a chunk
    # written before the chunk cap was lowered still matches.
    reach: dict[tuple[str, str, str, str], int] = {}
    for i, key in chunked.items():
        _, _, index, _ = hits[i]._row_chunk
        reach[key] = max(reach.get(key, 0), index + 1)
    cut: dict[tuple[str, str, str, str], set[tuple[int, str]]] = {
        key: {
            identity
            for value, memory_type in versions
            for identity in set_chunk_identities(
                value, memory_type, key[3], at_least=reach.get(key, 0)
            )
        }
        for key, versions in heads.items()
    }
    out = []
    for i, h in enumerate(hits):
        if not judged[i]:
            out.append(False)
        elif i not in full and i not in chunked:
            out.append(True)  # its identity was not read: fail closed
        else:
            ok = i not in full or full[i] in live
            if i in chunked:
                _, _, index, sha = h._row_chunk
                ok = ok and (index, sha) in cut.get(chunked[i], set())
            out.append(not ok)
    return out


async def validate(ctx: SearchContext) -> list[Any]:
    """Drop the stale memory hits from the page and refill it from the remainder,
    updating `final_hits`, `page_tail`, `candidates_total`, `candidate_notes`,
    `stale_dropped` and `stale_versions` on `ctx`. A replaced row whose text its key still
    holds fills no place and stays in the remainder. The page as it is without the Postgres
    authority."""
    page: list[Any] = ctx.final_hits
    if not pg.enabled():
        return page
    # Room for the replaced rows the refill may pass over.
    tail = ctx.page_tail[: len(page) + sum(map(is_replaced, ctx.page_tail))]
    checked = page + tail
    stale = await stale_flags(ctx.input.org, ctx.input.namespace, checked)
    gone_hits = [h for h, s in zip(checked, stale, strict=True) if s]
    gone_ids = {id(h) for h in gone_hits}
    kept = [h for h in page if id(h) not in gone_ids]
    rest = [h for h in ctx.page_tail if id(h) not in gone_ids]
    # A stale row holds nothing: what a key holds is read from the rows left.
    fills = {id(h) for h in without_held_values([*kept, *rest])}
    kept += [h for h in tail if id(h) in fills][: len(page) - len(kept)]
    used = {id(h) for h in kept}
    # The remainder a next page serves: the rows neither used nor found stale.
    ctx.page_tail = [h for h in rest if id(h) not in used]
    ctx.final_hits = kept
    ctx.stale_dropped += len(gone_hits)
    # `candidates_total` counts distinct rows: a row goes when none of its hits is left.
    gone = {hit_row_key(h) for h in gone_hits}
    gone -= {hit_row_key(h) for h in kept} | {hit_row_key(h) for h in ctx.page_tail}
    ctx.candidates_total = max(0, ctx.candidates_total - len(gone))
    ctx.candidate_notes -= gone
    ctx.stale_versions = {
        doc_key(h, ctx.input.namespace): doc_version(h)
        for h in gone_hits
        if h._row_identity is not None
    }
    record_page(ctx)  # the page as validated, before the tiers and the floor
    return kept
