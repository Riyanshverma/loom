"""Read-side memory query handlers — list / aggregate / bulk_get."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import uuid
from collections.abc import Sequence
from datetime import datetime
from functools import partial
from typing import Any, Literal, TypedDict

from fastapi import HTTPException

from server.auth.context import current_auth
from server.core import audit_label, label_scope, pg, usage_counters
from server.core.ch import caller_shaped, get_client
from server.core.datetimes import naive_utc_now
from server.core.past_time import Instants
from server.core.read_envelope import Coverage, continues
from server.core.tag_sql import TagFilter, list_tag_filter, tag_where
from server.core.ttl_cache import TtlCache
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import ReadFilters, scope_where, session_where, user_where
from server.memory.api.models_bulk import MemoryBulkGetInput, MemoryBulkGetOutput
from server.memory.api.models_crud import (
    MemoryGetOutput,
    MemoryKeyRef,
    MemoryKeysInput,
    MemoryKeysOutput,
    MemoryListInput,
    MemoryListOutput,
    MemoryStatus,
    MemoryStatusesInput,
    MemoryStatusesOutput,
    _MemoryListEntry,
)
from server.memory.api.models_instructions import InstructionRef
from server.memory.api.models_kinds import kind_state
from server.memory.api.models_search import (
    MemoryAggregateInput,
    MemoryAggregateOutput,
    _AggregateRow,
)
from server.memory.app import labels, private_notes, scope_ended, serve_line
from server.memory.app.code_state import read_states, set_states, wants_states
from server.memory.app.decision_trust import PEOPLE_WIRE, apply_page_trust, wanted_trust_fields
from server.memory.app.expiry import awaits_delete
from server.memory.app.get_output import duplicate_of_shown, reads_usage_totals, row_output
from server.memory.app.protected_marks import mark_protected
from server.memory.app.provenance import writer_actor
from server.memory.app.read_coverage import present_read_coverage
from server.memory.app.restore_marks import mark_restore_refused
from server.memory.app.serve_line import person_label
from server.memory.app.served_superseded import ServedFlags, shown_successors
from server.memory.domain import memory_stage, provenance, usage_score
from server.memory.domain import trust as _trust
from server.memory.domain.delete_marks import trace_body
from server.memory.domain.entity_sentinels import public_entities
from server.memory.domain.identity_columns import IdentityColumn
from server.memory.domain.instruction_lines import parse_marker, uuid_prefix
from server.memory.domain.provenance import fenced_class
from server.memory.store.rows import MemoryRow as MemoryRow
from server.observability import audit as _audit
from server.observability import degradations
from server.observability.budget_shape import note_budget_shape, note_costlier_budget_shape

log = logging.getLogger(__name__)


def _wants_usage(keep: frozenset[str] | None) -> bool:
    """Whether a projection serves a usage counter, which costs one more statement."""
    return keep is None or bool(keep & {"evidence_count", "recall_count", "last_recalled_at"})


# The length of the preview the store keeps of a value.
VALUE_PREVIEW_BYTES = 2048


def _preview_chars(input: MemoryListInput) -> int:
    """The caller's preview length, at most the stored one."""
    return min(VALUE_PREVIEW_BYTES, int(input.preview_chars or VALUE_PREVIEW_BYTES))


def _preview_for_list(row: MemoryRow, max_chars: int) -> tuple[Any, bool]:
    """`(value, value_truncated)` for one list row —
    the value cut to `max_chars`, and whether the row holds more than was
    sent (the stored preview was already cut at 2,048, or this cut did it). A 'high'
    row's value is readable by key only, through an audited read: none is sent."""
    if row.sensitivity == "high":
        return None, True
    raw = row.value
    value = _truncate_value_for_list(raw, max_chars)
    stored_cut = row.value_truncated
    decoded = _decode_value(raw)
    if isinstance(decoded, str):
        text = decoded
    else:
        text = raw if isinstance(raw, str) else json.dumps(decoded, default=str)
    return value, stored_cut or len(text) > max_chars


def _truncate_value_for_list(raw: Any, max_bytes: int) -> Any:
    """JSON-decoded `value` capped at `max_bytes` to bound memory.list payloads.

    The cap applies to every shape: an object or list whose JSON text exceeds it comes back as
    that text cut to `max_bytes` — the list shows a preview and the card round-trips
    `memory.get` for the whole value. Capping only string values would let a namespace of
    JSON-object memories (alerts, reports) ship every value whole (100 such rows can be several
    MB per page, refetched by a polling view)."""
    decoded = _decode_value(raw)
    if isinstance(decoded, str):
        return decoded[:max_bytes] + "…" if len(decoded) > max_bytes else decoded
    if isinstance(decoded, (dict, list)):
        text = raw if isinstance(raw, str) else json.dumps(decoded, default=str)
        if len(text) > max_bytes:
            return text[:max_bytes] + "…"
    return decoded


