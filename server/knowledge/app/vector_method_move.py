"""The check of a document namespace's move to a scan or to clusters: the method it
moves from serves until the recall@10 of the method it moves to, on the namespace's own
vectors, reaches the floor (`vi.RECALL_FLOOR_METHOD`).

`methods.switch` writes the move as the namespace's `build` row, `queued`, naming the
method under `method` and what serves meanwhile under `serving`, with the figures of
the graph it moves from when one serves (`domain.move_of`, `domain.kept_graph`). One
turn per namespace and pass, after the graph turns over the same state read
(`build.Plane.after_pass`), which vouch for that graph meanwhile (`build.advance`):

- `exact` reads every vector at full precision: its recall is 1, and the move is
  `ready` at once.
- `codes_first`: recall@10 of the copy read a search takes at the default page
  (`vector_index_read.copy_page`: `vi.RECALL_NEIGHBOURS` and `CANDIDATE_SPARE_KEYS`
  candidates, codes first at the deployment's multiplier), against the exact neighbours
  of `vi.RECALL_SAMPLE_VECTORS` stored vectors of the copy.
- `ivf`: recall@10 of the read the namespace's searches take once `ivf` serves, on the
  same sample. Under a `method` row that names `ivf`, through the clusters of the
  generation its `generation` row names, at the probes and the codes multiplier that
  generation recorded, as the `ivf` build's check reads them
  (`vector_ivf_build.read_candidates`); with none, the whole copy as one cluster at the
  settings' multiplier. Under a cleared override, whose searches route by no cluster
  (`vector_index_read.plan`), the copy read of the class's scan, as for `codes_first`.

At the floor the row is `ready` with the target serving and the recall, audited as
`vector_index.method_serving`: searches move to it, and the graph build drops the old
graph's partitions and writes `off` once no search reads them (`build.end_move`); an
`ivf` build begins after that. Below the floor it is `failed` with the reason
`recall_check_failed`, counted under the copy table for `LoomVectorBuildFailed`, and
audited as `vector_index.build_failed`: the method it moves from keeps serving until
the scope is set again, but a graph only for an audit period from the move's start,
the scan after it (`build.advance`), and its partitions are then dropped
(`build.end_move`). A check the pass's budget cut is written `verifying`, with its
sample, the exact neighbours scanned so far (`vector_ivf_build.recall_reference`) and
the reads of the sample so far (`READS`), and goes on in the next pass.

Each turn reads the namespace's state again first, and checks nothing for a row that
is no longer a move still to check, for a `method` row that configures another method,
or while an erasure's drop is to come. It reads the state again before its write too,
and writes nothing over a row that is no longer the move it checked: a set made while
it read the copy stands, and is checked in a later pass.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Final

from server.core import org_registry
from server.core.ch import own_write_reads, set_query_tag
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.vectors.index import build, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import IndexState
from server.embedding import get_embedder
from server.knowledge.app import ivf_routers, vector_ivf_build, vector_ivf_maintenance
from server.knowledge.domain.vector_index import CANDIDATE_SPARE_KEYS, DOCUMENT_INDEX
from server.knowledge.store import vector_copy as copy_repo
from server.observability import audit
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

QUERY_TAG: Final = "worker.knowledge_vector_index.move"
# The values of a move's `build` row its check takes a turn for: queued, or cut by a
# pass's budget.
_CHECKED: Final = frozenset({vi.QUEUED, vi.VERIFYING})
# The key of a `build` row's `detail` that holds the reads of a check a pass's budget
# cut: the read they are of (the `generation` value it routes by, '' for the whole copy
# as one cluster, `COPY_PAGE` for the copy page of the class's scan), how many sampled
# vectors it read, and what those found of their exact neighbours (`vi.neighbours_found`).
READS: Final = "move_reads"
COPY_PAGE: Final = "copy_page"

# A copy read of one query vector: the candidates nearest it.
Read = Callable[[Sequence[float]], Awaitable[list[dict[str, Any]]]]


def to_check(state: IndexState) -> vi.Move | None:
    """The move whose check is still to run, as the namespace's `build` row names it:
    queued or cut, to the method its `method` row configures (`IndexState.move`,
    `methods.configured`), a cleared override's class default included; None for any
    other row."""
    move = state.move()
    if move is None or state.build not in _CHECKED:
        return None
    return move if methods.configured(state.method or "", "documents") == move.target else None


async def run_once(after: build.AfterPass) -> dict[str, int]:
    """One pass over every document namespace whose move is still to check (`to_check`),
    of the orgs that take work, over the state the graph pass read, inside the budget
    of the worker's pass, ahead of the `ivf` builds and the upkeep. Its outcomes are
    named `move.<outcome>`; with no such namespace it reads nothing."""
    build.seed_reasons(vector_ivf_build.COPY_TABLE_NAME, (vi.RECALL_CHECK_FAILED,))
    asked = [s for s in after.states if to_check(s) is not None]
    if not asked:
        return {}
    set_query_tag(QUERY_TAG)
    model = get_embedder().model_name
    deadline = after.started + build.PASS_BUDGET_SECONDS - vector_ivf_maintenance.UPKEEP_SECONDS

    def spent() -> bool:
        pass_context.check_stop()
        return time.monotonic() > deadline

    outcome: Counter[str] = Counter()
    for state in asked:
        if not org_registry.takes_work(state.org, after.refused):
            continue
        try:
            outcome[f"move.{await turn(state, model=model, spent=spent)}"] += 1
        except Exception as e:  # noqa: BLE001 — one namespace's failure must not cost the others their check
            pass_context.note_failure(e, "vector method move")
            log.warning(
                "vector method move: %s/%s stays as it is: %s",
                log_value(state.org),
                log_value(state.namespace),
                error_summary(e),
            )
            outcome["move.errors"] += 1
    return dict(outcome)


async def turn(state: IndexState, *, model: str, spent: Callable[[], bool]) -> str:
    """Check the namespace's move, read again now, of the serving `model`: what it left
    the row as, or `waiting` when it wrote nothing."""
    now = await _now(state.org, state.namespace)
    move = to_check(now)
    if move is None or now.reset_pending:
        return "waiting"
    held = dict(now.detail)
    if move.target == vi.EXACT:
        recall: float | None = 1.0
    elif spent():
        return "waiting"
    else:
        recall = await _recall(now, held, model, spent)
    if recall is None:
        kept = {key: held.get(key) for key in (vector_ivf_build.RECALL_REFERENCE, READS)}
        return vi.VERIFYING if await _write(now, move, vi.VERIFYING, kept) else "waiting"
    checked = {"recall": recall, vector_ivf_build.RECALL_REFERENCE: None, READS: None}
    if recall >= vi.RECALL_FLOOR_METHOD:
        return await _serve(now, move, checked)
    return await _fail(now, move, checked)


async def _now(org: str, namespace: str) -> IndexState:
    """The namespace's state, read now with sequential consistency."""
    with own_write_reads():
        return await index_state.build_state(DOCUMENT_INDEX, org, namespace)


