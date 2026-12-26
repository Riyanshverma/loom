"""Proven queries (`server.live.domain.proven`): the record of each ad hoc ClickHouse
statement an answer cited (`keep`), written through the memory write path as a shared row
of its live source's namespace, and those a refusal offers over the tables a refused
statement names (`examples`), noted as served once the refusal lists them
(`note_served`).

A record is written by its asker (`writer_actor`), who must hold `writer` on the source's
namespace, under the label `memory.set` gives the asker's write in the same request, so
the asker's user erasure removes it. Every reader of the namespace recalls it, so an
answer that read a live result only some of them read keeps none, and so does a write
whose label names anything: `memory.set` would store it in the namespace's derived
shadow, under the person's handle for a person's entry, where no refusal offers it. No
log line holds a statement, a literal, a table name or a run id: a record is named by its
live source and the start of its shape.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError as PydanticValidationError

from server.auth import authz
from server.core import instances
from server.core.ch import query_step_tag, set_query_tag
from server.core.errors import LoomServerError, wire_code
from server.live.api.models import ProvenQueryOut
from server.live.app import registrations
from server.live.domain import sqltext
from server.live.domain.leg_identity import PERSON_MODES
from server.live.domain.model import SourceRow, op_mode
from server.live.domain.proven import (
    EXAMPLES_MAX,
    PROVEN_QUERY_MIGRATION,
    CitedStatement,
    ProvenParam,
    ProvenValue,
    proven_tables,
    record_key,
    record_tags,
    run_tag,
    table_tags,
)
from server.live.store import proven as store
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import labels
from server.memory.app.query import MemoryRow, note_shared_served, shared_rows
from server.memory.app.write import MEMORY_SET, handle_memory_set
from server.memory.domain.delete_marks import proven_trace
from server.memory.domain.memory_types import PROVEN_QUERY
from server.observability import metrics
from server.operations.base import Role

log = logging.getLogger(__name__)

# A proven query a refusal may list, and the record the request is served it from.
type Offer = tuple[MemoryRow, ProvenQueryOut]


async def keep(
    org: str, run_id: str, statements: Sequence[CitedStatement], reads: Iterable[str]
) -> None:
    """One record per statement shape of each live source the answer `run_id` cited, in
    the source's namespace: every statement of an answer whose live calls, by the
    addresses they read rows under (`reads`), read what not every reader of the namespace
    reads (`_namespace_wide`) is skipped, and so is a statement in a namespace the asker
    may not write, on a source that is gone or not ClickHouse, that is not a query or
    names none of the source's tables, whose write's label names anything (`_stored`),
    or whose record cannot be stored. A key already
    kept (a retry of the task) counts as kept. Nothing is kept until every live replica
    runs `PROVEN_QUERY_MIGRATION`, whose erasure step removes the records. Runs in the
    request's context, as its asker, after the answer: it never raises."""
    set_query_tag("live.proven.keep")
    try:
        if not await instances.fleet_at_cached(PROVEN_QUERY_MIGRATION):
            log.info(
                "proven queries not kept: not every server runs migration %d (%d statements)",
                PROVEN_QUERY_MIGRATION,
                len(statements),
            )
            return
        if not await _namespace_wide(org, reads):
            metrics.record_live_proven(result="skipped", n=len(statements))
            log.info(
                "proven queries not kept: the answer read a live result not every reader of"
                " its namespace reads (%d statements)",
                len(statements),
            )
            return
        seen: set[str] = set()
        for s in statements:
            write = await _record(org, run_id, s)
            if write is None:
                metrics.record_live_proven(result="skipped")
                continue
            if write.memory_key in seen:
                continue
            seen.add(write.memory_key)
            if await _stored(write):
                metrics.record_live_proven(result="kept")
                log.info(
                    "proven query kept: registration=%s/%s shape=%s",
                    s.namespace,
                    s.source_name,
                    write.memory_key.split(":")[2],
                )
            else:
                metrics.record_live_proven(result="skipped")
    except Exception as e:  # noqa: BLE001 — a proven-query record never fails an answer
        log.warning("proven queries not kept: %s", type(e).__name__)


async def _namespace_wide(org: str, reads: Iterable[str]) -> bool:
    """Whether every reader of its namespace reads what each live call under the addresses
    `reads` read (`read_addresses`): it ran as its registration, never as one person
    (`PERSON_MODES`), and an operation for every reader of the namespace, with no audience
    of its own. The values its rows held could be a statement's literals. An address that
    names no registration or approved operation now, a composite route's among them, is
    not: what it read cannot be told."""
    for address in reads:
        namespace, _, rest = address.partition("/")
        name, _, op_id = rest.partition("/")
        reg = await registrations.head(org, namespace, name) if namespace and name else None
        if reg is None:
            return False
        op = None
        if op_id:
            spec = await registrations.active_spec(reg)
            op = spec.operations.get(op_id) if spec is not None else None
            if op is None or op.audience:
                return False
        if op_mode(op, reg) in PERSON_MODES:
            return False
    return True