def _decode_value(raw: Any) -> Any:
    """Best-effort JSON decode of the stored `value`; accepts already-parsed
    objects and falls back to the raw scalar on parse failure."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        return raw
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw


async def handle_memory_list(
    input: MemoryListInput, *, code_states: bool = False
) -> MemoryListOutput:
    """memory.list, then one exposure-ledger row for the keys it returned: the list op is the
    widest read a token can make. With `code_states` each entry of today's list carries the
    state of the code it is linked to. Under Postgres it reads once ClickHouse holds every memory
    row the namespace committed (503 PROJECTION_BEHIND past the wait): a write answers at
    its commit, and the caller's own write is listed. With a time field the list is read
    from the version history (`past_time_list`), which waits there as every read of
    another time does (`past_time.read_scope`)."""
    from server.core.ch import own_write_reads
    from server.memory.app import past_time_list
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_memory

    input = _cap_viewer_list_limit(input)
    at = past_time_list.asked(input)
    if at is not None:
        out = await past_time_list.list_at(input, *at)
    else:
        await pg_validation.admit(input.org, [input.namespace], owed=pg_memory.MEMORY_ROW)
        with own_write_reads():
            out = await _handle_memory_list(input, code_states=code_states)
    _record_read_exposure("memory.list", input, [e.memory_key for e in out.entries])
    return out


def _caller_is_below_writer(org: str, namespace: str) -> bool:
    """True when the verified token's role on (org, namespace) is below
    writer. Scoped tokens answer from ns_roles; unscoped tokens from their flat
    roles (a grant that elevates a viewer is not consulted here — the cap is
    a page size, not an authorization decision, and a page is still
    readable)."""
    from server.operations.base import Role

    auth = current_auth()
    if auth is None:
        return False
    if auth.has_ns_roles():
        eff = auth.effective_role(org, namespace)
        return eff is None or eff.value < Role.WRITER.value
    return not auth.has_role(Role.WRITER)


def _cap_viewer_list_limit(input: Any) -> Any:
    """memory.list is the widest read a token can make; for a below-writer token one call
    returns at most LOOM_MEMORY_LIST_VIEWER_LIMIT rows. The caller pages with `offset`."""
    from server.settings import settings

    cap = int(settings.memory_list_viewer_limit)
    if cap <= 0 or int(getattr(input, "limit", 0) or 0) <= cap:
        return input
    if not _caller_is_below_writer(input.org, input.namespace):
        return input
    return input.model_copy(update={"limit": cap})


def _record_read_exposure(operation: str, input: Any, keys: list[str]) -> None:
    try:
        from server.memory.app.exposure_ledger import record_exposure

        record_exposure(
            operation=operation,
            org=input.org,
            namespace=input.namespace,
            agent=getattr(input, "agent", "") or "",
            user_id=getattr(input, "user_id", None),
            session_id=getattr(input, "session_id", None),
            run_id=getattr(input, "run_id", None),
            top_k=int(getattr(input, "limit", 0) or 0),
            keys=keys,
        )
    except Exception as e:  # noqa: BLE001 — telemetry never fails a read
        log.warning("exposure-ledger schedule failed (non-fatal): %s", e)


# A listing's (total, today) counts, keyed by its read scope, its label scope, its filters
# and the namespace version they were read at: a write moves the version and a grant change
# the label scope, so an entry is never stale and only the bound drops it. The scopes and
# the filters are one digest in the key, so a key does not follow the filters and arguments
# a request sent; the org and the namespace stay as text.
_list_counts_cache: TtlCache[tuple[Any, ...], tuple[int, int]] = TtlCache(
    math.inf, name="memory.list_counts", maxsize=2048
)


def reset_list_counts_cache() -> None:
    """Tests."""
    _list_counts_cache.clear()


# Each status a listing hides unless the request asks for it, and the flag that asks.
_STATUS_FLAGS: tuple[
    tuple[str, Literal["include_duplicates", "include_superseded", "include_proposed"]], ...
] = (
    ("duplicate", "include_duplicates"),
    ("superseded", "include_superseded"),
    ("proposed", "include_proposed"),
)


class MemoryIdFilter(TypedDict):
    """The id filters of a list, as the store's list and count reads take them: the ref
    states an `instruction_state` matches (None = no such filter), the id prefix a
    `marker` names ('' = none), the scope `applies` asks for ('' = any) and, for
    `applies="ended"`, the session lineages that ended and the merged branches as (repo
    tag, branch tag, merged at); and the tag of the private notes listed (None = every
    row)."""

    ref_states: list[str] | None
    id_prefix: str
    applies: str
    ended_lineages: list[str]
    merged: list[tuple[str, str, datetime]]
    private_tag: str | None


# The ref states each `instruction_state` lists: a line a reviewer kept is still in the file.
_INSTRUCTION_STATES: dict[str, tuple[str, ...]] = {
    "present": ("present", "kept"),
    "declined": ("declined",),
}


async def _memory_id_filter(input: MemoryListInput) -> MemoryIdFilter | None:
    """The id filters `instruction_state`, `marker` and `applies` ask for, or None when no
    memory is in the asked state, so the list reads nothing in loom.memory. The state is
    gated by the per-replica cache the entries' refs read behind, so the two agree, and an
    org that never synced pays no refs read. The marker and a scope need no read: a marker
    in an open rules PR has no ref yet, so the list matches it against loom.memory itself.
    `applies="ended"` reads which sessions and branches of the namespace ended first."""
    from server.memory.app import instruction_hide
    from server.memory.store import instructions as refs_store

    ref_states = None
    if input.instruction_state:
        ref_states = list(_INSTRUCTION_STATES[input.instruction_state])
        if not (
            await instruction_hide.org_has_refs_cached(input.org)
            and await refs_store.any_memory_in_state(input.org, input.namespace, ref_states)
        ):
            return None
    id_prefix = uuid_prefix(parse_marker(input.marker)[0]) if input.marker else ""
    ended_lineages: list[str] = []
    merged: list[tuple[str, str, datetime]] = []
    if input.applies == "ended":
        ended_lineages, merged = await scope_ended.ended_filter(input.org, input.namespace)
        if not (ended_lineages or merged):
            return None
    return {
        "ref_states": ref_states,
        "id_prefix": id_prefix,
        "applies": input.applies,
        "ended_lineages": ended_lineages,
        "merged": merged,
        "private_tag": private_notes.tag(input.private_to) if input.private_to else None,
    }


async def _instruction_refs(
    input: MemoryListInput, sha256_by_id: dict[str, str]
) -> dict[str, list[InstructionRef]]:
    """The listed memories' instruction-file refs, keyed by memory id: one read per page,
    and none in an org that never synced an instruction file."""
    from server.memory.app.instructions import instruction_refs_by_id

    return await instruction_refs_by_id(input.org, input.namespace, sha256_by_id, op="memory.list")


async def _hidden_under_prefix(
    input: MemoryListInput,
    identity: Any,
    tag_filter: TagFilter | None,
    served: ServedFlags,
    total: int,
    ids: MemoryIdFilter,
) -> dict[str, Any]:
    """How many rows under the asked prefix the status filter hid, when the answer is otherwise
    empty — a prefix listing is a lookup by name, and "0 keys" while the keys exist misleads a
    caller (a cleanup would conclude there is nothing to delete). A listing that shows keys
    pays no extra count."""
    import server.memory.store as memory_repo

    hides = [(s, f) for s, f in _STATUS_FLAGS if not served[f]]
    if total or not input.prefix or not hides or input.count_only:
        return {}
    every = await memory_repo.count_by_namespace(
        identity,
        memory_type=input.memory_type or None,
        key_prefix=input.prefix,
        source_trace=input.source_trace or None,
        # The same tag match as `total`, so only the status filter makes the difference.
        tag_filter=tag_filter,
        contains=input.contains or None,
        pinned_only=input.pinned_only,
        conflicted_only=input.conflicted_only,
        undecided_only=input.undecided_only,
        deleted_only=input.deleted_only,
        include_tombstoned=input.include_tombstoned,
        include_duplicates=True,
        include_superseded=True,
        include_proposed=True,
        scope=request_scope(),
        **ids,
    )
    if every <= total:
        return {}
    flags = " / ".join(f"{f}=true" for _, f in hides)
    return {
        "hidden": every - total,
        "hidden_hint": (
            f"{every - total} more key(s) under this prefix are {' or '.join(s for s, _ in hides)}"
            f" (merged into or replaced by another row); {flags} lists them."
        ),
    }


def _moves_with_time(input: MemoryListInput) -> bool:
    """Whether the rows a list matches change with no write: a session or branch ends, a
    row expires. The namespace version then says nothing about the answer."""
    return input.applies == "ended" or input.deleted_only


async def _handle_memory_list(
    input: MemoryListInput, *, code_states: bool = False
) -> MemoryListOutput:
    """List entries under an identity tuple.

    sort_by="score" orders by how much each memory helped (`usage_score`), most first, with
    an optional per-memory_type `quotas` cap; otherwise newest-first. Both filter
    tombstoned rows. `truncated` flags that more rows would have returned.
    """
    import server.memory.store as memory_repo
    from server.operations import read_projection

    if input.deleted_only:
        input = input.model_copy(update={"include_tombstoned": True, "sort_by": "recency"})
    # The entry field whitelist (None = every field) and the hard tag filter, in any case
    # (memory.search matches tags exactly).
    keep = read_projection.resolve(
        _MemoryListEntry,
        list(input.fields or []),
        always=read_projection.LIST_ENTRY_ALWAYS,
    )
    tag_filter = list_tag_filter(input.tags, every=input.tags_every)

    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    scope = request_scope()
    from server.memory.app.served_superseded import served_flags

    _served = served_flags(input)  # duplicates and superseded rows

    if input.sort_by == "score":
        ids = await _memory_id_filter(input)
        if ids is None:
            return _project_entries(MemoryListOutput(entries=[], truncated=False), keep)
        out = await _list_by_score(input, tag_filter, _served, ids, code_states=code_states)
        return _project_entries(out, keep)

    # The namespace's newest version is the change watermark. A poller that sends the one it
    # has learns "nothing moved" from this one small read instead of the page, the total and the
    # today-count under FINAL. As a decimal string: the value is above 2^53 and a JavaScript
    # client rounds a number that large (the watermark would never match).
    nsv = await memory_repo.namespace_version(input.org, input.namespace)
    namespace_version = str(nsv) if nsv else ""
    known = input.known_version
    if (
        known is not None
        and not _moves_with_time(input)
        and namespace_version
        and str(known) == namespace_version
    ):
        return MemoryListOutput(
            entries=[],
            truncated=False,
            namespace_version=namespace_version,
            unchanged=True,
        )
    # After the watermark, so a poll that learns "nothing moved" reads no ref.
    ids = await _memory_id_filter(input)
    if ids is None:
        return _project_entries(
            MemoryListOutput(entries=[], truncated=False, namespace_version=namespace_version),
            keep,
        )

    # A caller that wants the number and not the page gets the two counts and no rows (asking
    # for `limit 1` instead would cost the whole page statement — ~4 MB for one integer).
    count_only = bool(input.count_only)
    rows: list[Any] = []
    if not count_only:
        # +1 to detect truncation.
        rows = await memory_repo.list_by_namespace(
            identity,
            memory_type=input.memory_type or None,
            key_prefix=input.prefix or None,
            source_trace=input.source_trace or None,
            tag_filter=tag_filter,
            contains=input.contains or None,
            pinned_only=input.pinned_only,
            conflicted_only=input.conflicted_only,
            undecided_only=input.undecided_only,
            deleted_only=input.deleted_only,
            order_by="created_at_desc",
            limit=input.limit + 1,
            offset=input.offset,
            include_tombstoned=input.include_tombstoned,
            preview=True,  # The stored 2 KB preview, not the value
            **_served,
            **ids,
            scope=scope,
        )
    # Sampled before the rows so a poller never misses a write, and again after: a write in
    # between leaves rows newer than the version, so none is served (a pager reads it as moved).
    if namespace_version and not count_only:
        after = await memory_repo.namespace_version(input.org, input.namespace)
        if str(after) != namespace_version:
            namespace_version = ""
    truncated = len(rows) > input.limit
    rows = rows[: input.limit]
    rows_read = len(rows)
    # A row whose located version was gone before its preview was read is left out, after
    # the page's own figures are taken: the next read lists it at its head.
    rows = [r for r in rows if not r.value_unread]
    rows = await _served_by_authority(input, rows, _served)
    if _wants_usage(keep):
        rows = await memory_repo.overlay_usage_totals_many(rows)
    refs = await _instruction_refs(
        input, {str(r.memory_id): _trust.row_content_sha256(r) for r in rows}
    )
    total, today = await _list_counts(
        input, identity, tag_filter, _served, scope, namespace_version, ids
    )
    preview_chars = _preview_chars(input)
    lapses: labels.Lapses = {}
    label_views = {str(r.memory_id): await labels.view_of(input.org, r, lapses) for r in rows}
    out = MemoryListOutput(
        total=total,
        today=today,
        namespace_version=namespace_version,
        **await _hidden_under_prefix(input, identity, tag_filter, _served, total, ids),
        entries=[
            _MemoryListEntry(
                memory_key=r.memory_key,
                memory_id=str(r.memory_id),
                label=label_views.get(str(r.memory_id)),
                memory_type=r.memory_type,
                confidence=r.confidence,
                version=r.version,
                created_at=r.created_at,
                updated_at=r.updated_at or r.created_at,
                expires_at=r.expires_at,
                expired=awaits_delete(r),
                valid_at=r.valid_at,
                tombstoned_at=r.tombstoned_at,
                status=r.status or "active",
                pinned=r.pinned,
                verified_by=r.verified_by,
                verification=_trust.verification_state(
                    r.verified_by,
                    r.verified_sha256,
                    _trust.row_content_sha256(r),
                ),
                evidence_count=r.evidence_count,
                recall_count=r.recall_count,
                last_recalled_at=r.last_recalled_at,
                sensitivity=r.sensitivity,
                tags=list(r.tags or []),
                kind_state=kind_state(r.memory_type, r.tags),
                # A row labelled high after the extractor ran keeps entities mined from
                # its value.
                entities=[] if r.sensitivity == "high" else public_entities(r.entities),
                agent=r.agent or "",
                user_id=r.user_id or "",
                session_id=r.session_id or "",
                source_trace=trace_body(r.source_trace),
                source_class=fenced_class(r.source_class),
                value=pv,
                value_truncated=pcut,
                # A short secret's hash can be guessed; a high row's comes with the value.
                content_sha256="" if r.sensitivity == "high" else _trust.row_content_sha256(r),
                char_limit=r.char_limit,
                instruction_refs=refs.get(str(r.memory_id), []),
                fact_scope_label=person_label(input.org, r.tags, r.actor),
            )
            for r, (pv, pcut) in ((r, _preview_for_list(r, preview_chars)) for r in rows)
        ],
        truncated=truncated,
        rows_read=rows_read,
    )
    want = wanted_trust_fields(input.fields)
    pairs = list(zip(out.entries, rows, strict=True))
    await apply_page_trust(input.org, pairs, want=want)
    await mark_protected(input.org, pairs)
    if code_states:
        set_states(out.entries, await read_states("memory.list", input.org, rows))
    if input.deleted_only:  # after the link read, whose shape this one's budget covers
        await mark_restore_refused(
            input.org, input.namespace, pairs, narrowed=scope.narrowed, by=input._marks_by
        )
    return _project_entries(out, keep)


# The private notes the first page of a team's list carries; `private_to` reads the rest.
PRIVATE_ENTRIES = 50  # not a setting: an answer's bound, as the output model states it
# not a setting: the seconds the private list keeps, after its restore marks, to answer
# inside its own cut
_AFTER_MARKS_S = 0.05


async def handle_memory_list_op(input: MemoryListInput) -> MemoryListOutput:
    """The memory.list op: `_list_op`, with what a list of the present covered
    (`present_read_coverage`), the same on the team's part."""
    out = await _list_op(input)
    if out.coverage is None:
        out.coverage = _list_coverage(out)
        if (team := private_notes.team_part(out)) is not out:
            team.coverage = _list_coverage(team)
    return out


