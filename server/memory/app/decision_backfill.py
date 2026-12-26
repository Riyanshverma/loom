"""The decision maker backfill (docs/architecture/decision-lineage.md, Versions and their
sources). An older build stored the decision extractor itself as the decision maker of
each decision it mined, which every read serves as no one (`decision_people.read_people`,
and `served_record` for the record reads). Once every live server runs the build that
never stores it (`decision_gates.maker_backfill_ready`), the lineage worker's pass
rewrites each such record of the extractor with an empty maker and no basis: org after org
in name order, a page at a time behind the keyset cursor it keeps in its stored cursor. A
round that passed the last org starts again a day later, for an org whose work waited
while it was suspended, or a record an older build wrote during a rollback.

A record is found by its maker field row (`records.records_with_maker`), never by its
JSON, and read again under its decision's review lease, never waited for. A decision
record names no memory row, so the lease is the one of the live row the extractor holds at
the record's key, as every review takes it; a deleted decision has none and takes no
lease. The record is rewritten through `records.restamp_records` without `scrub`: an
insert at a higher version, so no mutation is queued and the record-time history keeps
the earlier rows, which every read serves as no one too. A record whose JSON no longer
names the extractor while its maker field row still does (a rewrite whose field rows did
not land) is rewritten as it stands, which writes every field row again from its JSON.
The decision's memory row is not written: its statement names no maker."""

from __future__ import annotations

import json
import logging
import math
import time
import uuid
from collections import Counter
from collections.abc import Collection, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Any, Final, NamedTuple

from fastapi import HTTPException

from server.core import leases, org_registry
from server.core.errors import OverloadedError
from server.memory.app import decision_gates, decision_review
from server.memory.app import records as record_writes
from server.memory.app.decisions import parse_record_json
from server.memory.domain.decision_people import MINING_PROCESS, without_extractor
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.lineage import EXTRACTOR_WRITER
from server.memory.store import ZERO_UUID, live_ids_by_identity_keys, records
from server.workers import pass_context

log = logging.getLogger(__name__)

MAKER_PAGE: Final = 500  # not a setting: the records one turn selects
RECHECK_S: Final = 86_400  # not a setting: a round starts again a day after the last
# Before every (namespace, record id): where an org's first page starts.
START: Final = ("", ZERO_UUID)

Cursor = tuple[str, str]  # (namespace, record id) of the last record a page read


class Turn(NamedTuple):
    """One page of an org's backfill."""

    after: Cursor | None  # where the org's next page starts; None past its last record
    rewritten: int  # the records rewritten
    left: bool  # a key waits for the next turn: its lease busy, a store refusing, or the time


async def maker_backfill_turn(
    org: str, cursor: Cursor = START, limit: int = MAKER_PAGE, *, stop_at: float = math.inf
) -> Turn:
    """One page of the org's records whose maker field holds the extractor, at most
    `limit` after `cursor`; the extractor's among them rewritten key by key, under each
    decision's review lease, until `stop_at` (monotonic). A record of another writer is
    left as it is. A key whose lease another review holds is left too, and so is every key
    from the one a store refused for overload or the time reached: the turn's cursor stops
    before the first key left, so the next turn reads it again. A key this build refuses
    to write is logged and passed."""
    page, found = await records.records_with_maker(org, MINING_PROCESS, after=cursor, limit=limit)
    keys: dict[tuple[str, str], list[str]] = {}
    for r in found:
        if r.writer == EXTRACTOR_WRITER:
            keys.setdefault((r.namespace, r.memory_key), []).append(r.record_id)
    # The ids of the decisions' live rows, which name their review leases.
    live = await live_ids_by_identity_keys([(org, ns, *EXTRACTOR_WRITER, key) for ns, key in keys])
    row_ids = {(k[1], k[5]): memory_id for k, memory_id in live.items()}
    at = {pair: i for i, pair in enumerate(page)}
    # first_left: the page index of the first key left's first record; len(page) for none.
    rewritten, first_left = 0, len(page)
    for (namespace, key), ids in keys.items():
        pass_context.check_stop()
        if time.monotonic() >= stop_at:
            first_left = min(first_left, at[(namespace, ids[0])])
            break
        try:
            rewritten += await _rewrite(org, namespace, key, row_ids.get((namespace, key), ""), ids)
        except OverloadedError as e:
            first_left = min(first_left, at[(namespace, ids[0])])
            if not isinstance(e.__cause__, leases.LeaseBusy):
                break  # a store refused, not another review: the keys after it wait too
        except HTTPException as e:  # a write this build refuses, left for the next round
            log.warning(
                "decision maker backfill: key %s in namespace %s refused (%s)",
                key,
                namespace,
                e.status_code,
            )
    if first_left < len(page):
        return Turn(page[first_left - 1] if first_left else cursor, rewritten, True)
    return Turn(page[-1] if len(page) == limit else None, rewritten, False)


