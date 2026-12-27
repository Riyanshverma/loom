"""Propose each statement shape a live source's proven queries ran often enough, by enough
people, as a named operation: a private draft a namespace admin approves into the
source's spec.

A pass reads every org's ready live sources, at most `PROMOTION_ROWS_PER_PASS` of every
engine from where the last pass stopped, and counts the shapes of the ClickHouse ones with
an approved spec. A shape run at least `live_promotion_min_runs` times by at least
`live_promotion_min_principals` people within `live_promotion_window_days` becomes one
`live_operation` draft, written without a model call, unless the source's approved spec
already holds its operation or a draft of it exists, decided or not. The draft holds the
parameterised statement and the counts, never a literal. A shape none of whose records a
spec may copy is not counted, and one whose operation no spec takes is recorded once as a
decided candidate that holds nothing, so neither takes a new shape's place. Nothing is
proposed until every live process runs the migration that lets an erasure find the
records.
"""

from __future__ import annotations

import json
import logging
from typing import Final

from pydantic import ValidationError as PydanticValidationError

from server.auth import machines
from server.core import org_registry
from server.core.ch import get_client, set_query_tag
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.live.app import proven, registrations
from server.live.domain.model import SourceRow
from server.live.domain.proven import PROVEN_QUERY_MIGRATION, draft_rationale, operation_shape
from server.live.store import proven as store
from server.live.store import specs
from server.live.store.proven import ShapeCount
from server.memory.app import definition_drafts
from server.memory.domain.definitions import LIVE_OPERATION_DRAFT_KIND
from server.observability import metrics
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "live_promotion"
# not a setting: the live sources one pass reads, after the cursor
PROMOTION_ROWS_PER_PASS: Final = 500
# not a setting: the drafted shapes of one live source the count leaves out by name, which
# fit one statement parameter
SKIP_MAX: Final = 2000


def _after(cursor: str) -> tuple[str, str, str] | None:
    """The live source key (org, namespace, name) the last pass stopped after; None to
    start from the first."""
    try:
        key = json.loads(cursor or "null")
    except ValueError:
        return None
    if isinstance(key, list) and len(key) == 3 and all(isinstance(k, str) for k in key):
        return (key[0], key[1], key[2])
    return None


async def run_pass() -> dict[str, int]:
    set_query_tag(f"worker.{WORKER}")
    result = {"sources": 0, "proposed": 0}
    refused = await org_registry.work_refused()
    if refused is None:  # a shut cell gate: nothing may be taken
        return result
    if not await machines.fleet_at(get_client(), PROVEN_QUERY_MIGRATION):
        pass_context.mark_idle()
        return result
    rows = await registrations.ready_rows(
        after=_after(pass_context.resume_cursor()), limit=PROMOTION_ROWS_PER_PASS
    )
    with record_pass(WORKER) as rec:
        rec.outcome = result
        for row in rows:
            pass_context.check_stop()
            if row.engine == "clickhouse" and org_registry.takes_work(row.org, refused):
                pass_context.set_namespace(f"{row.org}/{row.namespace}")
                try:
                    result["proposed"] += await _propose(row)
                    result["sources"] += 1
                except Exception as e:  # noqa: BLE001 — one live source's failure never stops the pass
                    pass_context.note_failure(e, "live operation proposal")
            pass_context.set_cursor(json.dumps(list(row.key)))
    if len(rows) < PROMOTION_ROWS_PER_PASS:
        # The next pass starts from the first live source again.
        pass_context.set_cursor("")
    if not rows:
        pass_context.mark_idle()
    return result


async def _propose(row: SourceRow) -> int:
    """Propose each shape of `row` past the thresholds that has no operation and no draft
    yet: how many were proposed. The shapes left out are read first, so a decided one
    never takes the place of a new one among the `SHAPES_MAX` counted."""
    active = await specs.read(row.org, row.namespace, row.source_name, row.active_spec)
    known = {
        shape12
        for op in (active.operations if active is not None else ())
        if (shape12 := operation_shape(op))
    }
    claimed = await definition_drafts.claimed_resources(
        row.org, row.namespace, LIVE_OPERATION_DRAFT_KIND, f"{row.source_id}/", limit=SKIP_MAX
    )
    if len(claimed) == SKIP_MAX:
        # Past it a drafted shape is counted again, and its draft's own check skips it.
        log.warning(
            "live source %s/%s: %d drafted shapes are left out of the count by name; any "
            "other drafted shape counted is skipped by its draft",
            row.namespace,
            row.source_name,
            SKIP_MAX,
        )
    known.update(r.rpartition("/")[2] for r in claimed)
    days = settings.live_promotion_window_days
    shapes = await store.shapes_past(
        row.org,
        row.namespace,
        row.source_name,
        row.source_id,
        min_runs=settings.live_promotion_min_runs,
        min_principals=settings.live_promotion_min_principals,
        days=days,
        skip=sorted(known),
    )
    if not shapes:
        return 0
    # The pass reads for no request: every record the namespace holds counts.
    examples = await proven.newest_examples(row, {s.shape12 for s in shapes}, scope=WHOLE_NAMESPACE)
    proposed = 0
    for shape in shapes:
        pass_context.check_stop()
        # The count saw a record that may be copied, but it may have been deleted since,
        # hold a value that is not a proven query's or have its head in the namespace's
        # shadow: the shape is skipped this pass.
        if (example := examples.get(shape.shape12)) is None:
            continue
        resource_id = f"{row.source_id}/{shape.shape12}"
        rationale = draft_rationale(shape.runs, shape.principals, days)
        try:
            value = proven.draft_value(row, shape, example[1], window_days=days)
        except PydanticValidationError as e:
            await _unproposable(row, shape, resource_id, rationale, e.errors()[0]["type"])
            continue
        if await definition_drafts.propose_operation(
            row.org,
            row.namespace,
            resource_id=resource_id,
            value=value,
            supporters=shape.principals,
            rationale=rationale,
        ):
            metrics.record_live_proven(result="proposed")
            proposed += 1
    return proposed


async def _unproposable(
    row: SourceRow, shape: ShapeCount, resource_id: str, rationale: str, refusal: str
) -> None:
    """Record `shape`, whose operation no spec takes for the pydantic error type `refusal`,
    as decided: the count leaves it out from the next pass on, so it is counted and logged
    once and never takes a new shape's place."""
    if await definition_drafts.record_unproposable(
        row.org,
        row.namespace,
        resource_id=resource_id,
        supporters=shape.principals,
        rationale=rationale,
        reason=f"no spec takes the operation of this statement shape ({refusal})",
    ):
        metrics.record_live_proven(result="unproposable")
        log.warning(
            "proven query shape not proposed: registration=%s/%s shape=%s (%s)",
            row.namespace,
            row.source_name,
            shape.shape12,
            refusal,
        )