def _list_coverage(out: MemoryListOutput) -> Coverage:
    """The coverage of `out`, a list of the present: the entries it holds, an answer
    that counts rows or tells a poller nothing moved holding something."""
    held = len(out.entries) + len(out.private_entries)
    return present_read_coverage(held, empty=not held and not out.total and not out.unchanged)


async def _list_op(input: MemoryListInput) -> MemoryListOutput:
    """`_listed`, and on the first page of today's list the caller's own private notes
    about the namespace, listed beside it from their own under the same filters. The
    team's part is the one every other caller gets, `unchanged` included."""
    today = input.as_of is None and input.known_as_of is None and input.cursor is None
    if input.offset or input.private_to or not today or continues(input):
        return await _listed(input)
    unread = "", MemoryListOutput(entries=[], truncated=False)
    reading = asyncio.create_task(
        private_notes.beside("memory.list", partial(_own_notes, input), unread),
        name="memory.list.private",
    )
    try:
        out = await _listed(input)
        notes = await reading
    finally:
        reading.cancel()
    if notes is None:
        return out
    # For a person who has none too: the team's ledger shows the budget of each call. A
    # page that read the refusal policy for its marks keeps that shape's larger budget.
    note_costlier_budget_shape("memory.list", "private")
    home, page = notes
    if page.total:
        out._team_part = out.model_copy()
        out.private_entries, out.private_total = page.entries, page.total
        out.private_namespace = home if page.entries else ""
    return out


