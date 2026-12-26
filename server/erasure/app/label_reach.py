"""The namespace saga's `label_reached.erase` step (docs/architecture/labels.md,
"Erasure"): an erasure of a label namespace reaches the rows of other namespaces labelled
with it or carrying a removal entry naming it (`labels.label_reached_rows`), and erases
those its requester may erase.

Who may erase what is decided at request time, under the request's auth
(`plan_detail`), since a step runs with no token (a resumed saga runs in the recovery
worker): the plan is stored in the request row's `detail`, which every checkpoint carries
and Postgres's ledger row keeps for a replay after a restore (`replay.PG_STEPS`). The step
erases the rows the plan admits with every version, a thread losing its title alone, the
Postgres heads first, then the ClickHouse rows, then the documents: one whose latest
version it admits through the document steps, which take every version, and one whose
latest version stays, or that its page finds written again, by the versions read alone,
with their vector copies, the rows of the revisions only they hold and the originals only
they name. A document a hold covers stays, with a `WAIT_SCOPE`
wait row naming the versions the step would take, which the release leg takes once no
hold keeps it (`release_reached`); a derived shadow's documents are held by its target's
holds. It counts the rest into `detail` as `label_outside`, less what the release takes,
which the receipt answers as `derived_outside_scope`. A rerun recomputes the same rows, so
it erases nothing twice. A row an earlier erasure left outside its requester's plan is
reached again by a later erasure of the name, since every earlier incarnation is. The
reads that decide what the step erases and counts are decision statements
(`ch.decision_reads`).
"""

from __future__ import annotations

import asyncio
import itertools
import json
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any, Final

from server.auth import machines
from server.core import instances, label_scope, pg
from server.core.ch import decision_reads
from server.core.naming import is_reserved_name
from server.core.vectors.index import state as index_state
from server.erasure.app import hold_waits
from server.erasure.domain.scopes import ERASURE_ACTOR
from server.erasure.store import steps_labels, steps_memory
from server.erasure.store import steps_pg as pg_steps
from server.erasure.store.mutations import current_saga, namespaces_of, recorded
from server.erasure.store.rows import RequestRow
from server.knowledge.app import legal_holds, vector_ivf_maintenance
from server.knowledge.domain import vector_copy
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.app import labels
from server.memory.domain.vector_index import MEMORY_SPECS

STEP: Final = "label_reached.erase"
PLAN_KEY: Final = "label_reach"
OUTSIDE_KEY: Final = "label_outside"
# The scope type of a held document's wait row. Its `decision_keys`, which for every
# other scope type name the decisions a purge must confirm, name here the versions the
# step would take, each as `VERSION_KEY` and the version: a row of this scope type holds
# no decision key.
WAIT_SCOPE: Final = "label_reached"
VERSION_KEY: Final = "version:"

# The request row of the running namespace saga, whose `detail` holds the plan.
_ROW: ContextVar[RequestRow | None] = ContextVar("label_reach_row", default=None)


@contextmanager
def request_scope(row: RequestRow) -> Iterator[None]:
    """Run a namespace saga's steps with its request row, which the step reads its plan
    from and writes its count into."""
    token = _ROW.set(row)
    try:
        yield
    finally:
        _ROW.reset(token)


def label_names(scope: str | Sequence[str]) -> list[str]:
    """The names of an erasure's scope a label can name: not a reserved name (a mirror's, a
    code store's or a shadow's)."""
    return [ns for ns in namespaces_of(scope) if ns and not is_reserved_name(ns)]


def incarnation_at(seconds: float) -> int:
    """The incarnation an erasure recorded at `seconds` gives its names
    (`namespace_incarnations.bump`): the second, in nanoseconds."""
    return int(seconds) * 1_000_000_000


async def plan_detail(org: str, names: Sequence[str]) -> str:
    """The request row's `detail` of a namespace erasure of `names`: the current request's
    reach plan (`labels.reach_plan`). A plan that reaches a namespace waits for every live
    build to run the step, since a saga an older build resumed would complete without it:
    503 `rollout_incomplete` until then, with nothing written. The reach is read from the
    label state, which outlives the rows an earlier erasure deleted, so a name whose rows
    are gone waits too."""
    if not (named := label_names(names)):
        return ""
    with decision_reads():
        reached = await labels.label_reached_rows(org, named, before=time.time_ns())
        if reached and not await instances.fleet_at_cached(label_scope.DERIVED_LABEL_MIGRATION):
            raise machines.rollout_refusal()
        return json.dumps(await labels.reach_plan(org, reached))