async def _record(org: str, run_id: str, s: CitedStatement) -> MemorySetInput | None:
    """The write of `s`'s record, or None when it is skipped (`keep`)."""
    # Every reader of the namespace recalls the record: an asker who may only read it (a
    # viewer, a read-only token) keeps none, as its own `memory.set` there is refused. A
    # check that cannot be read keeps none either and marks no request: the answer was
    # served whole before this runs.
    if await authz.row_reach(org, s.namespace, Role.WRITER) is not True:
        return None
    row = await registrations.row(org, s.namespace, s.source_name)
    if row is None or row.deleted or row.engine != "clickhouse":
        return None
    # Off the event loop: a statement near its bound takes tens of milliseconds to read.
    parsed, tables = await asyncio.to_thread(_read, s.sql, row)
    if parsed is None or not tables:
        return None
    try:
        value = ProvenValue(
            statement=parsed.statement,
            params=[ProvenParam.model_validate({"name": n, "type": t}) for n, t in parsed.params],
            example=dict(parsed.example),
            statement_digest=s.statement_digest,
            shape=parsed.shape,
            tables=tables,
            registration=f"{s.namespace}/{row.source_name}",
            source_id=row.source_id,
            columns=list(s.columns),
            as_of=s.as_of,
            run=run_tag(run_id),
        )
    except PydanticValidationError:
        return None
    write = MemorySetInput(
        org=org,
        namespace=s.namespace,
        agent="-",
        user_id="-",
        session_id="-",
        memory_key=record_key(row.source_name, parsed.shape, run_id),
        memory_type=PROVEN_QUERY,
        value=value.model_dump(mode="json"),
        tags=record_tags(row.source_name, tables),
        source_class="derived",
        # One record per key: a retry finds it kept.
        if_match_sha256="absent",
    )
    # The reserved trace, which no caller's write may carry and the refusal's read
    # requires.
    write._trace = proven_trace(run_tag(run_id))
    return write


def _read(sql: str, row: SourceRow) -> tuple[sqltext.Parameterized | None, list[str]]:
    """`sql` parameterized, and the source's tables it reads."""
    named = sqltext.tables_named(sqltext.lex_or_empty(sql), row.database)
    return sqltext.parameterize(sql), proven_tables(named, row.objects)


async def _stored(write: MemorySetInput) -> bool:
    """Whether the record is stored: written now, or already at its key. It takes the label
    `memory.set` computes for the asker's write in the request (`labels.label_for_write`):
    from what the asker's runs and token read, and for whom. A label that names anything
    writes nothing: `memory.set` stores such a row in the namespace's derived shadow, under
    the person's handle for a person's entry (`labels.file_under_person`), and the
    candidates read takes the namespace's own rows of no user (`store.example_keys`), so
    no refusal would offer it. A refusal of the label or of the write (its value too
    large, a blocked pattern, a derivation the asker must declare) is logged and skips
    it; a failure of a store raises."""
    try:
        ctx = labels.WriteContext.current(write.org, write.namespace, MEMORY_SET)
        label = await labels.label_for_write(ctx, labels.Declared.of(write, ()))
        if label.entries:
            log.info("proven query not kept: its label names %d entries", len(label.entries))
            return False
        # Computed once: the write stores the label as `memory.set` stores its own.
        write._label = label
        await handle_memory_set(write)
    except (HTTPException, LoomServerError) as e:
        code = wire_code(e, "")
        if code == "PRECONDITION_FAILED":
            return True
        if e.status_code >= 500:
            raise
        log.warning("proven query not kept: the write was refused (%s)", code)
        return False
    return True


async def examples(row: SourceRow, tables: Sequence[str]) -> list[Offer]:
    """Up to `EXAMPLES_MAX` proven queries of the live source `row` over `tables` (lower-case
    `db.table`) that the request may read (`label_scope`), one per shape, the most tables in
    common first, then the newest, each with the record the request is served it from: a
    record whose value is not a proven query's, that a registration of the same name
    removed since wrote, or whose head the row read finds in the namespace's shadow, is left
    out, of the `EXAMPLE_KEYS_READ` the store reads. Only those a refusal lists are served
    (`note_served`). Best effort: a store that fails answers none. Its statements carry the
    request's tag and this step's."""
    tags = table_tags(tables)
    if not tags:
        return []
    try:
        with query_step_tag("live.proven.examples"):
            keys = await store.example_keys(
                row.org, row.namespace, row.source_name, row.source_id, tags
            )
            found = {r.memory_key: r for r in await shared_rows(row.org, row.namespace, keys)}
        offered: list[tuple[MemoryRow, ProvenValue]] = []
        for key in keys:
            # A head the row read finds in the namespace's shadow is left out, as the
            # candidate read leaves the shadow out: an offer's receipt names the namespace.
            if (record := found.get(key)) is None or record.namespace != row.namespace:
                continue
            try:
                value = ProvenValue.model_validate(record.value)
            except PydanticValidationError:
                continue
            if value.source_id == row.source_id:
                offered.append((record, value))
                if len(offered) == EXAMPLES_MAX:
                    break
    except Exception as e:  # noqa: BLE001 — a refusal's proven queries never fail the refusal
        log.warning("proven queries not read: %s", type(e).__name__)
        return []
    return [
        (
            record,
            ProvenQueryOut(
                statement=value.statement,
                params=value.params,
                example=value.example,
                tables=value.tables,
                as_of=value.as_of,
                memory_key=record.memory_key,
            ),
        )
        for record, value in offered
    ]


def note_served(row: SourceRow, offered: Sequence[Offer], rewrite: Mapping[str, Any]) -> None:
    """Note the records of `offered` whose proven queries the bounded `rewrite` of a
    refusal lists (`proven_queries`, by key) as served: the request's read receipts and
    exposure ledger name them (`note_shared_served`), and they count as returned. One the
    bound left out was never served."""
    listed = {q.get("memory_key") for q in rewrite.get("proven_queries") or ()}
    records = [record for record, _ in offered if record.memory_key in listed]
    if records:
        note_shared_served("live.query", row.org, row.namespace, records)
        metrics.record_live_proven(result="returned", n=len(records))