async def _own_notes(input: MemoryListInput) -> tuple[str, MemoryListOutput] | None:
    """The caller's own namespace and its list of their private notes about
    `input.namespace`; None for a caller the notes are not for."""
    # This read is cut at `private_notes.READ_S`. The marks of its deleted rows stop
    # `_AFTER_MARKS_S` short of that, so a cut policy read leaves the marks out and the
    # notes answer; under Postgres they do when the cut read's connection is given back
    # in that time.
    marks_by = asyncio.get_running_loop().time() + private_notes.READ_S - _AFTER_MARKS_S
    to = await private_notes.reach(input.org, input.namespace, if_room=True)
    if to is None:
        return None
    if not await private_notes.holds(to):
        return to.home, MemoryListOutput(entries=[], truncated=False)
    # A note is the person's own, whichever of their agents saved it.
    asked = {"namespace": to.home, "private_to": to.team, "agent": "*", "known_version": None}
    own = input.model_copy(update={**asked, "limit": PRIVATE_ENTRIES})
    own._count_today = False  # the answer has no field for it
    own._marks_by = marks_by
    return to.home, await _listed(own)


async def _listed(input: MemoryListInput) -> MemoryListOutput:
    """`handle_memory_list`, with the code state of today's entries
    (unless only their count is asked), and its session and branch entries off the
    request's line marked as ended when they are (`scope_ended.mark_ended`). Under
    `applies="ended"` every entry is: the filter listed only those. Only the op does both:
    procedure.list lists through `handle_memory_list` and serves neither. An entry of a
    list at another time keeps the state it had then."""
    out = await handle_memory_list(input, code_states=not input.count_only)
    today = [e for e in out.entries if e.verdict is None]
    if input.applies == "ended":
        for e in today:
            e.fact_scope_ended = True
    else:
        await serve_line.mark_ended(input.org, input.namespace, today, op="memory.list")
    return out


async def _list_counts(
    input: MemoryListInput,
    identity: Any,
    tag_filter: Any,
    _served: ServedFlags,
    scope: ReadFilters,
    namespace_version: str,
    ids: MemoryIdFilter,
) -> tuple[int, int]:
    """The total and today counts, the second 0 for a list that skips it (`_count_today`),
    remembered per (scope, label scope, namespace version, UTC day). Not remembered under an
    `instruction_state` filter: a sync changes the ids it matches and leaves the namespace
    version as it was."""
    # The two counts under FINAL are remembered per (scope, label scope, namespace version,
    # UTC day) — a changed page recomputes them once, not on every poll that saw a change.
    from datetime import UTC, datetime

    import server.memory.store as memory_repo

    _today_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    # The rows the request may read (the counts' own load answers from the request's memo):
    # two readers of one namespace and filters count different rows once removals lapse.
    label = await label_scope.scope(input.org, [input.namespace])
    filters = (
        scope,  # a frozen dataclass: its repr is its scope, user and session
        label.cache_key,
        input.agent,
        input.user_id,
        input.session_id,
        input.memory_type or "",
        input.prefix or "",
        input.source_trace or "",
        tag_filter,
        input.contains or "",
        bool(input.pinned_only),
        bool(input.conflicted_only),
        bool(input.undecided_only),
        bool(input.deleted_only),
        bool(input.include_tombstoned),
        tuple(sorted(_served.items())),
        ids["id_prefix"],
        ids["applies"],
        ids["private_tag"],
        input._count_today,
    )
    count_key = (
        input.org,
        input.namespace,
        hashlib.blake2b(repr(filters).encode(), digest_size=16).hexdigest(),
        namespace_version,
        _today_start.date().isoformat(),
    )
    remembered = (
        bool(namespace_version) and ids["ref_states"] is None and not _moves_with_time(input)
    )
    cached = _list_counts_cache.get(count_key) if remembered else None
    if cached is not None:
        total, today = cached
    else:
        count = partial(
            memory_repo.count_by_namespace,
            identity,
            memory_type=input.memory_type or None,
            key_prefix=input.prefix or None,
            source_trace=input.source_trace or None,
            tag_filter=tag_filter,
            contains=input.contains or None,
            pinned_only=input.pinned_only,
            conflicted_only=input.conflicted_only,
            undecided_only=input.undecided_only,
            deleted_only=input.deleted_only,
            include_tombstoned=input.include_tombstoned,
            **_served,
            **ids,
            scope=scope,
        )
        total = await count()
        # "Today" = created since UTC midnight. CH stores naive-UTC DateTimes, so
        # pass a naive UTC boundary to match.
        today = await count(created_since=_today_start) if input._count_today else 0
        if remembered:
            _list_counts_cache.put(count_key, (total, today))
    return total, today


async def _served_by_authority(
    input: MemoryListInput, rows: list[Any], served: ServedFlags
) -> list[Any]:
    """Under Postgres, only what the authority still serves at this version: a delete, a
    rewrite or a redaction not yet published leaves the page. A recovery listing shows a
    head the authority has since only deleted as that deleted head, within the listing's
    own filters."""
    import server.memory.store as memory_repo

    if not input.include_tombstoned:
        return await memory_repo.served_rows(rows)
    hidden = frozenset(status for status, flag in _STATUS_FLAGS if not served[flag]) | {"rejected"}
    return await memory_repo.recovered_rows(
        rows, source_trace=input.source_trace or None, hidden_statuses=hidden
    )