async def _recall(
    state: IndexState, held: dict[str, Any], model: str, spent: Callable[[], bool]
) -> float | None:
    """Recall@10 of the read the namespace's searches take once its move's target serves
    (`_read`), on the check's sample against its exact neighbours
    (`vector_ivf_build.recall_reference`), the budget checked between two reads. None
    when the budget ran out first: `held` then keeps the sample and the reads so far
    (`READS`), from which the next pass goes on while it samples and reads alike."""
    org, namespace = state.org, state.namespace
    sampled = _sampled(held)
    reference = await vector_ivf_build.recall_reference(
        org,
        namespace,
        model=model,
        detail=held,
        rows=await copy_repo.chunk_rows(org, namespace, model=model),
        seed=vi.stamp_ms(state.detail.get(vi.STARTED_AT)) or 0,
        spent=spent,
    )
    if _sampled(held) != sampled:
        held.pop(READS, None)  # the reads kept are of another sample
    if reference is None:
        return None
    sample, exact = reference
    # Searches route by a generation only for a `method` row that names `ivf`.
    route, read = await _read(org, namespace, model=model, routed=state.method == vi.IVF)
    done, hits, wanted = _reads_kept(held.get(READS), route)
    for at in range(done, len(sample)):
        if at > done and spent():
            held[READS] = {"of": route, "done": at, "hits": hits, "wanted": wanted}
            return None
        own, vector = sample[at]
        got, _by_key, of = vector_ivf_build.neighbours_read(own, exact[at], await read(vector))
        hits, wanted = hits + got, wanted + of
    return vi.recall(hits, wanted)


def _sampled(held: Mapping[str, Any]) -> object:
    """The sampled keys a check's detail keeps (`vector_ivf_build.RECALL_REFERENCE`)."""
    kept = held.get(vector_ivf_build.RECALL_REFERENCE)
    return kept.get("keys") if isinstance(kept, dict) else None


def _reads_kept(kept: object, route: str) -> tuple[int, int, int]:
    """The sampled vectors a cut check read (`READS`), and what they found of how many
    exact neighbours, when they are of `route`; none for another read or a value that
    is not one."""
    if not isinstance(kept, dict) or kept.get("of") != route:
        return 0, 0, 0
    try:
        return int(kept["done"]), int(kept["hits"]), int(kept["wanted"])
    except (KeyError, TypeError, ValueError):
        return 0, 0, 0