def outside(detail: str) -> int | None:
    """The reached rows a namespace erasure left outside its plan, as its step counted
    them; None when it holds no count."""
    try:
        value = json.loads(detail or "{}").get(OUTSIDE_KEY)
    except (ValueError, AttributeError):
        return None
    return int(value) if isinstance(value, int) else None


async def erase_label_reached(org: str, namespace: str | Sequence[str]) -> int:
    """The step: for the erased label names of the scope, each reached row the plan admits
    erased with every version, and the count of the rest written into the request row's
    `detail`. Nothing without a plan (a row an older build registered). The rows erased."""
    row = _ROW.get()
    detail: dict[str, Any] = json.loads(str(row.get("detail") or "{}")) if row else {}
    plan = detail.get(PLAN_KEY)
    names = label_names(namespace)
    if row is None or plan is None or not names:
        return 0
    erasure_id = current_saga()[0]
    reference = str(row.get("reference") or "")
    erased = left = 0
    with decision_reads():
        reached = await labels.label_reached_rows(
            org, names, before=incarnation_at(recorded().timestamp())
        )
        for n, r in reached.items():
            admitted: list[int] | None = None if plan == "org" else plan.get(n) or []
            waiting: Mapping[str, Sequence[int]] = {}
            if admitted is None or admitted:
                taken, waiting = await _erase(org, erasure_id, n, r, admitted, reference=reference)
                erased += taken
            # After the erase: a key it took whole leaves no version to count, and a held
            # document's versions its release takes are not counted.
            left += await steps_labels.count_outside(
                org, n, r.label_set_ids, r.entries, admitted, waiting=waiting
            )
    detail[OUTSIDE_KEY] = left
    row["detail"] = json.dumps(detail)
    return erased


async def _erase(
    org: str,
    erasure_id: str,
    n: str,
    r: labels.Reached,
    admitted: Sequence[int] | None,
    *,
    reference: str,
) -> tuple[int, dict[str, tuple[int, ...]]]:
    """The rows of `n` `r` reaches that `admitted` admits (None: every one), and the
    documents with an admitted version. The Postgres heads go first: their delete waits
    out every publisher that may still land a copy, which the ClickHouse deletes after it
    then find. A held document's wait row carries `reference`. The rows, documents and
    document versions erased, a held document not one of them, and the versions each held
    document's wait row names."""
    rows = 0
    if pg.enabled():
        reach = pg_steps.LabelReach(
            r.label_set_ids, r.entries, None if admitted is None else tuple(admitted)
        )
        rows += await pg_steps.delete_pg_reached(org, n, reach)
    rows += await steps_labels.erase_reached(org, n, r.label_set_ids, r.entries, admitted)
    if rows:
        # The memory index and the memory chunk index still hold vector copies of the rows
        # (a memory's family takes its chunks): each built again at its audit.
        for spec in MEMORY_SPECS:
            await index_state.request_purge(spec, org, n, actor=ERASURE_ACTOR)
    docs = await steps_labels.reached_documents(org, n, r.label_set_ids, r.entries, admitted)
    taken, waiting = await _erase_documents(org, erasure_id, n, docs, reference=reference)
    return rows + taken, waiting


@asynccontextmanager
async def _index_rebuilt(org: str, n: str) -> AsyncIterator[None]:
    """A block that erases documents or versions of `n`: the document index's rebuild,
    which drops their vector copies, asked for once after it when one had copies
    (`hold_waits.note_index_due`), as a document purge asks for it, also when the block
    failed part way, since a rerun no longer finds what was erased before it. A request
    refused after a failure is logged, so the block's own error is the one raised."""
    with hold_waits.index_due() as due:
        try:
            yield
        except BaseException:
            if due:
                await hold_waits.request_rebuild(org, n, failed=True)
            raise
    if due:
        await hold_waits.request_rebuild(org, n)