async def _list_by_score(
    input: MemoryListInput,
    tag_filter: TagFilter | None,
    served: ServedFlags,
    ids: MemoryIdFilter,
    *,
    code_states: bool = False,
) -> MemoryListOutput:
    """sort_by="score": the most helpful first (`usage_score.helped_sql`), then the newest,
    with the optional per-memory_type `quotas` cap; tags match in any case."""
    import server.memory.store as memory_repo

    params: dict[str, Any] = {
        "org": input.org,
        "ns": input.namespace,
        "lim": input.limit + 1,
    }
    # `*` on an identity axis drops that axis from WHERE, the rule the recency path
    # (`memory_repo.list_by_namespace`) applies; comparing `agent = '*'` literally would return
    # 0 rows for every namespace-wide caller. The writer columns are selected so a wildcard
    # read can tell whose row each entry is, as the recency entries do.
    # The fold's table has no session column, so its join is narrowed by the writer's
    # predicates alone.
    scope = request_scope()
    writer = user_where(scope, params)
    sessions = session_where(scope, params)
    for axis, pname, predicates in (
        ("agent", "agent", writer),
        ("user_id", "uid", writer),
        ("session_id", "sid", sessions),
    ):
        val = getattr(input, axis)
        if val != "*":
            predicates.append(f"{axis} = {{{pname}:String}}")
            params[pname] = val
    # `ns` stays bound for the usage fold's join, whose table holds no label column.
    where = [
        "org = {org:String}",
        await label_scope.where(params, org=input.org, targets=[input.namespace]),
        "tombstoned_at IS NULL",
        "status != 'rejected'",
        *writer,
        *sessions,
    ]
    if not served["include_duplicates"]:
        where.append("status != 'duplicate'")
    if not served["include_superseded"]:
        where.append("status != 'superseded'")
    if not served["include_proposed"]:
        where.append("status != 'proposed'")
    if input.memory_type:
        where.append("memory_type = {mt:String}")
        params["mt"] = input.memory_type
    if input.prefix:
        where.append("startsWith(memory_key, {p:String})")
        params["p"] = input.prefix
    if tag_filter is not None:
        where.append(tag_where(tag_filter, params))
    if input.contains:
        where.append(memory_repo.CONTAINS_PREDICATE)
        params["contains"] = input.contains
    if input.pinned_only:
        where.append("pinned = 1")
    if input.conflicted_only:
        where.append("status = 'conflicted'")
    if input.undecided_only:
        # Unaliased: the usage fold's join adds only `usage_*` columns.
        where.append(memory_stage.UNDECIDED_SQL)
    memory_repo.memory_id_where(where, params, **ids)
    # Wider pool so per-type quota trimming has rows to choose from.
    if input.quotas:
        params["lim"] = sum(input.quotas.values()) * 4 + 1
    # Cap value preview at 2 KB so long documents-as-memories don't bloat
    # the response; callers needing full value round-trip via memory.get.
    # The ORDER BY reads the score as last folded, from the writer's rows of the fold's
    # table; the rows served are raised to their usage totals, or under Postgres take
    # their heads' counter rows.
    sql = f"""
        SELECT
            memory_id, memory_key, memory_type, confidence, version,
            created_at, expires_at, on_expire, tombstoned_at, valid_at, pinned, pinned_by,
            status, evidence_count, recall_count, last_recalled_at,
            tags, entities, files, source_trace, sensitivity,
            verified_by, verified_sha256, verified_at, verified_via, confirmed_at,
            content_sha256, agent, user_id, session_id, actor, source_class, redacted_at,
            value_preview AS value,
            value_len > 2048 AS value_truncated
        FROM loom.memory FINAL
        {usage_counters.folded_join(" AND ".join(writer))}
        WHERE {" AND ".join(where)}
        ORDER BY {usage_score.helped_sql()} DESC, created_at DESC
        LIMIT {{lim:UInt64}}
    """
    rows_dict = await get_client().query_all(sql, params=params)
    if input.quotas:
        rows_dict = _within_quotas(rows_dict, input.quotas, input.limit + 1)
    truncated = len(rows_dict) > input.limit
    rows_read = min(len(rows_dict), input.limit)
    page = rows_dict[: input.limit]
    rows_dict = await _counted_page(
        input, [{**r, "org": input.org, "namespace": input.namespace} for r in page]
    )
    # Total in scope (pre-limit, pre-quota) so callers can show "N of TOTAL".
    _total_row = await get_client().query_one(
        f"SELECT count() AS n FROM loom.memory FINAL WHERE {' AND '.join(where)}",
        params=params,
    )
    score_total = int(_total_row["n"]) if _total_row else 0
    refs = await _instruction_refs(
        input, {str(r["memory_id"]): _trust.selected_row_sha256(r) for r in rows_dict}
    )
    return MemoryListOutput(
        total=score_total,
        entries=await _score_entries(input, rows_dict, refs, code_states=code_states),
        truncated=truncated,
        rows_read=rows_read,
    )


async def _score_entries(
    input: MemoryListInput,
    rows: list[dict[str, Any]],
    refs: dict[str, list[InstructionRef]],
    *,
    code_states: bool,
) -> list[_MemoryListEntry]:
    """The score list's entries, a decision's with its trust fields and, with
    `code_states`, each with the state of the code it is linked to."""
    entries = [_score_entry(r, refs.get(str(r["memory_id"]), [])) for r in rows]
    pairs = list(zip(entries, rows, strict=True))
    await apply_page_trust(input.org, pairs, want=wanted_trust_fields(input.fields))
    await mark_protected(input.org, pairs)
    if code_states:
        set_states(entries, await read_states("memory.list", input.org, rows))
    return entries