async def _read(org: str, namespace: str, *, model: str, routed: bool) -> tuple[str, Read]:
    """The copy read a search of the namespace takes once its target serves, and the
    route its reads are kept under (`READS`). `routed` (`ivf` under a `method` row that
    names it): through the clusters of the generation the `generation` row names now,
    under its value, at that generation's probes and multiplier (the settings' at
    least), or with none, under '', the whole copy as one cluster at the settings'
    multiplier; each at the default page's candidates (`vi.CANDIDATE_COUNT`), as the
    `ivf` build's check reads. Else, under `COPY_PAGE`, the copy page of the class's
    scan at the default page (`vector_index_read.copy_page`): codes first at the
    deployment's multiplier, or at full precision where that scan is `exact`."""
    if not routed:
        page = vi.RECALL_NEIGHBOURS + CANDIDATE_SPARE_KEYS
        exact = methods.class_scan("documents") == vi.EXACT
        read = _whole(org, namespace, model=model, count=page, multiplier=None, exact=exact)
        return COPY_PAGE, read
    rows = await index_state.read_slots(
        DOCUMENT_INDEX, [methods.GENERATION_SLOT], org=org, namespace=namespace
    )
    value = str((rows[0] if rows else {}).get("value") or "")
    cents = (
        await ivf_routers.load_generation(org, namespace, model, value)
        if methods.generation_of(value)
        else None
    )
    if cents is None:
        one = settings.vector_ivf_codes_multiplier
        return "", _whole(org, namespace, model=model, count=vi.CANDIDATE_COUNT, multiplier=one)
    probes = max(settings.vector_ivf_probes, cents.probes)
    multiplier = max(settings.vector_ivf_codes_multiplier, cents.codes_multiplier)

    async def clustered(vector: Sequence[float]) -> list[dict[str, Any]]:
        return await vector_ivf_build.read_candidates(
            org,
            namespace,
            cents,
            model=model,
            vector=vector,
            count=vi.CANDIDATE_COUNT,
            probes=probes,
            multiplier=multiplier,
        )

    return value, clustered


def _whole(
    org: str,
    namespace: str,
    *,
    model: str,
    count: int,
    multiplier: float | None,
    exact: bool = False,
) -> Read:
    """A read of `count` candidates over the namespace's whole copy: codes first with a
    shortlist of `count` x `multiplier` (the deployment's for None), or at full precision
    for `exact`."""

    async def read(vector: Sequence[float]) -> list[dict[str, Any]]:
        return await copy_repo.candidates(
            org,
            [namespace],
            model=model,
            vector=vector,
            count=count,
            seconds=copy_repo.FILL_SECONDS,
            multiplier=multiplier,
            exact=exact,
        )

    return read


async def _serve(state: IndexState, move: vi.Move, checked: dict[str, Any]) -> str:
    """Write the move `ready` with its target serving, and audit it, naming what served
    before as the status did (`methods.served`)."""
    recall = checked["recall"]
    if not await _write(state, move, vi.READY, {**checked, vi.SERVING: move.target}, vi.READY_AT):
        return "waiting"
    moved_from = methods.served(move.serving, "documents")
    log.info(
        "vector method move %s/%s: %s serves after %s, recall %s",
        log_value(state.org),
        log_value(state.namespace),
        move.target,
        moved_from,
        recall,
    )
    await audit.emit(
        build.METHOD_SERVING_EVENT,
        org=state.org,
        namespace=state.namespace,
        actor=DOCUMENT_INDEX.actor,
        subject={
            "index": DOCUMENT_INDEX.index_name,
            "method": move.target,
            "recall": recall,
            "moved_from": moved_from,
        },
    )
    return vi.READY


async def _fail(state: IndexState, move: vi.Move, checked: dict[str, Any]) -> str:
    """Write the move `failed` below the floor, the method it moves from still serving,
    count it under the copy table and audit it, naming what serves as the status does
    (`methods.served`)."""
    recall = checked["recall"]
    if not await _write(state, move, vi.FAILED, {**checked, "reason": vi.RECALL_CHECK_FAILED}):
        return "waiting"
    build.record_failed(vector_ivf_build.COPY_TABLE_NAME, vi.RECALL_CHECK_FAILED)
    serving = methods.served(move.serving, "documents")
    log.warning(
        "vector method move %s/%s to %s failed: recall %s; %s keeps serving",
        log_value(state.org),
        log_value(state.namespace),
        move.target,
        recall,
        serving,
    )
    await audit.emit(
        build.BUILD_FAILED_EVENT,
        org=state.org,
        namespace=state.namespace,
        actor=DOCUMENT_INDEX.actor,
        subject={
            "index": DOCUMENT_INDEX.index_name,
            "method": move.target,
            "reason": vi.RECALL_CHECK_FAILED,
            "recall": recall,
            "serving": serving,
        },
    )
    return vi.FAILED


async def _write(
    state: IndexState, move: vi.Move, value: str, changes: Mapping[str, Any], *stamp: str
) -> bool:
    """Write the namespace's `build` row as `value`, the row read now with `changes`
    over it (a key whose change is None leaves), its times kept, unless the pass was
    stopped or that row is no longer the move the turn checked: a set, or a graph turn
    of another process, wrote it meanwhile. Whether it wrote."""
    pass_context.check_stop()
    now = await _now(state.org, state.namespace)
    began = now.detail.get(vi.STARTED_AT) == state.detail.get(vi.STARTED_AT)
    if to_check(now) != move or not began or now.reset_pending:
        return False
    detail = {k: v for k, v in {**now.detail, **changes}.items() if v is not None}
    await build.rewrite(DOCUMENT_INDEX, now, value, detail, *stamp)
    return True