async def _erase_documents(
    org: str,
    erasure_id: str,
    n: str,
    docs: Sequence[steps_labels.ReachedDocument],
    *,
    reference: str,
) -> tuple[int, dict[str, tuple[int, ...]]]:
    """`docs`: each taken whole by the document steps, or by the versions read of it alone:
    one whose latest version stays, and one its page finds written again, whose newer
    version the step never judged. A held one stays with a `WAIT_SCOPE` wait row naming
    those versions and carrying `reference`, the reference of the erasure's ledger row,
    empty for none; ReleaseLeft when a step left one no hold covers, so the step runs
    again. The documents and versions erased, and the versions each held one's row
    names."""
    read = {d.uri: d.versions for d in docs}
    async with _index_rebuilt(org, n):
        erased, left, written = await _erase_whole(
            org, erasure_id, n, [d.uri for d in docs if d.whole], read
        )
        older = [d.uri for d in docs if not d.whole] + written
        asked = [*older, *left]
        held = await legal_holds.held_documents(org, n, asked) if asked else {}
        if any(uri not in held for uri in left):
            raise hold_waits.ReleaseLeft(left)
        await hold_waits.record_waits(
            org,
            n,
            erasure_id,
            WAIT_SCOPE,
            held,
            reference=reference,
            decision_keys={uri: version_keys(read[uri]) for uri in held},
        )
        free = {uri: read[uri] for uri in older if uri not in held}
        erased += await _erase_versions(org, erasure_id, n, free)
    return erased, {uri: read[uri] for uri in held}


async def _erase_whole(
    org: str, erasure_id: str, n: str, whole: Sequence[str], read: Mapping[str, Sequence[int]]
) -> tuple[int, list[str], list[str]]:
    """`whole`, the documents whose latest version the plan takes, through the document
    steps a page of `RELEASE_PAGE` at a time (`hold_waits.run_page`), which delete every row
    of their addresses. So each page's stored versions are read again first, and a document
    that holds a version `read` does not name is left out of the page; a version written
    after that read still goes with its page. The documents erased, those a step left, and
    those written again, which the caller takes by the versions read alone."""
    erased, left, written = 0, [], []
    for start in range(0, len(whole), hold_waits.RELEASE_PAGE):
        page = whole[start : start + hold_waits.RELEASE_PAGE]
        stored = await steps_labels.stored_versions(org, n, page)
        again = {u for u in page if not stored.get(u, frozenset()) <= set(read[u])}
        if run := [u for u in page if u not in again]:
            out = await hold_waits.run_page(org, n, run, erasure_id=erasure_id)
            erased += len(run) - len(out)
            left += out
        written += sorted(again)
    return erased, left, written