async def _counted_page(input: MemoryListInput, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The score list's page, in its statement's order, with the usage counters it serves:
    under Postgres those of the head read that checks each row is still served, on
    ClickHouse the row's raised to its usage totals."""
    import server.memory.store as memory_repo

    if pg.enabled():
        return await memory_repo.served_rows_counted(rows)
    totals = await memory_repo.usage_totals_by_id(
        input.org, input.namespace, [str(r["memory_id"]) for r in rows], ch=get_client()
    )
    return [{**r, **usage_counters.raised(r, totals.get(str(r["memory_id"])))} for r in rows]


def _within_quotas(
    rows: list[dict[str, Any]], quotas: dict[str, int], keep: int
) -> list[dict[str, Any]]:
    """The rows in order, at most `quotas[type]` of each memory type (a type not named, or
    at 0, is uncapped), stopping at `keep` rows."""
    per_type_counts: dict[str, int] = {}
    kept: list[dict[str, Any]] = []
    for r in rows:
        t = r.get("memory_type", "")
        cap = int(quotas.get(t, 0))
        used = per_type_counts.get(t, 0)
        if cap > 0 and used >= cap:
            continue
        kept.append(r)
        per_type_counts[t] = used + 1
        if len(kept) >= keep:
            break
    return kept


def _score_entry(r: dict[str, Any], refs: list[InstructionRef]) -> _MemoryListEntry:
    """One score-ordered list row and its instruction-file refs. A 'high' row's value, hash
    and entities are readable by key only, through an audited read."""
    high = r.get("sensitivity") == "high"
    return _MemoryListEntry(
        memory_key=r["memory_key"],
        memory_id=str(r.get("memory_id") or ""),
        memory_type=r["memory_type"],
        confidence=float(r.get("confidence") or 0.0),
        version=int(r.get("version") or 0),
        created_at=r["created_at"],
        updated_at=r["created_at"],
        expires_at=r.get("expires_at"),
        expired=awaits_delete(r),
        valid_at=r.get("valid_at"),
        status=str(r.get("status") or "active"),
        pinned=bool(r.get("pinned") or False),
        evidence_count=int(r.get("evidence_count") or 1),
        recall_count=int(r.get("recall_count") or 0),
        last_recalled_at=r.get("last_recalled_at"),
        tags=list(r.get("tags") or []),
        kind_state=kind_state(r["memory_type"], r.get("tags") or ()),
        entities=[] if high else public_entities(r.get("entities")),
        agent=r.get("agent") or "",
        user_id=r.get("user_id") or "",
        session_id=r.get("session_id") or "",
        source_trace=trace_body(r.get("source_trace")),
        source_class=fenced_class(str(r["source_class"])),
        value=None if high else _decode_value(r.get("value")),
        value_truncated=high or bool(r.get("value_truncated")),
        verified_by=r.get("verified_by") or "",
        verification=_trust.row_verification(r),
        sensitivity=r.get("sensitivity") or "",
        instruction_refs=refs,
        fact_scope_label=person_label(r["org"], r.get("tags") or [], r.get("actor") or ""),
    )


def _project_entries(out: MemoryListOutput, keep: frozenset[str] | None) -> MemoryListOutput:
    """Stamp the resolved field whitelist on every entry so
    the wire carries only those keys (plus `LIST_ENTRY_ALWAYS`). None = untouched."""
    if keep is not None:
        for e in out.entries:
            e._projection = keep
    return out


# JSON field names are concatenated into SQL, so they must be safe identifiers.
_SAFE_IDENT_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_]*")
_AGGREGATE_FUNCS = frozenset({"count", "sum", "avg", "min", "max"})


def _assert_safe_ident(name: str, label: str) -> None:
    if not _SAFE_IDENT_RE.fullmatch(name or ""):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVALID_IDENTIFIER",
                "message": f"{label}={name!r} is not a valid field name",
            },
        )


async def handle_memory_aggregate(
    input: MemoryAggregateInput,
) -> MemoryAggregateOutput:
    """Deterministic SQL count/sum/avg/min/max over loom.memory.value JSON
    fields — the predicate queries ranking-based memory.search can't answer.

    Safety: agg_func whitelist; field names pass a strict identifier regex;
    filter values bind as CH parameters; identity tuple ANDed into the query.
    Free-text rows fall out (JSONExtract returns 0/'') rather than erroring.
    """
    if input.agg_func not in _AGGREGATE_FUNCS:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVALID_AGG",
                "message": f"unsupported agg_func: {input.agg_func}",
            },
        )
    if input.agg_func != "count":
        _assert_safe_ident(input.agg_field, "agg_field")
    for gf in input.group_by:
        _assert_safe_ident(gf, "group_by")
    for k in input.filter:
        _assert_safe_ident(k, "filter key")

    # A group or filter field is read from the stored text, a string as written: the
    # value_json path of a row stored with date inference on holds a string that reads as a
    # date as a Date. The path serves a field of the object an import keeps beside a string
    # value. `agg_field` is read from the path, and from the text where the column has none.
    select_parts: list[str] = []
    group_aliases: list[str] = []

    def _json_string(field: str) -> str:
        return (
            f"coalesce("
            f"  nullIf(JSONExtractString(value, '{field}'), ''), "
            f"  nullIf(toString(value_json.{field}), ''), "
            f"  ''"
            f")"
        )

    def _json_float(field: str) -> str:
        return (
            f"if(isNull(value_json.{field}), "
            f"  JSONExtractFloat(value, '{field}'), "
            f"  toFloat64(value_json.{field}))"
        )

    for gf in input.group_by:
        select_parts.append(f"{_json_string(gf)} AS {gf}_g")
        group_aliases.append(f"{gf}_g")

    if input.agg_func == "count":
        select_parts.append("count() AS metric")
    else:
        select_parts.append(f"{input.agg_func}({_json_float(input.agg_field)})::Float64 AS metric")
    # The classes of a group's rows, for the class its values are served under.
    select_parts.append("groupUniqArray(source_class) AS source_classes")

    select_clause = ", ".join(select_parts)
    group_clause = "GROUP BY " + ", ".join(group_aliases) if group_aliases else ""

    params: dict[str, Any] = {
        "org": input.org,
        "agent": input.agent,
        "uid": input.user_id,
    }
    where = [
        "org = {org:String}",
        await label_scope.where(params, org=input.org, targets=[input.namespace]),
        "agent = {agent:String}",
        "user_id = {uid:String}",
        "tombstoned_at IS NULL",
        # A high value is readable by key only: never a group key, and never a filter that
        # would let a caller test guesses against it by count.
        "sensitivity != 'high'",
    ]
    where.extend(scope_where(request_scope(), params))
    for i, (k, v) in enumerate(input.filter.items()):
        ph = f"f{i}"
        where.append(f"{_json_string(k)} = {{{ph}:String}}")
        params[ph] = v

    where_clause = " AND ".join(where)

    sql = (
        f"SELECT {select_clause} "
        f"FROM loom.memory FINAL "
        f"WHERE {where_clause} "
        f"{group_clause} "
        f"ORDER BY metric DESC "
        f"LIMIT {int(input.limit)}"
    )

    ch = get_client()
    # the caller picks the fields, groups and filters: the caller-shaped ceilings apply
    with caller_shaped():
        rows = await ch.query_all(sql, params=params)

    out_rows: list[_AggregateRow] = []
    for r in rows:
        group = {gf: str(r.get(f"{gf}_g", "")) for gf in input.group_by}
        metric_raw = r.get("metric", 0)
        out_rows.append(
            _AggregateRow(
                group=group,
                metric=float(metric_raw),
                source_class=provenance.copied_of(*(r.get("source_classes") or ())),
            )
        )

    return MemoryAggregateOutput(rows=out_rows, sql_executed=sql)