async def _rewrite(
    org: str, namespace: str, key: str, memory_id: str, record_ids: Sequence[str]
) -> int:
    """The records `record_ids` of the key that still name the extractor as their maker,
    read again and rewritten under the review lease of the decision's live row
    `memory_id`, never waited for (one held or unavailable raises OverloadedError); with
    no live row ('', a deleted decision) there is no review to wait for. Answers the
    records rewritten."""
    lease: AbstractAsyncContextManager[None] = (
        decision_review.review_lease(org, memory_id, wait_s=0) if memory_id else nullcontext()
    )
    async with lease:
        changes = {
            r.record_id: record_writes.RecordChange(new, read_version=r.version)
            for r in await records.key_records(org, namespace, key, MINING_PROCESS, record_ids)
            if (new := _emptied(r)) is not None
        }
        return await record_writes.restamp_records(org, namespace, SCHEMA_NAME, key, changes)


def _emptied(held: records.KeyRecord) -> dict[str, Any] | None:
    """The record `held` with no extractor as its maker: its JSON with the maker emptied,
    or as it stands when only its maker field row still names the extractor, since the
    rewrite writes every field row again from the JSON. None when neither names it."""
    record = parse_record_json(held.record_json)
    return without_extractor(record) or (record if held.field_holds else None)


async def maker_leg(
    refused: Collection[str], cursor: dict[str, Any], counts: Counter[str], stop_at: float
) -> None:
    """The backfill's share of a lineage pass, from the pass cursor's `maker` entry until
    `stop_at` (monotonic), once the fleet mark holds: org after org (`next_maker_org`; a
    refused one waits for a later round), each a page at a time until a page comes back
    short. A key left, a failure, the time or a cell gate shut since the pass began ends
    the share, and the next pass goes on from the cursor. A round that passes the last org
    stores when it ended, and the next one starts RECHECK_S after."""
    state = cursor.get("maker")
    state = state if isinstance(state, dict) else {}
    done_at = state.get("done_at")
    if type(done_at) is int and time.time() < done_at + RECHECK_S:
        return
    if not await decision_gates.maker_backfill_ready():
        return
    org = state["org"] if isinstance(state.get("org"), str) else ""
    after = _cursor(state.get("after"))
    while time.monotonic() < stop_at:
        pass_context.check_stop()
        try:
            if after is None:
                found = await records.next_maker_org(MINING_PROCESS, after=org, refused=refused)
                if found is None:
                    cursor["maker"] = {"done_at": int(time.time())}
                    break
                org, after = found, START
            if org_registry.takes_work(org, refused):
                turn = await maker_backfill_turn(org, after, stop_at=stop_at)
            elif org_registry.gate_shut():
                break  # the cell gate refuses every org: the cursor holds this one
            else:
                turn = Turn(None, 0, False)
        except Exception as e:  # noqa: BLE001 — the backfill must not stop the lineage ring
            pass_context.note_failure(e, "maker_backfill")
            break
        if turn.rewritten:
            counts["makers_emptied"] += turn.rewritten
        after = turn.after
        cursor["maker"] = {"org": org} | ({"after": list(after)} if after else {})
        pass_context.set_cursor(json.dumps(cursor))
        if turn.left:
            break
    pass_context.set_cursor(json.dumps(cursor))


def _cursor(raw: Any) -> Cursor | None:
    """A stored page cursor: a namespace and a record id. None for anything else: an org
    whose pages ended, or a cursor an operator edited, after which the round goes on with
    the next org and the next round reads the rest."""
    if not (isinstance(raw, list) and len(raw) == 2 and all(isinstance(p, str) for p in raw)):
        return None
    try:
        return (raw[0], str(uuid.UUID(raw[1])))
    except ValueError:
        return None