async def _erase_versions(
    org: str,
    erasure_id: str,
    n: str,
    versions: Mapping[str, Sequence[int]],
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> int:
    """The documents' `versions`, each document's latest version staying: first the
    originals no other stored version names, through the document steps
    (`hold_waits.run_originals`), then the versions' chunks and postings, their vector
    copies (`_erase_copies`, which waits with `sleep`), every row of the revisions only
    they hold, whose text goes with them (`speaker_documents.purge_revisions`: the parses,
    turn maps, held values, anchors, datasets, audit samples and published copies), and
    last their rows of `loom.documents`, which a rerun reads the versions from again. A
    version that shares its revision with one that stays holds that one's text, which
    stays. Versions with vector copies note the document index's rebuild first, so a
    delete that stops part way still has it asked. The number of versions taken, once
    every delete returned."""
    # The knowledge writes it loads import the saga's steps, which import this module.
    from server.knowledge.app import speaker_documents

    versions = {uri: vs for uri, vs in versions.items() if vs}
    if not versions:
        return 0
    if await steps_labels.versions_with_vectors(org, n, versions):
        hold_waits.note_index_due(n)
    if originals := await steps_labels.taken_originals(org, n, versions):
        await hold_waits.run_originals(org, n, originals, erasure_id=erasure_id)
    await steps_labels.delete_version_chunks(org, n, versions)
    await _erase_copies(org, erasure_id, n, versions, sleep=sleep)
    revisions = await steps_labels.taken_revisions(org, n, versions)
    for page in itertools.batched(revisions, speaker_documents.PURGE_ADDRESSES_MAX):
        await speaker_documents.purge_revisions(
            org, n, {uri: revisions[uri] for uri in page}, pass_id=erasure_id, actor=ERASURE_ACTOR
        )
    await steps_labels.delete_version_documents(org, n, versions)
    return sum(map(len, versions.values()))


async def _erase_copies(
    org: str,
    erasure_id: str,
    n: str,
    versions: Mapping[str, Sequence[int]],
    *,
    sleep: Callable[[float], Awaitable[None]],
) -> None:
    """The vector copies (`loom.chunk_ivf`) of the documents' `versions`, as the document
    step `chunk_ivf.recentre` takes a document's under a filter: once no batch of an
    earlier build's copy back-fill and no fill of the document index that read their
    chunks before their delete can still write one (the waits of
    `saga_steps.wait_out_copy_fill` and `wait_out_fill`, with `sleep`), each cluster of
    `n` moves to the mean of its rows left under the namespace's clusters lease, and the
    rows go (`vector_ivf_maintenance.recentre_and_delete`). Every cluster moves: the copy's
    retention may have taken a row of a taken version that a centroid was computed from.
    A derived shadow has no copy (`vector_copy.holds`), so only a row found there moves
    one."""
    from server.erasure.app import saga_steps  # it imports this module

    await saga_steps.wait_out_copy_fill(org, [n], sleep)
    await saga_steps.wait_out_fill(DOCUMENT_INDEX, org, [n], sleep)
    copies = steps_labels.version_copies(n, versions)
    await vector_ivf_maintenance.recentre_and_delete(
        org,
        copies,
        lambda ns, model: steps_memory.delete_chunk_ivf(org, ns, model, copies),
        whole=[n] if vector_copy.holds(n) else (),
        namespaces=[n],
        erasure=erasure_id,
    )


def version_keys(versions: Iterable[int]) -> list[str]:
    """A wait row's `decision_keys` naming `versions` (`VERSION_KEY`)."""
    return [f"{VERSION_KEY}{v}" for v in sorted(versions)]


def _named_versions(rows: Sequence[Mapping[str, Any]]) -> dict[str, frozenset[int]]:
    """address -> the versions each wait row of `rows` names (`VERSION_KEY`)."""
    return {
        str(r["source_uri"]): frozenset(
            int(str(k).removeprefix(VERSION_KEY))
            for k in r.get("decision_keys") or ()
            if str(k).startswith(VERSION_KEY)
        )
        for r in rows
    }


async def release_reached(
    org: str,
    namespace: str,
    docs: Sequence[str],
    *,
    erasure_id: str,
    rows: Sequence[Mapping[str, Any]],
) -> None:
    """A released hold's documents the step left held (`WAIT_SCOPE`): the versions each
    wait row names, those the step would have taken. Their stored versions are read first:
    a document whose stored versions are all named goes whole through the document steps,
    with any version written after the read; one written again during the hold before the
    read loses the named versions alone, since the release cannot judge the newer ones.
    Both note their vector copies for the leg's index rebuild (`hold_waits.note_index_due`),
    whose rows wait until the copies are gone. ReleaseLeft for those still held or left by
    a step. Decision statements: a short read erases a document a hold still keeps."""
    named = _named_versions(rows)
    with decision_reads():
        held = await legal_holds.held_documents(org, namespace, docs)
        free = [uri for uri in docs if uri not in held]
        stored = await steps_labels.stored_versions(org, namespace, free)
        empty: frozenset[int] = frozenset()
        whole = [u for u in free if stored.get(u, empty) <= named.get(u, empty)]
        written = set(free) - set(whole)  # each has a stored version the row does not name
        taken = {u: sorted(named.get(u, empty) & stored[u]) for u in sorted(written)}
        left = list(held)
        if whole:
            left += await hold_waits.run_page(org, namespace, whole, erasure_id=erasure_id)
        await _erase_versions(org, erasure_id, namespace, taken)
    if left:
        raise hold_waits.ReleaseLeft(sorted(left))


hold_waits.RELEASE_RUNNERS[WAIT_SCOPE] = hold_waits.ReleaseRunner(run=release_reached)