async def follow_duplicate(input: Any, row: Any) -> tuple[Any, str | None]:
    """`memory.get(follow=true)`: the live canonical a `status='duplicate'` row points to, read
    by `duplicate_of` in this org and namespace — search's substitution rule on a point read —
    following a chain up to three hops. Returns `(row, resolved_from)`: the canonical and the
    key asked for, or the exact row and None when the row is not a duplicate or its canonical
    is gone, tombstoned, expired, in another namespace or not live (the orphan case
    `memory.resolve_orphan_duplicates` repairs)."""

    import server.memory.store as memory_repo

    cur = row
    for _ in range(3):
        if str(getattr(cur, "status", "") or "") != "duplicate":
            break
        target = str(getattr(cur, "duplicate_of", "") or "")
        if not target:
            break
        canon = await memory_repo.get_by_id(
            target,
            org=input.org,
            namespace=input.namespace,
            include_usage_totals=reads_usage_totals(),
            fresh=True,
            scope=request_scope(),
        )
        if canon is None or getattr(canon, "tombstoned_at", None) is not None:
            break
        exp = getattr(canon, "expires_at", None)
        if exp is not None and exp.replace(tzinfo=None) <= naive_utc_now():
            break
        cur = canon
    if cur is row or str(getattr(cur, "status", "") or "") not in ("active", "conflicted"):
        return row, None
    return cur, str(input.memory_key)


async def _canonical_keys_for_rows(org: str, namespace: str, rows: list[Any]) -> dict[str, str]:
    """Memory_key → canonical key for the `duplicate` rows of a read ("" when the canonical is
    gone); one keyed read, only when a duplicate is among them. Fail-open: the rows still
    return."""
    dups = {
        r.memory_key: str(getattr(r, "duplicate_of", "") or "")
        for r in rows
        if str(getattr(r, "status", "") or "") == "duplicate"
    }
    if not dups:
        return {}
    from server.memory.app.served_duplicates import canonical_keys_for

    try:
        by_id = await canonical_keys_for(org, namespace, list(dups.values()))
    except Exception as e:  # noqa: BLE001 — rows return without canonicals
        degradations.partial("memory.get", "canonical_unread", e)
        log.warning("memory.get: canonical lookup failed: %s", e)
        by_id = {}
    return {k: by_id.get(cid, "") for k, cid in dups.items()}


async def _bulk_get_at(
    input: MemoryBulkGetInput, instants: Instants, keep: frozenset[str] | None
) -> MemoryBulkGetOutput:
    """memory.bulk_get for another time: every key asked gets an entry with its verdict,
    under one coverage block; `missing` lists the keys whose entry has `found: false`.
    A key is read literally: a chunk id has no version history of its own."""
    from server.memory.app import past_time
    from server.memory.app.get_output import past_output
    from server.memory.app.read_receipts import note_row

    read = await past_time.read_keys(
        input.org,
        input.namespace,
        (input.agent, input.user_id, input.session_id),
        input.memory_keys,
        instants,
        stated_dates_only=input.stated_dates_only,
        widen=False,
    )
    results: dict[str, MemoryGetOutput] = {}
    served: list[tuple[str, MemoryRow]] = []
    for key, answer in read.answers.items():
        out = past_output(answer, None)
        out._projection = keep
        results[key] = out
        if answer.serves_value and answer.row is not None:
            served.append((key, answer.row))
    await past_time.audit_high_reads(
        input.org,
        input.namespace,
        input.agent,
        [(key, row) for key, row in served if read.answers[key].high],
    )
    if served:
        _record_read_exposure("memory.bulk_get", input, [key for key, _ in served])
    for key, row in served:
        note_row(row, high=read.answers[key].high)
    missing = [k for k in input.memory_keys if not results[k].found]
    return MemoryBulkGetOutput(results=results, missing=missing, coverage=read.coverage)


async def shared_rows(
    org: str, namespace: str, keys: Sequence[str], *, scope: ReadFilters | None = None
) -> list[MemoryRow]:
    """The namespace-wide rows (agent, user and session `-`) at `keys`, as the request is
    served them under either authority, or as `scope` reads them when given, tombstoned
    ones and those classed `high` left out: another plane's read of the records it keeps
    as memory, which audits no read of a `high` row."""
    import server.memory.store as memory_repo

    identity = memory_repo.Identity(
        org=org, namespace=namespace, agent="-", user_id="-", session_id="-"
    )
    return await memory_repo.get_many_by_keys(
        identity, list(keys), scope=scope or request_scope(), exclude_high_sensitivity=True
    )


def note_shared_served(operation: str, org: str, namespace: str, rows: Sequence[MemoryRow]) -> None:
    """Note the rows of `shared_rows` that another plane's `operation` served, as
    `memory.bulk_get` notes its own: their keys in the exposure ledger, and each row at its
    version for the request's read receipts (`note_row`). Never raises."""
    import server.memory.store as memory_repo
    from server.memory.app.read_receipts import note_row

    if not rows:
        return
    identity = memory_repo.Identity(
        org=org, namespace=namespace, agent="-", user_id="-", session_id="-"
    )
    _record_read_exposure(operation, identity, [str(r.memory_key) for r in rows])
    for row in rows:
        note_row(row)


