"""Proven queries (`server.live.domain.proven`): the record of each ad hoc ClickHouse
statement an answer cited (`keep`), written through the memory write path as a shared row
of its live source's namespace, those a refusal offers over the tables a refused
statement names (`examples`), noted as served once the refusal lists them
(`note_served`), and the named operation a statement shape is proposed as (`draft_value`)
and approved into its live source's spec (`approve_draft`).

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
import json
import logging
import time
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any, Final

from fastapi import HTTPException
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from server.auth import authz
from server.auth.single_user import acting_subject
from server.core import instances, leases
from server.core.background import bounded_gather
from server.core.ch import query_step_tag, set_query_tag
from server.core.datetimes import naive_utc_now_ms, utc_now
from server.core.errors import (
    ErasureRunningError,
    LoomServerError,
    NotFoundError,
    PreconditionFailedError,
    ValidationError,
    wire_code,
)
from server.core.hashing import served_content_sha256
from server.identity.domain.read_scope import ReadFilters
from server.live.api.models import ProvenQueryOut
from server.live.api.models_sources import LiveSourceApproveInput, LiveSourceSetSpecInput
from server.live.api.ops_sources import live_source_approve, live_source_set_spec
from server.live.app import engines, registrations
from server.live.app.sources import APPROVE_CHECK_S, handle_approve, handle_set_spec
from server.live.domain import spec, sqltext
from server.live.domain.leg_identity import PERSON_MODES
from server.live.domain.model import SourceRow, Spec, op_mode
from server.live.domain.proven import (
    EXAMPLES_MAX,
    PROVEN_QUERY_MIGRATION,
    CitedStatement,
    ProvenParam,
    ProvenValue,
    key_shape,
    operation_shape,
    proposed_operation,
    proven_tables,
    record_key,
    record_tags,
    run_tag,
    table_tags,
)
from server.live.store import proven as store
from server.live.store import specs
from server.live.store.proven import ShapeCount
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import labels
from server.memory.app.provenance import writer_actor
from server.memory.app.query import MemoryRow, note_shared_served, shared_rows
from server.memory.app.write import MEMORY_SET, handle_memory_set
from server.memory.domain.definitions import LIVE_OPERATION_DRAFT_KIND
from server.memory.domain.delete_marks import proven_trace
from server.memory.domain.memory_types import PROVEN_QUERY
from server.memory.domain.trust import actor_subject
from server.observability import audit, metrics
from server.observability.budget_shape import note_budget_shape
from server.operations.base import Operation, Role

log = logging.getLogger(__name__)

# A proven query a refusal may list, and the record the request is served it from.
type Offer = tuple[MemoryRow, ProvenQueryOut]

# A record of a statement shape, and its value.
type Example = tuple[MemoryRow, ProvenValue]

# not a setting: the newest records of a shape read, so one whose value is not a proven
# query's or whose head moved to the namespace's shadow leaves room for another
NEWEST_READ: Final = 8
# not a setting: the reads and the two fenced writes around an approval's golden check
APPROVE_DRAFT_SLACK_S: Final = 20.0
# not a setting: the live sources whose drafts `learnings.list` reads the newest records
# of at once
SERVED_SOURCES_AT_ONCE: Final = 4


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
                    key_shape(write.memory_key),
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


# ---- a statement shape proposed as a named operation, and its approval


def draft_value(
    row: SourceRow, shape: ShapeCount, example: ProvenValue, *, window_days: int
) -> dict[str, Any]:
    """The value of the draft that proposes `shape` of the live source `row` as a named
    operation, from its record `example`: the live source, the operation and the counts,
    none of the record's literals. Raises pydantic's ValidationError when no spec takes
    the operation."""
    return {
        "registration": f"{row.namespace}/{row.source_name}",
        "source_id": row.source_id,
        "operation": proposed_operation(
            example, shape.shape12, runs=shape.runs, principals=shape.principals
        ),
        "runs": shape.runs,
        "principals": shape.principals,
        "window_days": window_days,
    }


async def newest_examples(
    row: SourceRow, shapes: Collection[str], *, scope: ReadFilters | None = None
) -> dict[str, Example]:
    """The newest record of each statement shape `shapes` names by its 12 hex that the
    live source `row` ran, by shape, with its value, read as `scope` reads them (the
    request's when None): a shape is left out when no record of it can be copied
    (`store.shape_keys`), or none of its newest `NEWEST_READ` is served whole in the
    namespace as a proven query of this registration."""
    if not shapes:
        return {}
    keys = await store.shape_keys(
        row.org,
        row.namespace,
        row.source_name,
        row.source_id,
        sorted(shapes),
        per_shape=NEWEST_READ,
    )
    found = {r.memory_key: r for r in await shared_rows(row.org, row.namespace, keys, scope=scope)}
    out: dict[str, Example] = {}
    for key in keys:
        if (shape12 := key_shape(key)) in out or (record := found.get(key)) is None:
            continue
        # A head the row read finds in the namespace's shadow is left out, as the key read
        # leaves the shadow out.
        if record.namespace != row.namespace:
            continue
        try:
            value = ProvenValue.model_validate(record.value)
        except PydanticValidationError:
            continue
        if value.source_id == row.source_id:
            out[shape12] = (record, value)
    return out


def _served(value: Mapping[str, Any], example: ProvenValue) -> dict[str, Any]:
    """A draft's value as `learnings.list` serves it: with the golden parameters its
    approval adds, the newest record's literals."""
    return {**value, "golden_params": dict(example.example)}


def draft_claim_ttl_s() -> float:
    """The TTL of the claim an approval holds (`live.draft/<org>/<ns>/<candidate>`), read
    when it is taken: its block holds the golden check's bound and `APPROVE_DRAFT_SLACK_S`."""
    return leases.claim_ttl_s(APPROVE_CHECK_S + APPROVE_DRAFT_SLACK_S)


def _proposed(row: Mapping[str, Any]) -> tuple[Mapping[str, Any], str, str]:
    """A draft's value, the name of its live source and its operation's id. A namespace's
    name may hold `/`, a live source's never does."""
    value = json.loads(row["proposed_value"])
    return value, str(value["registration"]).rpartition("/")[2], str(value["operation"]["id"])


async def served_drafts(
    org: str, namespace: str, rows: Sequence[Mapping[str, Any]]
) -> dict[str, tuple[dict[str, Any], str]]:
    """What `learnings.list` serves for each pending proposed-operation draft of `rows`, by
    candidate id: its value with the golden parameters an approval would add, from the
    shape's newest record the request reads, and the hash `approve_draft` takes it by; the
    request's read receipts and exposure ledger name those records (`note_shared_served`).
    A draft whose live source is gone, or with no such record, is served as stored, with no
    hash. One read of the newest records per live source, `SERVED_SOURCES_AT_ONCE` live
    sources at a time, which hold the request to the list's `live_operation` budget."""
    by_name: dict[str, list[tuple[str, Mapping[str, Any], str]]] = {}
    for r in rows:
        if r.get("source_kind") != LIVE_OPERATION_DRAFT_KIND or r.get("status") != "pending":
            continue
        try:
            value, name, op_id = _proposed(r)
        except (ValueError, TypeError, KeyError):  # blanked by an erasure, or not a draft's
            continue
        by_name.setdefault(name, []).append((str(r["candidate_id"]), value, op_id))
    if not by_name:
        return {}
    # In the request's own context, which the gathered tasks only copy.
    note_budget_shape("live_operation")

    async def served(
        name: str, drafts: list[tuple[str, Mapping[str, Any], str]]
    ) -> tuple[dict[str, tuple[dict[str, Any], str]], list[MemoryRow]]:
        reg = await registrations.row(org, namespace, name)
        if reg is None or reg.deleted:
            return {}, []
        mine = [d for d in drafts if d[1].get("source_id") == reg.source_id]
        found = await newest_examples(reg, {operation_shape(op_id) for _, _, op_id in mine})
        out: dict[str, tuple[dict[str, Any], str]] = {}
        records: dict[str, MemoryRow] = {}
        for cid, value, op_id in mine:
            if (example := found.get(operation_shape(op_id))) is not None:
                record, proven_value = example
                listed = _served(value, proven_value)
                out[cid] = (listed, served_content_sha256(listed))
                records[record.memory_key] = record
        return out, list(records.values())

    each = await bounded_gather(
        SERVED_SOURCES_AT_ONCE, (served(name, drafts) for name, drafts in by_name.items())
    )
    # The records whose literals the drafts serve as golden parameters, noted in the
    # request's own context, which the gathered tasks only copy.
    note_shared_served(
        "learnings.list", org, namespace, [r for _, records in each for r in records]
    )
    return {cid: listed for one, _ in each for cid, listed in one.items()}


async def approve_draft(
    org: str, namespace: str, row: Mapping[str, Any], *, approved_sha256: str
) -> str:
    """Add the pending draft `row`'s operation to its live source's approved spec, with the
    golden parameters of the shape's newest record the request reads, and approve the new
    spec: the digest approved. `approved_sha256` is the hash `served_drafts` gave the draft
    with those golden parameters, so the values approved are the values the admin read.
    Refused while an erasure of that record's writer is unfinished or has finished since
    the read, asked before the spec is set and again once it is: the draft's own pending
    spec, one set while such an erasure began included, is then withdrawn, never
    approved (`_refuse_erased`). The caller holds the draft's claim and read `row` under
    it.

    Repeatable: an operation already in the approved spec answers that spec's digest, and
    a spec an earlier attempt left pending is approved without being set again. When a
    newer record changed its golden parameters, or no record remains to take them from,
    that spec is withdrawn (`_withdraw`) before the spec is set again or the approval is
    refused, so no older record's literals stay in it. A refusal leaves the draft pending.
    The handlers run as on the Live tab, with the caller's authority, and each writes the
    audit row its op writes: a caller who is not a namespace admin is answered as for a
    missing draft."""
    if await authz.row_reach(org, namespace, Role.ADMIN) is not True:
        raise NotFoundError(f"candidate not found: {row['candidate_id']}")
    value, name, op_id = _proposed(row)
    reg = await registrations.row(org, namespace, name, fresh=True)
    if reg is None or reg.deleted or reg.source_id != value["source_id"]:
        raise ValidationError("the live source this operation was proposed for is gone")
    active = await specs.read(org, namespace, name, reg.active_spec)
    if active is None:
        raise ValidationError("the live source has no approved spec to add this operation to")
    if op_id in active.operations:
        return reg.active_spec
    shape12 = operation_shape(op_id)
    read_s = int(time.time())
    example = (await newest_examples(reg, {shape12})).get(shape12)
    if example is None:
        await _withdraw_own(reg, active, value, op_id, reason="NO_RECORD")
        raise ValidationError(
            "no proven query of this shape that you can read remains on the live source to "
            "take golden parameters from"
        )
    record, proven_value = example
    served = _served(value, proven_value)
    if not approved_sha256 or approved_sha256 != served_content_sha256(served):
        # The admin approves the golden parameters they read, never ones a newer record
        # brought since.
        raise PreconditionFailedError(
            "`approved_sha256` is not the hash of this draft with the golden parameters it "
            "would be approved with; list it again and approve what it holds"
        )
    raw = spec.canonical(active)
    raw["operations"].append({**value["operation"], "golden_params": served["golden_params"]})
    new = _parsed(reg, raw)
    digest = new.digest if new is not None else ""
    # The pending spec is the draft's own: this one, or one an earlier attempt set from an
    # older record.
    own = bool(reg.pending_spec) and (
        digest == reg.pending_spec or await _own_pending(reg, active, value, op_id)
    )
    writer = {actor_subject(record.actor)}
    await _refuse_erased(reg, reg.pending_spec if own else "", op_id, read_s, writer)
    if not digest or digest != reg.pending_spec:
        if reg.pending_spec and not own:
            raise ValidationError(
                f"the live source's spec {reg.pending_spec[:12]} is pending on the Live tab: "
                "approve or replace it there, then approve this draft again"
            )
        if own:
            # Withdrawn, not replaced by the set below, which also refuses a spec whose new
            # golden parameters do not bind: a replaced spec is retired with the older
            # record's literals as its golden parameters.
            await _withdraw(reg, reg.pending_spec, op_id, reason="REPLACED")
        set_spec = LiveSourceSetSpecInput(org=org, namespace=namespace, name=name, spec=raw)
        stored = await handle_set_spec(set_spec)
        await _audited(live_source_set_spec, set_spec, stored)
        digest = stored.digest
        # Asked again once the spec is stored: an erasure of the writer that began while it
        # was being set had no ledger entry for the first check to find.
        await _refuse_erased(reg, digest, op_id, read_s, writer)
    approve = LiveSourceApproveInput(org=org, namespace=namespace, name=name, digest=digest)
    approved = await handle_approve(approve)
    await _audited(live_source_approve, approve, approved)
    return approved.active_spec


async def withdraw_draft(org: str, namespace: str, row: Mapping[str, Any]) -> None:
    """Withdraw the spec an approval of the draft `row`, which the admin is rejecting, left
    pending (`_withdraw`), so the Live tab never approves the rejected operation from it
    and it keeps no record's literals; any other pending spec is left as it is. The caller
    holds the draft's claim and read `row` under it."""
    value, name, op_id = _proposed(row)
    reg = await registrations.row(org, namespace, name, fresh=True)
    if reg is None or reg.deleted or reg.source_id != value["source_id"] or not reg.pending_spec:
        return
    active = await specs.read(org, namespace, name, reg.active_spec)
    if active is not None:
        await _withdraw_own(reg, active, value, op_id, reason="REJECTED")


async def _refuse_erased(
    reg: SourceRow, own_spec: str, op_id: str, read_s: int, writer: set[str]
) -> None:
    """Refuse while an erasure of the golden record's `writer` is unfinished or has
    finished since `read_s`: the golden parameters are the writer's literals, and no user
    erasure reaches a spec. The draft's own spec `own_spec` pending on `reg`'s live source
    ("": none) is withdrawn first, so a spec an earlier attempt could not withdraw is
    withdrawn by the next refused one."""
    # Imported here: the live plane loads no knowledge module at import time.
    from server.knowledge.app.record_writes import refuse_erased

    try:
        await refuse_erased(reg.org, reg.namespace, read_s, writer)
    except ErasureRunningError:
        if own_spec:
            await _withdraw(reg, own_spec, op_id, reason=ErasureRunningError.code)
        raise


async def _withdraw(reg: SourceRow, digest: str, op_id: str, *, reason: str) -> None:
    """Retire the spec `digest` an approval set pending on `reg`'s live source, with the
    golden parameters of its operation `op_id` emptied, so it is never approved and keeps
    no record's literals; a spec another write set pending since is left as it is. The
    withdrawal writes an audit row of its own naming `reason`, with the caller as the
    actor `_audited` names."""
    started = int(time.time())
    org, ns, name = reg.org, reg.namespace, reg.source_name
    async with registrations.writing(org, ns, wait_s=registrations.WRITE_WAIT_S):
        cur = await registrations.row(org, ns, name, fresh=True)
        if cur is None or cur.deleted or cur.pending_spec != digest:
            return
        stored = await specs.rows(org, ns, name, digest)
        withdrawn = specs.withdrawn_rows(
            stored, op_id, actor=writer_actor("explicit"), now=naive_utc_now_ms()
        )
        await registrations.write_next(cur, started, specs=withdrawn, pending_spec="")
    await audit.emit(
        "live.source.spec_withdrawn",
        org=org,
        namespace=ns,
        actor=acting_subject() or "anonymous",
        subject={
            "org": org,
            "namespace": ns,
            "name": name,
            "digest": digest,
            "state": "retired",
            "reason": reason,
        },
    )


async def _withdraw_own(
    reg: SourceRow, active: Spec, value: Mapping[str, Any], op_id: str, *, reason: str
) -> None:
    """Withdraw `reg`'s pending spec when it is the draft's own (`_own_pending`)."""
    if reg.pending_spec and await _own_pending(reg, active, value, op_id):
        await _withdraw(reg, reg.pending_spec, op_id, reason=reason)


async def _audited(op: Operation, input: Any, answer: BaseModel) -> None:
    """The audit row the transport writes once `op` answers, which its handler called here
    does not write: the op's subject as the transport builds it (`audit.op_subject`), and
    the caller as the actor (`anonymous` with no token, as the transport names one)."""
    await audit.emit(
        op.name,
        org=input.org,
        namespace=input.namespace,
        actor=acting_subject() or "anonymous",
        subject=audit.op_subject(op, input, answer.model_dump(mode="json")),
    )


def _parsed(reg: SourceRow, raw: Mapping[str, Any]) -> Spec | None:
    """The spec `handle_set_spec` stores for `raw` on `reg`, with nothing written; None
    when the spec is refused, which a set then answers."""
    a = engines.adapter(reg.engine)
    if a is None or a.parse_spec is None:
        return None
    parsed = spec.with_catalogues(a.parse_spec)(
        raw,
        namespace=reg.namespace,
        source_name=reg.source_name,
        limits=reg.limits,
        now=utc_now(),
        cluster_reads=reg.cluster_reads,
    )
    return None if isinstance(parsed, list) else parsed


async def _own_pending(reg: SourceRow, active: Spec, value: Mapping[str, Any], op_id: str) -> bool:
    """Whether `reg`'s pending spec is the one an approval of the draft of `value` set,
    from any record: the approved spec `active` with the draft's operation `op_id` added
    under the golden parameters the pending spec gives it."""
    pending = await specs.read(reg.org, reg.namespace, reg.source_name, reg.pending_spec)
    if pending is None or op_id not in pending.operations or op_id in active.operations:
        return False
    raw = spec.canonical(active)
    golden = dict(pending.operations[op_id].golden_params)
    raw["operations"].append({**value["operation"], "golden_params": golden})
    parsed = _parsed(reg, raw)
    return parsed is not None and parsed.digest == reg.pending_spec


async def require_promoted(org: str, namespace: str, row: Mapping[str, Any]) -> None:
    """Refuse, leaving the draft pending, unless its operation is in its live source's
    approved spec: a spec approved on the Live tab since `approve_draft` ran may have left
    it out."""
    value, name, op_id = _proposed(row)
    reg = await registrations.row(org, namespace, name, fresh=True)
    active = (
        await specs.read(org, namespace, name, reg.active_spec)
        if reg is not None and not reg.deleted and reg.source_id == value["source_id"]
        else None
    )
    if active is None or op_id not in active.operations:
        raise ValidationError(
            "the operation is not in the live source's approved spec: approve the draft again"
        )
