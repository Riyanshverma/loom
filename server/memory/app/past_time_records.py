"""memory.record.query at a past record time or about a world time.

The records are read from their version history (`loom.memory_record_versions`) by one
statement (`server.memory.store.record_query._build_record_query_at`): at a record time,
the records the query with no time field returned then; about a world time, the record
that applied then, one a logical key. Each item is the version row chosen, never the
record's current row; a decision version whose maker is the extractor serves an empty
maker, as every decision read does.

Two checks keep a removed record from coming back. An erasure deletes a record's version
history, so a finished one leaves nothing to read; one still running, or finished since
the read started, is found by the erasure fence, read after the content statement, and a
failed read of the ledger fails the request. The head check then reads the current row
of each record of the page: a record with no current row, or with one tombstoned where
the history's newest row is not (an erasure stamped it in place), is dropped and counted
nowhere. A redaction of a decision deletes its record and that record's history, so
nothing of it is read and no other record stands in.

The read writes nothing.
"""

from __future__ import annotations

import json
import time
from typing import Any

from server.core import label_scope
from server.core.ch import caller_shaped, get_client, sequential_reads
from server.core.ifc import copied_class
from server.core.past_time import (
    KIND_LEVELS,
    ONE_KIND,
    Gap,
    Instants,
    KindCoverage,
    ValidBasis,
    build_coverage,
    kind_coverage,
)
from server.core.read_envelope import Coverage
from server.memory.api.models_records import (
    MemoryRecordQueryInput,
    MemoryRecordQueryOutput,
    MemoryRecordRow,
)
from server.memory.app import past_time
from server.memory.app.past_time import Fence, HistoryStart
from server.memory.domain.decision_people import served_record
from server.memory.domain.provenance import fenced_class
from server.memory.store.record_query import (
    _build_record_query_at,
    record_field_states,
    record_heads,
    record_history_start,
)
from server.memory.store.rows import version_time
from server.settings import settings


def _withheld(row: dict[str, Any], fence: Fence, heads: dict[str, bool]) -> bool:
    """Whether the fence or the head check drops the record `row` was read for."""
    if fence.whole or str(row["user_id"]).lower() in fence.users:
        return True
    retired = heads.get(str(row["rid"]))
    return retired is None or (retired and not bool(row["retired_now"]))


def _item(row: dict[str, Any], states: dict[str, dict[str, str]], schema: str) -> MemoryRecordRow:
    """The version row as the read serves it: a decision's maker as every decision read
    serves it (`served_record`), whatever the version stored."""
    try:
        record = json.loads(str(row.get("record_json") or "{}"))
    except json.JSONDecodeError:
        record = {}
    rid, later = str(row["rid"]), int(row["next_version"])
    record, held = served_record(schema, record, states.get(rid, {}))
    return MemoryRecordRow(
        record_id=rid,
        memory_key=str(row.get("memory_key") or ""),
        memory_id=str(row.get("mid") or ""),
        record=record,
        field_states=held,
        status=row["status"],
        valid_at=row.get("valid_at"),
        valid_to=row.get("valid_to"),
        version=str(int(row["version"])),
        recorded_at=version_time(int(row["version"])),
        valid_basis=row.get("valid_basis"),
        since=row["since"],
        superseded_at=version_time(later) if later else None,
        # The class of the version served; one written before records stored a class is
        # read as copied.
        source_class=copied_class(fenced_class(str(row.get("source_class") or ""))),
    )


def _coverage(
    instants: Instants, namespace: str, history: HistoryStart, items: list[MemoryRecordRow]
) -> Coverage:
    """What the answer covers: the record history against the time asked, `pending`
    inside the settle window, and under a world time how many items took their start
    from the time they were first written."""
    gaps: list[Gap] = []
    if history.after_asked:
        gaps.append(Gap(kind="memory", reason="before_retained_history"))
    if not instants.settled:
        gaps.append(Gap(kind="memory", reason="pending"))
    basis: ValidBasis | None = None
    if instants.world is not None:
        undated = sum(item.valid_basis == "first_write" for item in items)
        basis = ValidBasis(stated=len(items) - undated, first_write=undated)
        if undated:
            gaps.append(Gap(kind="memory", reason="date_not_stated", count=undated))
    others = [
        KindCoverage(kind=other, level="none", reason=ONE_KIND)
        for other in KIND_LEVELS
        if other != "memory"
    ]
    return build_coverage(
        instants,
        namespace=namespace,
        kinds=[kind_coverage("memory", retained_from=history.retained_from), *others],
        gaps=gaps,
        todays=["access"],
        retention_days=None,
        valid_basis=basis,
    )


async def _history_start(
    org: str, namespace: str, record_ns: int, fence: Fence, *, held: bool
) -> HistoryStart:
    """Whether the time asked is before the namespace's record history, and with
    `past_time_retained_from` where that history starts. `held` says the answer serves
    a record: the time asked is then inside the history, and without the setting no
    statement is sent. Otherwise one statement reads the oldest version of the
    namespace's records, the records of the fenced users left out. A fence over the
    whole namespace answers as a history that holds nothing."""
    dated = settings.past_time_retained_from
    if fence.whole or (held and not dated):
        return HistoryStart()
    oldest = await record_history_start(org, namespace, sorted(fence.users))
    start = HistoryStart.of(oldest, record_ns)
    return start if dated else HistoryStart(after_asked=start.after_asked)


async def query_at(input: MemoryRecordQueryInput, instants: Instants) -> MemoryRecordQueryOutput:
    """The schema's records at `instants`, with what the answer covers. A store or a
    ledger that fails fails the request: there is no partial answer."""
    started_s = int(time.time())
    org, namespace, schema = input.org, input.namespace, input.schema_name
    label = await label_scope.scope(org, [namespace])
    sql, params = _build_record_query_at(input, instants.record_ns, instants.world, label)
    # the caller's filters shape the statement: the caller-shaped ceilings apply
    with sequential_reads(), caller_shaped():
        rows = await get_client().query_all(sql, params=params)
    page = [dict(r) for r in rows[: input.limit]]
    # After the content statement: an erasure that started during it is seen.
    fence = await past_time._fence(org, namespace, started_s)
    pairs = [(str(r["memory_key"]), str(r["rid"])) for r in page]
    with sequential_reads():
        heads = await record_heads(org, namespace, schema, pairs) if pairs else {}
        served = [r for r in page if not _withheld(r, fence, heads)]
        kept = [str(r["rid"]) for r in served]
        states = await record_field_states(org, namespace, schema, kept) if kept else {}
        history = await _history_start(org, namespace, instants.record_ns, fence, held=bool(served))
    items = [_item(r, states, schema) for r in served]
    return MemoryRecordQueryOutput(
        rows=items,
        # A fence over the whole namespace drops every record, counted nowhere.
        truncated=not fence.whole and len(rows) > input.limit,
        coverage=_coverage(instants, namespace, history, items),
    )