async def handle_memory_bulk_get(
    input: MemoryBulkGetInput,
) -> MemoryBulkGetOutput:
    """Fetch many memory rows by key, each answered as memory.get answers it, except that a
    row past `expires_at` is served until the expiry sweep, as memory.list serves it (a
    'high' one is not).

    Excludes tombstoned rows from `found`. Missing keys land in `missing`."""
    import server.memory.store as memory_repo
    from server.memory.app import past_time
    from server.operations import read_projection

    # One whitelist for every entry; an unknown name is a 422
    # before the read. None = every field. A decision's people fields are served on a read
    # of one row alone, so a whitelist cannot name them here.
    instants = past_time.instants_of(
        "memory.bulk_get",
        known_as_of=input.known_as_of,
        as_of=input.as_of,
        stated_dates_only=input.stated_dates_only,
    )
    keep = read_projection.resolve_names(
        read_projection.wire_names(MemoryGetOutput) - PEOPLE_WIRE,
        list(input.fields or []),
        always=read_projection.GET_ALWAYS if instants is None else read_projection.GET_AT_ALWAYS,
    )
    if instants is not None:
        # Before the empty-keys answer: an answer for another time always carries coverage.
        return await _bulk_get_at(input, instants, keep)
    if not input.memory_keys:
        return MemoryBulkGetOutput(results={}, missing=[])

    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    # A `chunk:memory.set:<key>:<n>` id (a memory.search chunk hit) names its parent fact in
    # the id; a bulk reader that got chunk ids back from a search reads the parent rows here
    # instead of a miss, when no row is stored under the id itself. The parent's row answers
    # under every id that asked for it, with `canonical_key` naming the parent (so the caller
    # can fold) and `resolved_from` the id.
    from server.memory.app.handlers import chunk_parent_key

    parent_of: dict[str, str] = {}
    for k in input.memory_keys:
        parent = chunk_parent_key(k)
        if parent:
            parent_of[k] = parent
    # The literal keys too: `memory.set` takes a key shaped like a chunk id, and its own row
    # answers before the parent (the alias below fills only a real miss).
    wanted = list(dict.fromkeys([*input.memory_keys, *parent_of.values()]))
    # Like memory.list, a bulk read serves a row past `expires_at` until the expiry sweep
    # tombstones it (memory.get does not), so the export lists and reads the same rows. The
    # read leaves out a 'high' row past its retention window: the window is why it has one.
    rows = await memory_repo.get_many_by_keys(identity, wanted, scope=request_scope())
    if _wants_usage(keep) and reads_usage_totals():
        rows = await memory_repo.overlay_usage_totals_many(rows)
    canonical = await _canonical_keys_for_rows(input.org, input.namespace, rows)
    successors = await shown_successors(input.org, input.namespace, rows)
    # Same answer as memory.get, so a bulk reader (the OKF exporter, the dashboard preload)
    # sees identity, lifecycle, sensitivity, attestation and code links without N gets. The
    # conflict verdict is left to memory.get.
    fetched: dict[str, tuple[MemoryRow, MemoryGetOutput]] = {}
    lapses: labels.Lapses = {}
    for r in rows:
        canonical_key = canonical.get(r.memory_key)
        out = row_output(
            r,
            sha=_trust.row_content_sha256(r),
            canonical_key=canonical_key,
            duplicate_of=duplicate_of_shown(r, canonical_key),
            superseded_by=successors.get(str(r.memory_id), ""),
            label=await labels.view_of(input.org, r, lapses),
        )
        out._projection = keep
        fetched[r.memory_key] = (r, out)
    await mark_protected(input.org, [(out, r) for r, out in fetched.values()])
    # Only the keys asked are served (and audited): a parent read to fill a chunk-id alias
    # answers under that alias, never under its own key unless that was asked too.
    results: dict[str, MemoryGetOutput] = {}
    answered: dict[str, MemoryRow] = {}
    for k in input.memory_keys:
        if k in fetched:
            row, served = fetched[k]
            results[k] = served
        elif parent_of.get(k) in fetched:
            row, parent_out = fetched[parent_of[k]]
            # `resolved_from` marks an answer given by another row, as memory.get marks one
            alias = parent_out.model_copy(
                update={
                    "canonical_key": parent_out.canonical_key or parent_of[k],
                    "resolved_from": k,
                }
            )
            results[k] = alias
        else:
            continue
        answered[str(row.memory_id)] = row
    high = [
        {"memory_key": r.memory_key, "memory_id": mid, **audit_label.subject_field(r)}
        for mid, r in answered.items()
        if r.sensitivity == "high"
    ]
    # A key read of a 'high' row is audited, as memory.get audits it.
    if high:
        note_budget_shape("audited")
    await _audit.emit_many(
        "memory.sensitive_read",
        org=input.org,
        namespace=input.namespace,
        actor=writer_actor(input.agent),
        subjects=high,
    )
    # the rows served, by their own keys: a chunk id answers with its parent's row
    _record_read_exposure(
        "memory.bulk_get", input, list(dict.fromkeys(r.memory_key for r in answered.values()))
    )
    from server.memory.app.read_receipts import note_row

    for r in answered.values():
        note_row(r)
    if wants_states(input.fields):
        states = await read_states("memory.bulk_get", input.org, list(answered.values()))
        set_states(results.values(), states)
    missing = [k for k in input.memory_keys if k not in results]
    return MemoryBulkGetOutput(results=results, missing=missing)


async def handle_memory_statuses(input: MemoryStatusesInput) -> MemoryStatusesOutput:
    """memory.statuses: each id's current status in the namespace, inside the request's
    read scope. An id that is not a UUID, or that the namespace does not hold, is left
    out, as one the caller may not read is."""
    import server.memory.store as memory_repo

    ids: list[str] = []
    for raw in input.memory_ids:
        try:
            ids.append(str(uuid.UUID(raw)))
        except ValueError:
            continue
    ids = list(dict.fromkeys(ids))  # an id asked twice is read once
    if not ids:
        return MemoryStatusesOutput()
    rows = await memory_repo.statuses_by_ids(
        input.org, input.namespace, ids, scope=request_scope(), ch=get_client()
    )
    return MemoryStatusesOutput(rows=[MemoryStatus(**r) for r in rows])


async def handle_memory_keys(input: MemoryKeysInput) -> MemoryKeysOutput:
    """The identity and key of every row memory.list serves with `include_superseded` and
    `include_duplicates`, in one read: a set an exporter can check its paged listing
    against. A row that moves while pages are read can be skipped."""
    import server.memory.store as memory_repo

    rows = await memory_repo.live_keys(
        input.org, input.namespace, scope=request_scope(), limit=input.limit
    )
    keys = [MemoryKeyRef(**r) for r in rows[: input.limit]]
    _record_read_exposure("memory.keys", input, list(dict.fromkeys(k.memory_key for k in keys)))
    return MemoryKeysOutput(keys=keys, truncated=len(rows) > input.limit)


async def live_row_count(org: str, namespace: str, *, ch: Any | None = None) -> int:
    """How many memory rows of the namespace are not tombstoned, served or not, ignoring
    the caller's read scope."""
    import server.memory.store as memory_repo

    return await memory_repo.live_row_count(org, namespace, ch=ch)


async def live_row_counts_by_writer(
    org: str, namespace: str, *, not_by: Sequence[str]
) -> tuple[int, int]:
    """`live_row_count`, and how many of those rows no actor in `not_by` wrote."""
    import server.memory.store as memory_repo

    return await memory_repo.live_row_counts_by_writer(org, namespace, not_by=not_by)


async def shared_memory_count(org: str, namespace: str) -> int:
    """How many live memory rows of the namespace are written for no one user (`user_id`
    '-'): what every reader of the namespace reads, whoever asks."""
    import server.memory.store as memory_repo

    shared = ReadFilters(scope="own_user", user_id="-", session_id=None)
    return (await memory_repo.live_tally(org, namespace, scope=shared))[0]


async def memory_tally(
    org: str, namespace: str, *, stored_only: bool = False
) -> tuple[int, datetime | None]:
    """How many live memory rows the namespace holds inside the request's read scope,
    and the newest write; `stored_only`, of its own rows, without its shadow's."""
    import server.memory.store as memory_repo

    return await memory_repo.live_tally(
        org, namespace, scope=request_scope(), stored_only=stored_only
    )


async def document_decision_tally(
    org: str, namespace: str, source_uris: list[str]
) -> list[dict[str, Any]]:
    """The live decision rows citing a document of the namespace, inside the request's
    read scope, per document of `source_uris` and '' for the rest."""
    from server.memory.store import document_decisions

    return await document_decisions.decisions_by_document(
        org, namespace, source_uris, scope=request_scope()
    )


async def identity_tally(
    org: str, namespace: str, column: IdentityColumn, *, limit: int
) -> tuple[int, list[tuple[str, int]]]:
    """Distinct agents, actors or users on live rows inside the request's read scope,
    and the `limit` with the most rows."""
    import server.memory.store as memory_repo

    return await memory_repo.identity_tally(
        org, namespace, column, scope=request_scope(), limit=limit
    )
