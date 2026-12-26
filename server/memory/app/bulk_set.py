"""memory.bulk_set, the batch write path set_from_messages and memory.import write
through: the live-row lookup, identity dedup, entity resolution, conflict verdicts,
the insert, and the projections and audit that follow it."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import nullcontext
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, cast

from server.core import audit_label, label_scope, org_quota, pg, pg_lease
from server.core.background import gather_or_cancel
from server.core.ch import get_client, sequential_reads
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.error_summary import error_summary
from server.core.errors import (
    BackendUnavailableError,
    ChecksRequiredError,
    LoomServerError,
    ValidationError,
)
from server.core.hashing import hash_text
from server.core.hashing import sha256_value as _content_sha256
from server.core.vectors import codes_state
from server.embedding import get_embedder
from server.identity.app.request_scope import request_scope
from server.identity.domain.ontology_notes import Note
from server.identity.domain.read_scope import scope_and
from server.llm import customer
from server.memory.api.models_bulk import (
    MemoryAppendBatchInput,
    MemoryBulkSetInput,
    MemoryBulkSetOutput,
    _BulkSetEntry,
)
from server.memory.api.models_common import retired_next_hint, set_next_hint
from server.memory.app import (
    after_write,
    blacklist_guard,
    capture_review,
    graph_write_marks,
    kind_status,
    labels,
    pg_admission,
    pin_guard,
    restates,
    scan_ceiling,
    suite_holds,
    webhooks,
    write_notes,
)
from server.memory.app import standing as row_standing
from server.memory.app.bulk_rows import (
    _BULK_CARRIED_COLS,
    BatchRetry,
    IdentityDupes,
    Keeper,
    StepOutcome,
    _bulk_build_rows,
    _bulk_embed_rows,
    _BulkWriteState,
    _Step,
    advise_branches,
    holds_protected,
    settle_steps,
    write_step_results,
)
from server.memory.app.bulk_verdicts import (
    BulkVerdictPlan,
    apply_bulk_verdicts,
    stamp_proposals,
)
from server.memory.app.edge_links import drop_undeclared_edges_beside, owes_undeclared_drop
from server.memory.app.edge_repair import EdgeClose, end_overtaken_edges, record_edges_closes
from server.memory.app.graph_holders import derives_graph, edge_holders, states_graph_facts
from server.memory.app.high_fence import fence_high, fenced_once_committed
from server.memory.app.projection_errors import (
    bulk_projection_payload,
    bulk_source_resource_id,
    failed_projection,
    record_input_projection_failure,
    restated_repair_payload,
)
from server.memory.app.projection_failures import FOLLOW_ROWS
from server.memory.app.projections import (
    edge_nodes,
    value_sha256,
    write_entity_edges,
    write_entity_triples,
    write_entity_types,
    write_entity_vectors,
)
from server.memory.app.provenance import evidence_stored, hold_mark, writer_actor
from server.memory.app.reused_vectors import ReusedVectors
from server.memory.app.set_commit import as_said, restore_call, restore_calls, set_peers
from server.memory.app.set_entities import declared_entities
from server.memory.app.triple_projections import reconcile_row_facts, write_derived_facts
from server.memory.app.write_fence import lift_after_insert, lift_before_insert
from server.memory.domain import fact_scope, memory_stage, protection, review_policy, standing
from server.memory.domain.conflicts import (
    APPEND_ONLY_POLICY,
    ConflictResult,
    conflict_date,
    kept_versions,
)
from server.memory.domain.entity_sentinels import public_entities
from server.memory.domain.expire_reasons import is_sweep_tombstone
from server.memory.domain.memory_types import is_embedded, judged_alone
from server.memory.domain.proposal_review import other_name
from server.memory.domain.provenance import is_okf_trace
from server.memory.domain.record_kinds import carry_state, is_reserved
from server.memory.domain.sensitivity import receipt_hash
from server.memory.domain.temporal_sql import LIVE_STATUSES
from server.memory.domain.webhook_events import EventType
from server.memory.store import (
    conflict_candidates,
    identity_key,
    pg_memory,
    pg_publish,
    protection_gate,
    refusals,
    review_gate,
)
from server.memory.store import conflicts as conflicts_store
from server.memory.store.conflict_candidates import PinnedHolder
from server.memory.store.lifecycle import finish_followups
from server.memory.store.pg_memory import (
    Admission,
    AdmissionContendedError,
    AdmissionMoved,
    HeadMoved,
    PeerErased,
    write_recheck,
)
from server.memory.store.reads import CURRENT_ROWS
from server.memory.store.rows import Identity, IdentityKey, MemoryRow, json_column
from server.observability import degradations
from server.observability.budget_shape import note_budget_shape

if TYPE_CHECKING:
    from server.memory.app.auto_resolution import Follow
    from server.memory.app.search.clock import StageClock

log = logging.getLogger(__name__)


# Per-request override of settings.memory_extract_value_updates, set by
# handle_memory_set_from_messages from `input.detect_updates`; the bulk write the
# extraction pipeline makes reads it. The count of links that bulk write made rides back
# the same way (reset per request, so a path that writes nothing reports 0).
detect_updates_override: ContextVar[bool | None] = ContextVar(
    "detect_updates_override", default=None
)
last_value_updates_linked: ContextVar[int] = ContextVar("last_value_updates_linked", default=0)


def value_updates_enabled(request_value: bool | None = None) -> bool:
    if request_value is not None:
        return bool(request_value)
    ov = detect_updates_override.get()
    if ov is not None:
        return bool(ov)
    from server.settings import settings as _s

    return bool(_s.memory_extract_value_updates)


async def _kept_scope_holders(
    ch: Any, writer: Identity, input: MemoryBulkSetInput, held: Iterable[MemoryRow]
) -> dict[tuple[str, str], PinnedHolder]:
    """The pinned rows that hold the batch's keys in the scopes its entries take from the
    rows they revise (`held`), which no entry's tags name: an entry over a private note keeps
    the note's team (`bulk_rows._carried_tags`), and one that names no scope, or a branch
    nobody named, and repeats the text of a scoped row lands in that row's
    (`bulk_rows._scoped_tags`)."""
    judged = protection_gate.judges()  # an agent's pinning entry asks too
    rows = {r.memory_key: r for r in held}
    kept: set[tuple[str, str]] = set()
    for e in input.entries:
        row = rows.get(e.memory_key)
        if row is None or (e.pinned and not judged):
            continue
        carried = fact_scope.scope_id(carry_state(e.tags, row.tags), input.session_id)
        if carried != fact_scope.scope_id(e.tags, input.session_id):
            kept.add((e.memory_key, carried))
        said = fact_scope.without_fallback(e.tags, row.tags) if e._branch_unknown else e.tags
        states_scope = input._states_scope or fact_scope.is_scoped(said)
        if fact_scope.is_scoped(row.tags) and not states_scope:
            kept.add((e.memory_key, fact_scope.scope_id(row.tags, row.session_id)))
    return await conflict_candidates.pinned_key_holders(
        ch, writer, {key for key, _ in kept}, {scope for _, scope in kept}, others=True
    )


async def _bulk_existing_lookup(ch: Any, input: MemoryBulkSetInput, state: _BulkWriteState) -> None:
    """Phase 1: one batched read of the live rows under this session's keys —
    id, content hash, pin, creation time and the carried columns per key — and one of the
    pinned rows that hold those keys under another identity, into `state`, and whether the rows
    store the evidence class each entry states (`evidence_stored`) and who made its pins
    (`provenance.hold_mark`), read once a pass. Fails closed: without the live rows a batch
    would overwrite a read-only key, unpin a pinned one or write beside it, and announce
    revisions as new writes, so a failed read refuses the batch before anything is written,
    retryably: a coded store error passes as it is (503 `POSTGRES_UNAVAILABLE` or
    `OVERLOADED`, 504 `BACKEND_TIMEOUT`), any other failure is a 503
    `BACKEND_UNAVAILABLE`. A pass after a refused one (`BatchRetry.protected`) reads each
    key under its other name too: one whose place there a memory a person stands behind
    holds (`protection.held_apart`) is skipped as one held here is."""
    import server.memory.store as memory_repo

    writer = Identity(**{field: getattr(input, field) for field in Identity.model_fields})
    judged = protection_gate.judges()
    keys: list[IdentityKey] = [
        (input.org, input.namespace, input.agent, input.user_id, input.session_id, e.memory_key)
        for e in input.entries
    ]
    beside = [other_name(k) for k in keys] if state.retry.protected else []
    try:
        # Full rows (a revision carries every column forward), with sequential
        # consistency: the answer decides skip, pin and version per entry. A deleted head
        # comes in the same read: a write goes above it too.
        reads: list[Any] = await gather_or_cancel(
            memory_repo.memory_rows_by_identity_keys(
                [*keys, *beside],
                ch=ch,
                sequential=True,
                include_tombstoned=True,
            ),
            conflict_candidates.pinned_key_holders(
                ch,
                writer,
                {e.memory_key for e in input.entries if judged or not e.pinned},
                {fact_scope.scope_id(e.tags or (), input.session_id) for e in input.entries},
                others=True,
            ),
        )
        held, state.pinned_holders = reads
        for k in keys if beside else ():
            if protection.held_apart(held.get(k), held.pop(other_name(k), None)):
                state.retry.protected.add(k[5])
        state.pinned_holders |= await _kept_scope_holders(ch, writer, input, held.values())
    except LoomServerError:
        raise  # the store's own code: POSTGRES_UNAVAILABLE, OVERLOADED, BACKEND_TIMEOUT
    except Exception as e:  # refused as BACKEND_UNAVAILABLE, nothing written
        log.warning("bulk_set: live-row lookup failed: %s", error_summary(e))
        op = "memory.append_batch" if state.strict_append else "memory.bulk_set"
        raise BackendUnavailableError(
            f"{op} could not read its keys' live rows; nothing was written"
        ) from e
    rows = {key[5]: r for key, r in held.items() if r.tombstoned_at is None}
    state.existing_rows = rows
    # Every key with no live head is a new one: the batch is refused whole at the org's
    # limit before any value is embedded.
    new_keys = {entry.memory_key for entry in input.entries} - rows.keys()
    await org_quota.refuse(input.org, org_quota.MEMORIES, len(new_keys))
    state.deleted_heads = {key[5]: r for key, r in held.items() if r.tombstoned_at is not None}
    if any(map(is_sweep_tombstone, state.deleted_heads.values())):
        blacklist_guard.read_again()
    state.existing_ids = {k: str(r.memory_id) for k, r in rows.items() if r.memory_id}
    # A head the caller's label scope leaves out restates no value: its key holds "",
    # which no entry's hash equals, so its lock and pin refuse every entry they would
    # refuse a new value.
    label = await label_scope.scope(input.org, [input.namespace])
    state.existing_sha = {
        k: hash_text(r.content_sha256) if label_scope.admits(r, label) else ""
        for k, r in rows.items()
        if r.content_sha256
    }
    state.existing_pinned = {k: bool(r.pinned) for k, r in rows.items()}
    state.existing_created = {k: r.created_at for k, r in rows.items() if r.created_at}
    state.existing_carried = {
        k: {c: getattr(r, c, None) for c in _BULK_CARRIED_COLS} for k, r in rows.items()
    }
    state.states_evidence = await evidence_stored()
    # A stored pin too: a repeat of its text keeps it, as a new one once the row expired.
    if any(entry.pinned for entry in input.entries) or any(state.existing_pinned.values()):
        state.hold_mark = await hold_mark()
    # Asked for a batch that sends no pin too: a repeat of a pinned text keeps its pin.
    if judged and (
        any(map(pin_guard.outranked, state.pinned_holders.values()))
        or any(map(protection.is_protected, rows.values()))
    ):
        state.people_only = bool(await protection_gate.of(input.org, input.namespace, ch=ch))


async def _bulk_suite_holds(ch: Any, input: MemoryBulkSetInput, state: _BulkWriteState) -> None:
    """Phase 1b: the entries a required regression suite holds, read once before any
    row, embedding or fence exists, into `state.checks_held` by key and content hash.
    Each entry is judged as the row it would write (`_bulk_build_rows`: the call's
    identity, active, the value's JSON) against the live rows the lookup read, so its
    hash is the one the commit computes. A read that fails ends the call with 503.
    memory.append_batch is all or nothing and makes no such read: its commit refuses
    the whole call."""
    # A covered batch stores proposals, which the commit's suite check does not hold.
    if state.strict_append or state.review:
        return
    scope = {
        "org": input.org,
        "namespace": input.namespace,
        "agent": input.agent,
        "user_id": input.user_id,
        "session_id": input.session_id,
        "status": "active",
    }
    rows = []
    for entry in input.entries:
        value = json.dumps(entry.value)
        column = json_column(entry.value, value)
        rows.append({**scope, "memory_key": entry.memory_key, "value": value, "value_json": column})
    # A head the caller's label scope leaves out counts as none: an entry that passed for
    # saying what it says would tell the caller its text.
    label = await label_scope.scope(input.org, [input.namespace])
    served = {k: r for k, r in state.existing_rows.items() if label_scope.admits(r, label)}
    # Every entry carries its value, so the hash of a `high` entry is served.
    state.checks_held = {
        (h.memory_key, h.content_sha256): suite_holds.held_entry(h, value_carried=True)
        for h in await suite_holds.held_now(rows, served, ch=ch)
    }


async def _bulk_identity_dupes(
    ch: Any, input: MemoryBulkSetInput, statuses: Sequence[str] = LIVE_STATUSES
) -> IdentityDupes:
    """Phase 2: (content hash, scope key) -> the keepers under this identity (any session,
    any key) whose current version has one of `statuses` (live by default), is not past its
    end (`memory_stage.row_ended`) and holds an entry's exact bytes; a row judged alone (a
    definition, requirement, hypothesis, experiment or proven query) is never a keeper,
    and a keeper holds the bytes under its own scope key (`fact_scope.scope_key`), which
    an entry must share. Empty when the scope is not `identity` or the read failed, which
    is noted (`memory: identity_dedup_unchecked`)."""
    # Identity-scoped exact dedup. The gate above is session-scoped, so the same fact
    # re-observed in a later session, or extracted under a key variant, would land as a new
    # active row (~9% of active rows in real namespaces were exact copies). A key in
    # (org, namespace, agent, user_id) whose current version is live with the same
    # content_sha256 IS the fact: the entry reinforces it instead of duplicating it.
    # content_sha256 carries a bloom-filter index that narrows the keys read. Both lookups
    # feed a write, so they read with sequential consistency: on ClickHouse Cloud a row
    # written a second ago by another replica is not yet visible to a plain read. The keeper
    # may be `conflicted` or `duplicate` (the reader keeps those live): the same bytes under
    # any live status are still the same fact. Fail-open: a lookup error writes the entry
    # normally.
    identity_dupes: IdentityDupes = {}
    from server.settings import settings as _settings_dedup

    _dedup_scope = str(_settings_dedup.memory_bulk_dedup_scope)
    if _dedup_scope == "identity" and input.entries:
        try:
            _shas = sorted({_content_sha256(entry.value) for entry in input.entries})
            params: dict[str, Any] = {
                "org": input.org,
                "agent": input.agent,
                "uid": input.user_id,
                "shas": _shas,
                "live": list(statuses),
            }
            # Under own_session the keeper must be in the caller's session too.
            in_scope = scope_and(request_scope(), params)
            # A row the caller's label scope leaves out is no keeper, as it is no peer of
            # memory.set's conflict check: the entry lands and names no hidden key.
            label = await label_scope.scope(input.org, [input.namespace])
            # The hash filter only narrows the keys: each key's newest version is
            # compared, so a superseded version not yet merged away is never a keeper.
            # The namespace names prune both reads; the label condition judges that
            # newest version.
            identity = (
                "org = {org:String} AND /*key*/"
                " AND agent = {agent:String} AND user_id = {uid:String}" + in_scope
            )
            # Under Postgres a keeper written a moment ago answered at its commit, before
            # ClickHouse held it: the authority's undelivered revisions add it. Read first:
            # one whose delivery cleared since was in ClickHouse before the read below.
            unpublished = (
                await pg_memory.unpublished_keepers(
                    input.org,
                    input.namespace,
                    input.agent,
                    input.user_id,
                    _shas,
                    scope=request_scope(),
                )
                if pg.enabled()
                else []
            )
            sql = f"""
                SELECT namespace, argMax(content_sha256, version) AS head_sha, session_id,
                       memory_key, toString(argMax(memory_id, version)) AS memory_id,
                       argMax(memory_type, version) AS memory_type,
                       argMax(tags, version) AS head_tags/*newest_label*/
                FROM loom.memory
                WHERE {identity}
                  AND (session_id, memory_key) IN (
                      SELECT session_id, memory_key FROM loom.memory
                      WHERE {identity} AND content_sha256 IN {{shas:Array(String)}}
                  )
                GROUP BY namespace, session_id, memory_key
                HAVING head_sha IN {{shas:Array(String)}}
                   AND argMax(tombstoned_at IS NULL, version) = 1
                   AND argMax(status, version) IN {{live:Array(String)}}
                   AND argMax({CURRENT_ROWS}, version) = 1
                   AND /*label*/
                ORDER BY head_sha, memory_key, session_id
                SETTINGS select_sequential_consistency = 1
                """
            # A keeper is a row of the batch's own namespace: the entry is reinforced
            # there, and a readable shadow's row carries labels the entry would not.
            _rows = [
                r
                for r in await ch.query_all(label_scope.fill(sql, label, params), params=params)
                if r["namespace"] == input.namespace
            ]
            if pg.enabled():
                # Every keeper found is checked against its head on the authority; the
                # same keeper wins whichever read found it (ClickHouse's order).
                _rows = await _keepers_on_the_authority(
                    input,
                    sorted(
                        _rows + unpublished,
                        key=lambda r: (hash_text(r["head_sha"]), r["memory_key"], r["session_id"]),
                    ),
                    label,
                    statuses,
                )
            for _r in _rows:
                if judged_alone(_r):
                    continue  # its key is its identity: no other entry folds into it
                scope = fact_scope.scope_key(_r["head_tags"], str(_r["session_id"]))
                identity_dupes.setdefault((hash_text(_r["head_sha"]), scope), []).append(
                    Keeper(str(_r["memory_key"]), str(_r["memory_id"]), tuple(_r["head_tags"]))
                )
        except Exception as e:  # noqa: BLE001 — a dedup read never blocks an ingest
            log.warning("bulk_set identity-dedup lookup failed (non-fatal): %s", error_summary(e))
            # the entries write unchecked, as `conflict_unchecked` does for the conflict check
            degradations.partial("memory", "identity_dedup_unchecked", e)
    return identity_dupes


async def _keepers_on_the_authority(
    input: MemoryBulkSetInput,
    rows: list[dict[str, Any]],
    label: label_scope.LabelScope,
    statuses: Sequence[str] = LIVE_STATUSES,
) -> list[dict[str, Any]]:
    """The keepers found (by ClickHouse, or among the undelivered revisions) whose head
    on the authority still has one of `statuses`, is not past its end, holds those bytes and
    is one the caller's label scope (`label`) admits: an entry is never dropped as a copy of
    a value rewritten, deleted or ended since, which ClickHouse may not hold yet, nor of a
    row the caller cannot read."""
    keys = [
        (
            input.org,
            input.namespace,
            input.agent,
            input.user_id,
            str(r["session_id"]),
            str(r["memory_key"]),
        )
        for r in rows
    ]
    heads = await pg_memory.heads_by_keys(keys)
    return [
        # The authority's id, type and tags.
        r
        | {
            "memory_id": str(h["memory_id"]),
            "memory_type": h["memory_type"],
            "head_tags": list(h.get("tags") or []),
        }
        for k, r in zip(keys, rows, strict=True)
        if (h := heads.get(k)) is not None
        and str(h.get("status") or "active") in statuses
        and not memory_stage.row_ended(h)
        and str(h.get("content_sha256") or "") == hash_text(r["head_sha"])
        and label_scope.admits(h, label)
    ]


async def _bulk_resolve_entities(
    ch: Any, edges: MemoryBulkSetInput, triples: MemoryBulkSetInput
) -> None:
    """The map leg: map the names the landed entries' edges (`edges`) and relation ends
    (`triples`) store that the alias map has never seen, in one namespace-local
    resolution, as a point write maps them beside its edges. An entry the batch refused
    or skipped maps nothing. The rows store the names as written: the map only keeps
    reads current."""
    from server.memory.app.entity_resolution import resolve_entities_for_write

    names = [str(e) for entry in edges.entries for e in (entry.entities or []) if e]
    for entry in triples.entries:
        for rel in list(entry.relations or []):
            if isinstance(rel, (list, tuple)) and len(rel) == 3:
                names.extend([str(rel[0]), str(rel[2])])
    await resolve_entities_for_write(edges.org, edges.namespace, names, ch=ch)


def _bulk_log_skips(state: _BulkWriteState) -> None:
    """Phase 8a, after the verdicts: one log line per kind of entry the batch did not write."""
    if state.skipped_unchanged:
        log.info(
            "bulk_set: re-ingest skip-gate skipped %d unchanged entr%s",
            state.skipped_unchanged,
            "y" if state.skipped_unchanged == 1 else "ies",
        )
    if state.skipped_blacklisted:
        log.warning(
            "bulk_set: Refuse dropped %d blacklisted entr%s",
            len(state.skipped_blacklisted),
            "y" if len(state.skipped_blacklisted) == 1 else "ies",
        )
    if state.skipped_pinned:
        log.warning(
            "bulk_set: skipped %d entr%s targeting pinned key(s): %s",
            len(state.skipped_pinned),
            "y" if len(state.skipped_pinned) == 1 else "ies",
            state.skipped_pinned,
        )
    if state.skipped_protected:
        protection_gate.count_skipped("text", len(state.skipped_protected))
        log.warning(
            "bulk_set: skipped %d entr%s over memories only a person changes: %s",
            len(state.skipped_protected),
            "y" if len(state.skipped_protected) == 1 else "ies",
            state.skipped_protected,
        )
    if state.skipped_locked:
        log.warning(
            "bulk_set: skipped %d entr%s targeting read_only-locked key(s): %s",
            len(state.skipped_locked),
            "y" if len(state.skipped_locked) == 1 else "ies",
            state.skipped_locked,
        )
    if state.skipped_checks_required:
        log.warning(
            "bulk_set: skipped %d entr%s a required regression suite holds, key(s): %s",
            len(state.skipped_checks_required),
            "y" if len(state.skipped_checks_required) == 1 else "ies",
            [held.memory_key for held in state.skipped_checks_required],
        )
    if state.skipped_review_required:
        log.warning(
            "bulk_set: skipped %d entr%s under the namespace's review rule, over key(s) "
            "that hold a fact: %s",
            len(state.skipped_review_required),
            "y" if len(state.skipped_review_required) == 1 else "ies",
            state.skipped_review_required,
        )


async def _bulk_namespace_row(input: MemoryBulkSetInput, state: _BulkWriteState) -> None:
    """The namespace's conflict row, read once when the call has rows to judge (an append
    judges none), before the embed request: under `append_only` that request carries no
    replaced text (`restates.bulk_retired_texts`). Later steps resolve from it, or read
    their own when it is None. Under Postgres it is read from the registry's head."""
    if state.memory_rows and not state.strict_append:
        try:
            state.namespace_row = await conflicts_store.namespace_write_row(
                input.org, input.namespace, ch=get_client()
            )
        except Exception as e:  # noqa: BLE001 — each step reads its own instead
            log.warning("bulk_set: namespace write config read failed: %s", e)


async def _bulk_verdicts(
    input: MemoryBulkSetInput,
    state: _BulkWriteState,
    emb_idx_of: list[int],
    value_vectors: list[list[float]],
    clock: StageClock,
) -> BulkVerdictPlan:
    """Phase 8: the conflict verdicts, folded into the rows before the insert;
    `state.memory_rows` / `state.embedding_rows` become the rows that land."""
    # Conflict surfacing, the same four verdicts memory.set produces. Runs before the insert
    # so a merge or a pinned rejection never lands a row; duplicate / conflicted are stamped
    # on the rows.
    # A batch whose every verdict reads no peer waits for no search.
    if pg.enabled() and any(
        not memory_stage.reads_no_peer(state.memory_rows[i]) for i, *_ in state.pending
    ):
        # Read now, not at capture: commits during the ClickHouse lookups since then
        # widen the gap.
        current = await pg_memory.generation(input.org, input.namespace)
        state.generations = await pg_admission.catch_up(
            input.org, input.namespace, state.generations, current
        )
    verdicts = await _bulk_conflict_verdicts(
        input,
        state.memory_rows,
        state.entry_metas,
        state.pending,
        value_vectors,
        cap=state.conflict_check_cap,
        floors=state.floors,
        ns_row=state.namespace_row,
    )
    for v in verdicts.values():
        state.peer_ids |= v.read_ids
    plan = await _apply_verdicts(input, state, emb_idx_of, verdicts)
    clock.mark("verdicts")
    state.key_of = {
        str(r.get("memory_id") or ""): str(r.get("memory_key") or "") for r in state.memory_rows
    }
    return plan


async def _judge_again(
    input: MemoryBulkSetInput, state: _BulkWriteState, step: _Step, meta: tuple[Any, ...]
) -> ConflictResult | None:
    """The verdict of a row the replay moved to another scope, on that scope's peers; None
    when the check failed, and the row writes unchecked. `meta` is the row's item of
    `state.entry_metas`; its tags name the scope the row left, so the row's own are used."""
    entry, serialized, _tags, entities, expires_at = meta
    embedding = cast(dict[str, Any], step.embedding)  # a row with a verdict has a vector
    verdicts = await _bulk_conflict_verdicts(
        input,
        [step.row],
        [(entry, serialized, step.row["tags"], entities, expires_at)],
        [(0,)],
        [embedding["embedding"]],
        cap=1,
        floors=state.floors,
        ns_row=state.namespace_row,
    )
    for v in verdicts.values():
        state.peer_ids |= v.read_ids
    return verdicts.get(0)


async def _apply_verdicts(
    input: MemoryBulkSetInput,
    state: _BulkWriteState,
    emb_idx_of: list[int],
    verdicts: dict[int, ConflictResult],
) -> BulkVerdictPlan:
    """Replay the batch now that the verdicts are known (a row a pin or a lock refuses over
    what its key holds by then, or one its key already holds, is dropped), fold the verdicts
    into the rows that land or that a verdict keeps out, then write every entry's result."""
    built = [s for s in state.steps if s.repeats is None]  # one per row, in row order
    for i, step in enumerate(built):
        step.verdict = verdicts.get(i)
    for pos, i in enumerate(emb_idx_of):
        built[i].embedding = state.embedding_rows[pos]
    position = {step: i for i, step in enumerate(built)}
    await settle_steps(
        state, lambda step: _judge_again(input, state, step, state.entry_metas[position[step]])
    )
    # In built-row order, so a repeat that lands an earlier row's copy takes that row's
    # place in `plan.memory_rows`, and the copy keeps that row's version: under
    # `newest_wins` it reads as older than the rows written between the two entries.
    judged = sorted(
        (
            s
            for s in state.steps
            if s.outcome in (StepOutcome.LAND, StepOutcome.RELABEL, StepOutcome.KEPT_OUT)
        ),
        key=lambda s: position[s.repeats or s],
    )
    plan = apply_bulk_verdicts(
        [s.row for s in judged],
        [s.embedding for s in judged if s.embedding is not None],
        [i for i, s in enumerate(judged) if s.embedding is not None],
        [s.result for s in judged],
        # A repeat landing an earlier row has no verdict of its own: it answers clear.
        {i: s.verdict for i, s in enumerate(judged) if s.verdict is not None},
        stale_rows={id(s.row) for s in judged if s.stale},
        landed_rows={
            id(s.row) for s in judged if s.outcome in (StepOutcome.LAND, StepOutcome.RELABEL)
        },
    )
    write_step_results(state, plan)
    if state.review:
        # A substitution a proposal cannot make answers `conflict`, before the insert.
        _answer_refines(state, plan, stamp_proposals(plan), {})
    if state.replaced:
        _mark_replacements(state, plan)
    state.memory_rows = plan.memory_rows
    state.embedding_rows = plan.embedding_rows
    return plan


def _mark_replacements(state: _BulkWriteState, plan: BulkVerdictPlan) -> None:
    """A capture moved to a sibling key names the held rows it replaces in its own
    `conflict_with`, before the insert: a proposal flags no peer until a keep, so no
    write follows. The peers its verdict marked stay in `plan.conflict_marks`, which
    merge with the stored ones. A row the verdict found a `duplicate` gets no mark: the
    held row already holds its fact."""
    for row in plan.memory_rows:
        held = state.replaced.get(str(row["memory_key"]))
        if held and row.get("status") == "proposed":
            stored = [str(p) for p in row.get("conflict_with") or []]
            row["conflict_with"] = list(dict.fromkeys([*stored, *held]))


def _version_of(row: Mapping[str, Any]) -> tuple[str, int]:
    """A batch row's (key, version): what ties a vector row to its memory row, since a
    batch's rows share one writer identity."""
    return str(row.get("memory_key") or ""), int(row.get("version") or 0)


def _disputing_vectors(state: _BulkWriteState) -> list[dict[str, Any]]:
    """The batch's vector rows whose memory row disputes something
    (`memory_stage.disputes_nothing` is false). A vector row holds neither the pin, the
    attestation nor the trace that decides, so its memory row decides."""
    exempt = {_version_of(r) for r in state.memory_rows if memory_stage.disputes_nothing(r)}
    return [r for r in state.embedding_rows if _version_of(r) not in exempt]


async def _bulk_mark_same_key(ch: Any, input: MemoryBulkSetInput, state: _BulkWriteState) -> None:
    """Phase 8b: with the conflict resolver on, a row is owed a judgement when an
    earlier row of the batch of its type sits at the resolver floor (the verdicts
    never compare siblings), or when another session of the same subject holds its
    key live (outside `newest_wins`, which retires the older row itself after the
    insert; `keys_held_elsewhere`). Not under `append_only`, never for a row judged
    alone, whose key is its identity, and never for or against a row that disputes nothing
    (`memory_stage.disputes_nothing`), which is no rule to contradict. Fail-open."""
    from server.memory.app.key_supersession import keys_held_elsewhere
    from server.memory.domain.conflict_resolution import later_close_siblings
    from server.memory.store.conflict_resolver import OWED_MARK
    from server.settings import settings

    if not settings.memory_conflict_resolver_enabled or not state.embedding_rows:
        return
    # The same dicts as `state.embedding_rows`, so a mark lands on the row inserted.
    rows = _disputing_vectors(state)
    try:
        policy = await _batch_policy(ch, input, state)
        if policy == "append_only":
            return
        for i in later_close_siblings(
            [list(r.get("embedding") or []) for r in rows],
            [str(r.get("memory_type") or "") for r in rows],
            float(settings.memory_conflict_resolver_min_similarity),
        ):
            rows[i]["conflict_checked_at"] = OWED_MARK
        if policy == "newest_wins":
            return
        # A row judged alone: its key is its identity, and another session's row of it is
        # not judged.
        judged = [
            r
            for r in state.memory_rows
            if not judged_alone(r) and not memory_stage.disputes_nothing(r)
        ]
        held = await keys_held_elsewhere(
            org=input.org, namespace=input.namespace, memory_rows=judged, ch=ch
        )
    except Exception as e:  # noqa: BLE001 — the rows land unmarked; the write stands
        log.warning("bulk_set: same-key mark skipped (non-fatal): %s", e)
        return
    for row in rows:
        if not judged_alone(row) and str(row.get("memory_key") or "") in held:
            row["conflict_checked_at"] = OWED_MARK


async def _bulk_intra_batch_pairs(
    ch: Any, input: MemoryBulkSetInput, state: _BulkWriteState
) -> list[tuple[str, str]]:
    """Phase 9: under `newest_wins`, stamp the earlier row of each templated
    pair inside the batch as superseded (before the insert); returns the
    (older, newer) id pairs for the triple plane's follow step."""
    # Two statements of one attribute inside the same write ("The capital of Soviet Union is
    # Moscow" and "… is Russellville" in one chunk) would both land active: the verdicts
    # compare a row with the store, not with its batch siblings, and the value-update linker
    # skips same-day pairs. Under `newest_wins` the later row in the batch supersedes the
    # earlier before the insert; the pair also feeds the triple plane's follow step below.
    _intra_pairs: list[tuple[str, str]] = []
    if state.memory_rows:
        try:
            policy = await _batch_policy(ch, input, state)
            if policy == "newest_wins":
                from server.memory.domain.conflicts import (
                    intra_batch_supersessions,
                    stamp_intra_batch_supersessions,
                )

                # Only versions FINAL keeps pair: one the batch replaced says nothing now.
                rows = state.memory_rows
                kept = {id(r) for r in kept_versions(rows).values()}
                _ib = [
                    (i, j)
                    for i, j in intra_batch_supersessions(
                        [str(r.get("value") or "") for r in rows],
                        [str(r["memory_key"]) for r in rows],
                        [str(r.get("memory_type") or "") for r in rows],
                    )
                    if id(rows[i]) in kept
                    and id(rows[j]) in kept
                    # A row that disputes nothing retires no sibling.
                    and not memory_stage.disputes_nothing(rows[j])
                    # Nor is one past its end retired: what it says held until then.
                    and not memory_stage.row_ended(rows[i])
                    # Nor does a row of another scope key.
                    and fact_scope.one_scope(rows[i], rows[j])
                ]
                # An earlier row whose standing is above the later one's, or under whose key
                # a protected memory is stored, is not retired: the pair goes to review once
                # the rows are in.
                later = {
                    j: await row_standing.as_successor(
                        rows[j], org=input.org, namespace=input.namespace, ch=ch
                    )
                    for j in sorted({j for _i, j in _ib})
                }
                state.outranked = [
                    (rows[i], rows[j])
                    for i, j in _ib
                    if holds_protected(state, str(rows[i]["memory_key"]))
                    or standing.outranks(standing.of_row(rows[i]), later[j])
                ]
                held = {(id(a), id(b)) for a, b in state.outranked}
                _ib = [(i, j) for i, j in _ib if (id(rows[i]), id(rows[j])) not in held]
                _intra_pairs = stamp_intra_batch_supersessions(
                    state.memory_rows, state.embedding_rows, _ib, naive_utc_now()
                )
                if _intra_pairs:
                    log.info(
                        "bulk_set: %d templated pair(s) inside the batch; the earlier row of each "
                        "is superseded before the insert",
                        len(_intra_pairs),
                    )
        except Exception as e:  # noqa: BLE001 — the rows still land; the pair goes to review
            log.warning("bulk_set: intra-batch supersession skipped (non-fatal): %s", e)
    return _intra_pairs


def _settle_results(state: _BulkWriteState, plan: BulkVerdictPlan) -> None:
    """Bring each result and the plan's lists in line with the marks that landed: a
    key left without a conflict mark or refine answers `clear`."""
    key_of = state.key_of
    still_marked = {key_of.get(n, "") for n, _p in plan.conflict_marks}
    still_refined = {key_of.get(r[0], "") for r in plan.refines}
    unmarked = {k for k in plan.conflicted if k not in still_marked}
    unrefined = {k for k in plan.refined if k not in still_refined}
    plan.conflicted = [k for k in plan.conflicted if k not in unmarked]
    plan.refined = [k for k in plan.refined if k not in unrefined]
    for res in state.results:
        cleared = (res.conflict_verdict == "conflict" and res.memory_key in unmarked) or (
            res.conflict_verdict == "refines" and res.memory_key in unrefined
        )
        if cleared:
            res.conflict_verdict = "clear"
            res.next = set_next_hint(res.conflict_verdict, res.peers)


def _answer_refines(
    state: _BulkWriteState,
    plan: BulkVerdictPlan,
    held: dict[str, list[Any]],
    restore: dict[str, list[str]],
) -> None:
    """The `refines` entries as they landed. `restore`: key -> the memory.restore call of
    each peer its row retired, named in `next`. The entries of `held` (key -> the peers
    left live) answer `conflict` with those peers: each was left live and flagged beside
    the entry's row, as `memory.set` answers, or, under the review rule, recorded on the
    proposal alone. The `conflicted` list names the key once the flag landed
    (`state.flagged`), or under the review rule from its conflict mark
    (`stamp_proposals`)."""
    plan.refined = [k for k in plan.refined if k not in held]
    for res in state.results:
        if res.conflict_verdict != "refines":
            continue
        if left := held.get(res.memory_key):
            res.conflict_verdict = "conflict"
            res.peers = set_peers(ConflictResult(verdict="conflict", peers=left))
        res.next = set_next_hint(
            res.conflict_verdict, res.peers, restore=restore.get(res.memory_key, ())
        )


async def _bulk_insert(ch: Any, state: _BulkWriteState) -> None:
    """Phase 10: the two core writes, the memory rows and their embedding rows. Under
    Postgres the batch is committed and published by the publication lanes, then
    announced. On ClickHouse the memory rows precede the embeddings, and once the
    memory rows are in the batch is announced even when the embedding insert or the tail
    after it fails: a retry of the same values writes nothing and would announce
    nothing."""

    if state.strict_append:
        _require_append_authority()
    if not state.strict_append and state.memory_rows and not pg.enabled():
        # Under Postgres the commit orders the batch after a delete (`write_fence`).
        first = state.memory_rows[0]
        lifted = await lift_before_insert(
            first["org"],
            first["namespace"],
            state.memory_rows,
            state.embedding_rows,
            read=state.existing_rows,
            ch=ch,
        )
        for res in state.results:
            res.version = lifted.get((res.memory_key, res.version), res.version)

    retire = _vectors_to_retire(state)
    commit_pg = (state.strict_append or pg.enabled()) and bool(state.memory_rows)
    # An earlier searchable entry can merge with a recent peer even when a
    # later entry leaves its key unsearchable. Check it against the gap.
    entries = await _reach_of(state) if commit_pg else []
    # A key whose winning row is unembedded keeps no vector, not even one of this batch.
    state.embedding_rows = [
        r for r in state.embedding_rows if str(r.get("memory_key")) not in retire
    ]
    async with fenced_once_committed(
        lambda: _high_winners(state),
        op="memory.append_batch" if state.strict_append else "memory.bulk_set",
        ch=ch,
    ) as answer:
        committed = await _commit_batch(state, retire, entries) if commit_pg else None
        if committed is not None:
            answer.mark_committed()
        await _land_batch(ch, state, committed, retire)


async def _land_batch(
    ch: Any,
    state: _BulkWriteState,
    committed: pg_memory.Committed | None,
    retire: dict[str, tuple[Any, int]],
) -> None:
    """The batch's rows published (or, on ClickHouse, inserted, lifted above a delete
    that landed meanwhile and their old vectors retired), and the batch announced."""
    import server.memory.store as memory_repo
    from server.observability.otel import traced

    if committed is not None:
        try:
            try:
                # Waits for its publication: what follows (its projections, the
                # overtaken-edge check) reads its rows in ClickHouse.
                with traced("pg.publish", wait=True):
                    await pg_publish.publish(committed)
            except pg_lease.PublicationPending as e:
                # Committed: the batch's follow-ups still run, and the caller is told
                # last (`_bulk_set_once`).
                state.unpublished = e
        finally:  # committed: a failed follow-up must not also skip the announcement
            await _fence_and_announce(state, ch=ch)
        return
    sent = False
    inserted = False

    def mark_sent() -> None:
        nonlocal sent
        sent = True

    def mark_inserted() -> None:
        nonlocal inserted
        inserted = True

    try:
        await _insert_batch(state, ch, on_send=mark_sent, on_inserted=mark_inserted)
        if state.memory_rows:
            # A memory.delete_version, or a copy of the live row a key's rows replace,
            # that landed after the fence read: the rows go above it.
            first = state.memory_rows[0]
            lifted = await lift_after_insert(
                first["org"],
                first["namespace"],
                state.memory_rows,
                state.embedding_rows,
                read=state.existing_rows,
                ch=ch,
            )
            if lifted:
                for res in state.results:
                    res.version = lifted.get((res.memory_key, res.version), res.version)
                retire = _vectors_to_retire(state)
        after_write.index_late_rows(state.embedding_rows, ch=ch)
        await memory_repo.retire_vectors_for_keys(list(retire.values()), ch=ch)
    finally:  # the rows are in: a failed lift or retire must not also skip the fence
        if inserted:
            await finish_followups(
                _fence_and_announce(state, ch=ch), name="memory.bulk_set.followups"
            )
        elif sent and (fences := _high_winners(state)):
            await fence_high(fences, ch=ch)


async def _insert_batch(
    state: _BulkWriteState,
    ch: Any,
    *,
    on_send: Callable[[], None] | None = None,
    on_inserted: Callable[[], None] | None = None,
) -> None:
    """On the ClickHouse authority: the batch's memory rows and embedding rows, written
    in that order. The caller announces acknowledged rows even if an insert raises."""
    import server.memory.store as memory_repo

    read_heads = {
        identity_key(row): state.existing_rows.get(key) or state.deleted_heads.get(key)
        for row in state.memory_rows
        for key in [str(row["memory_key"])]
    }
    await memory_repo.insert_memory_versions(
        state.memory_rows,
        ch=ch,
        read_heads=read_heads,
        starts_over=True,
        on_send=on_send,
        on_inserted=on_inserted,
    )
    await memory_repo.insert_embedding_rows(state.embedding_rows, ch=ch)


async def _fence_and_announce(state: _BulkWriteState, *, ch: Any) -> None:
    """The batch announced, whatever failed before; on ClickHouse its 'high' rows fenced
    first (under Postgres `fenced_once_committed` fences them)."""
    try:
        if not pg.enabled() and (fences := _high_winners(state)):
            await fence_high(fences, ch=ch)
    finally:
        await _bulk_announce(state)


def _raise_unpublished(state: _BulkWriteState, cause: BaseException) -> None:
    """A committed batch's PublicationPending, raised over a follow-up that failed after
    the commit: the caller is told the batch committed."""
    if state.unpublished is not None:
        raise state.unpublished from cause


async def _commit_batch(
    state: _BulkWriteState,
    retire: dict[str, tuple[Any, int]],
    entries: list[pg_admission.BatchEntry],
) -> pg_memory.Committed:
    """The batch's commit to the Postgres authority: its verdicts' generations and every
    key's head as the batch read it are checked again inside (AdmissionMoved, HeadMoved,
    `_batch_recheck`); a row owes ClickHouse its search document only when the batch
    built one at its own version (an earlier row of a key written twice owes none unless
    it was embedded too).

    `retire`: keys whose replaced vectors the locked head cannot show (a winner left
    without its type's vector, a key the batch embedded earlier, a failed lookup); they
    owe OLD_VECTORS. The commit adds any row over an embedded head itself."""

    if state.strict_append:
        _require_append_authority()
    # The publication clears a revision's search document only for the version it was
    # built from, so only that version owes one.
    embedded = {(identity_key(r), int(r["version"])) for r in state.embedding_rows}
    targets = [
        pg_memory.MEMORY_ROW
        | pg_memory.AUDIT_ROW
        | (pg_memory.SEARCH_DOC if (identity_key(r), int(r["version"])) in embedded else 0)
        | (pg_memory.OLD_VECTORS if _owes_retirement(r, retire) else 0)
        for r in state.memory_rows
    ]
    recheck = _fresh_append_head if state.strict_append else _batch_recheck(state)
    first = state.memory_rows[0]
    writer = str(first["user_id"])
    if not entries:
        # No verdict to keep: only the heads and the policy the guards ran under, so a
        # batch of unsearchable rows, or only rows whose verdict reads no peer
        # (`memory_stage.reads_no_peer`), never waits on search.
        generations = pg_memory.policy_part(state.generations, first["org"])
        admission = Admission(generations=generations, recheck=recheck)
    else:
        admission = Admission(
            generations=dict(state.generations),
            recheck=recheck,
            gap_check=pg_admission.batch_gap_check(
                entries, peer_ids=state.peer_ids, user_id=writer
            ),
        )
    deadline = state.retry.start()
    while True:
        try:
            committed = await pg_publish.commit(
                state.memory_rows,
                targets=targets,
                admission=admission,
                idempotent=True,
                documents=state.embedding_rows,
            )
            break
        except AdmissionMoved as moved:
            if state.retry.passed() or isinstance(moved, PeerErased):
                raise  # out of rounds, or a linked peer erased: back to the verdicts
            pg_admission.restart_on_policy(moved.generations)
            # Not cleared on this process's vectors: measure the gap on ClickHouse's.
            clear = await pg_admission.gap_is_clear(
                captured=admission.generations,
                moved=moved.generations,
                org=first["org"],
                namespace=first["namespace"],
                entries=entries,
                peer_ids=state.peer_ids,
                user_id=writer,
                deadline=deadline,
            )
            if clear is None:
                raise
            admission.generations = clear
    for r in state.embedding_rows:
        pg_admission.remember(identity_key(r), int(r["version"]), list(r["embedding"]))
    return committed


async def _reach_of(state: _BulkWriteState) -> list[pg_admission.BatchEntry]:
    """Each embedded entry's (type, key, vector, how far its conflict check reaches,
    scope key), the reach the verdict phase read for its type, else read here; none for
    a row whose verdict reads no peer (`memory_stage.reads_no_peer`)."""
    from server.memory.app.conflicts import resolve_conflict_floor

    out = []
    for r in state.embedding_rows:
        if memory_stage.reads_no_peer(r):
            continue
        mt = str(r["memory_type"])
        if mt not in state.floors:
            state.floors[mt] = await resolve_conflict_floor(
                str(r["org"]), str(r["namespace"]), mt, ns_row=state.namespace_row
            )
        out.append(
            pg_admission.BatchEntry(
                memory_type=mt,
                memory_key=str(r["memory_key"]),
                vector=list(r["embedding"]),
                reach=state.floors[mt][1],
                scope=fact_scope.scope_key(r["tags"], str(r["session_id"])),
            )
        )
    return out


async def _drop_undeclared_of_rows_made_high(
    input: MemoryBulkSetInput, state: _BulkWriteState
) -> None:
    """Each key the batch wrote 'high' over a row it already held: what its text gave the
    graph goes, after the response; the edges of the entities its row names stay."""
    versions: dict[str, int] = {}
    for key, row in kept_versions(state.memory_rows).items():
        if str(row.get("sensitivity") or "") != "high" or key not in state.existing_rows:
            continue
        declared = declared_entities(row.get("entities"))
        if owes_undeclared_drop(state.existing_rows[key], declared):
            versions[str(row["memory_id"])] = int(row["version"])
    # One intent and one drop for the whole batch: a row each would cost a committed
    # insert per row before the response.
    await drop_undeclared_edges_beside(input, versions, op="memory.bulk_set")


def _high_winners(state: _BulkWriteState) -> list[tuple[Any, int]]:
    """(identity key, version) of each key whose winning row is 'high': the fence an
    older write's late vector lands under."""
    return [
        (identity_key(r), int(r["version"]))
        for r in kept_versions(state.memory_rows).values()
        if str(r.get("sensitivity") or "") == "high"
    ]


def _owes_retirement(r: dict[str, Any], retire: dict[str, tuple[Any, int]]) -> bool:
    """Whether row `r` is the winner `_vectors_to_retire` retires its key's vectors under."""
    return retire.get(str(r["memory_key"])) == (identity_key(r), int(r["version"]))


def _vectors_to_retire(state: _BulkWriteState) -> dict[str, tuple[Any, int]]:
    """memory_key -> (identity key, version) of each key whose winning row (the
    highest version in the batch) lands unembedded and may have a live vector: the
    batch embedded an earlier entry of it, or the replaced version was embedded. A row the
    replay left without the vector its level takes lands unembedded too."""
    winners = kept_versions(state.memory_rows)
    batch_embedded = {str(r.get("memory_key")) for r in state.embedding_rows}
    # an earlier entry's vector is not the winner's: match the row by its version
    batch_vectors = {(str(r.get("memory_key")), int(r["version"])) for r in state.embedding_rows}
    out: dict[str, tuple[Any, int]] = {}
    for key, r in winners.items():
        vectorless = key in state.vectorless_keys and (key, int(r["version"])) not in batch_vectors
        if not vectorless and is_embedded(
            str(r.get("memory_type")), str(r.get("sensitivity") or "")
        ):
            continue
        prev = state.existing_rows.get(key)
        prev_embedded = prev is not None and is_embedded(prev.memory_type, prev.sensitivity)
        if key in batch_embedded or prev_embedded:
            out[key] = (identity_key(r), int(r["version"]))
    return out


async def _bulk_post_insert_links(
    ch: Any,
    input: MemoryBulkSetInput,
    state: _BulkWriteState,
    same_key_pairs: list[Follow],
) -> list[Any]:
    """Phase 11, after the insert so the new ids exist: same-key supersession (its pairs
    into `same_key_pairs`), then value-update linking; returns the value-update links
    the triple plane follows."""
    # Same-key supersession: under `newest_wins` the rows just written retire every older
    # live row sharing their key, from any session. After the insert so the new ids are
    # visible; fail-open.
    if state.memory_rows:
        from server.memory.app.key_supersession import supersede_same_key_rows

        await supersede_same_key_rows(
            org=input.org,
            namespace=input.namespace,
            new_rows=state.memory_rows,
            ch=ch,
            follows=same_key_pairs,
            policy=_row_policy(state.namespace_row),
            agent=input.agent,
            flagged=state.flagged,
        )

    # Value-update supersession (memory.app.value_updates). Runs after the
    # insert so the new row's id exists for the cross-link; fail-open; off by
    # default.
    _n_value_links = 0
    _value_links: list[Any] = []
    _live_rows = _value_update_rows(state.memory_rows)
    if _live_rows and value_updates_enabled(input.detect_updates):
        try:
            from server.memory.app.value_updates import link_value_updates
            from server.settings import settings

            _report = await link_value_updates(
                org=input.org,
                namespace=input.namespace,
                rows=_live_rows,
                agent=input.agent,
                embeddings_by_key={
                    str(e.get("memory_key") or ""): list(e.get("embedding") or [])
                    for e in state.embedding_rows
                },
                min_cosine=float(settings.memory_extract_value_updates_min_cosine),
                ch=ch,
            )
            _n_value_links = len(_report.links)
            _value_links = list(_report.follow_links)
        except Exception as e:  # noqa: BLE001 — never block an ingest
            log.warning("bulk_set: value-update linking failed (non-fatal): %s", e)
    last_value_updates_linked.set(_n_value_links)
    return _value_links


def _value_update_rows(memory_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows value-update linking may retire older neighbours behind: only those this
    batch actually wrote and left live (a row that landed superseded must not retire
    anything behind itself), and not a scoped row nor one that disputes nothing
    (`memory_stage.disputes_nothing`)."""
    return [
        r
        for r in kept_versions(memory_rows).values()
        if str(r.get("status") or "") != "superseded"
        and not memory_stage.disputes_nothing(r)
        and not fact_scope.is_scoped(r.get("tags") or ())
    ]


async def _record_intra_batch_retirements(
    input: MemoryBulkSetInput, state: _BulkWriteState, pairs: list[tuple[str, str]]
) -> None:
    """After the insert: one `memory.auto_supersede` row for the earlier rows of the
    batch's templated pairs, which `newest_wins` landed superseded."""
    if not pairs:
        return
    from server.memory.app.auto_resolution import (
        NEWEST_WINS_CONTRADICTION,
        record_or_owe,
    )

    # A key sent twice is two versions of one row, under one id: only a kept
    # version that landed superseded retired its row.
    kept = kept_versions(state.memory_rows)
    # The kept version names the row it retired behind: one id can be the older row of
    # two pairs.
    older = {o for o, _n in pairs}
    retired = [
        {**r, "superseded_by_key": state.key_of.get(str(r.get("superseded_by") or ""))}
        for r in kept.values()
        if str(r.get("memory_id") or "") in older and r.get("status") == "superseded"
    ]
    await record_or_owe(
        org=input.org,
        namespace=input.namespace,
        retired=retired,
        reason=NEWEST_WINS_CONTRADICTION,
        agent=input.agent,
    )


def _answer_retired(input: MemoryBulkSetInput, state: _BulkWriteState) -> None:
    """The entry whose row a later entry of the batch retired says so in `next`, after what
    its verdict against the stored rows said there: it can have retired one itself."""
    retired_by = {
        (str(r["memory_id"]), int(r["version"])): state.key_of.get(str(r["superseded_by"]), "")
        for r in state.memory_rows
        if r.get("status") == "superseded"
    }
    for res in state.results:
        if successor := retired_by.get((res.memory_id, res.version)):
            undo = retired_next_hint(successor, restore_call(input, res.memory_key, input))
            res.next = " ".join(filter(None, [res.next, undo]))


async def _refuse_intra_batch_outranked(input: MemoryBulkSetInput, state: _BulkWriteState) -> None:
    """After the insert: the batch's templated pairs whose earlier row outranks the
    later one are flagged for review and recorded; neither row was retired."""
    if not state.outranked:
        return
    from server.memory.app.auto_resolution import (
        NEWEST_WINS_CONTRADICTION,
        kept_entry,
        refuse_outranked,
    )

    kept = [
        kept_entry(
            older,
            successor=str(newer.get("memory_id") or ""),
            successor_key=str(newer.get("memory_key") or ""),
        )
        for older, newer in state.outranked
    ]
    state.flagged |= await refuse_outranked(
        org=input.org, namespace=input.namespace, kept=kept, path=NEWEST_WINS_CONTRADICTION
    )


async def _bulk_settle_verdicts(
    ch: Any, input: MemoryBulkSetInput, state: _BulkWriteState, plan: BulkVerdictPlan
) -> None:
    """Projection leg: settle the verdicts after the insert — refines, peer conflict
    marks, the evidence events of merges, identity duplicates and
    restatements, then the same-key winner repair. Each step fail-open."""
    if plan.refines:
        from server.memory.app.auto_resolution import record_or_owe
        from server.memory.app.conflicts import apply_refines

        # One record per reason for the whole write, not one per verdict.
        refined_out: dict[str, list[dict[str, Any]]] = {}
        held: dict[str, list[Any]] = {}  # key -> its peers left live for their standing
        restore: dict[str, list[str]] = {}
        for new_id, new_key, refined in plan.refines:
            refused: list[str] = []
            replaced: list[Any] = []
            try:
                await apply_refines(
                    org=input.org,
                    namespace=input.namespace,
                    new_memory_id=new_id,
                    new_memory_key=new_key,
                    refined_peers=refined,
                    ch=ch,
                    record_into=refined_out,
                    refused=refused,
                    replaced=replaced,
                    flagged=state.flagged,
                )
            except Exception as e:  # noqa: BLE001 — the write stands
                log.warning("bulk_set: apply_refines failed for %s: %s", new_id, e)
            restore[new_key] = restore_calls(replaced, input)
            if refused:
                held[new_key] = [p for p in refined if str(p.memory_id) in refused]
        _answer_refines(state, plan, held, restore)
        for reason, retired in refined_out.items():
            await record_or_owe(
                org=input.org,
                namespace=input.namespace,
                retired=retired,
                reason=reason,
                agent=input.agent,
            )
    # After the retirements: a row one entry replaced is no side of another's conflict.
    if plan.conflict_marks:
        from server.memory.app.conflicts import mark_peers_conflicted

        clear: set[str] = set()
        for new_id, peer_ids in plan.conflict_marks:
            try:
                landed = await mark_peers_conflicted(
                    org=input.org,
                    new_memory_id=new_id,
                    peer_ids=peer_ids,
                    namespace=input.namespace,
                )
            except Exception as e:  # noqa: BLE001 — the rows are in; the link is best-effort
                log.warning("bulk_set: mark_peers_conflicted failed for %s: %s", new_id, e)
            else:
                if landed != "conflict":
                    clear.add(new_id)
        if clear:
            # Nothing was flagged (every peer retired, or the row moved on since the
            # verdict): the row stays active, unflagged, as memory.set leaves it.
            plan.conflict_marks = [(n, p) for n, p in plan.conflict_marks if n not in clear]
            _settle_results(state, plan)
    # A row a refused retirement flagged holds `conflicted`, as memory.set answers it.
    flagged_keys = {state.key_of.get(i, "") for i in state.flagged} - {""}
    plan.conflicted += sorted(flagged_keys - set(plan.conflicted))
    # Merges and identity duplicates reinforce the row that already holds the fact. A
    # restatement is the same fact said again under the same key: the usage fold turns the
    # evidence event into memory_embeddings.reinforcement_count, the search-side boost; the
    # row itself is not rewritten or re-embedded.
    if state.reinforce:
        merged, duplicated, restated = await _evidence_due(
            ch, input, plan.reinforce_ids, state.identity_dup_ids, state.restated_ids
        )
        await _record_evidence(input, merged, "auto_reinforce bump")
        await _record_evidence(input, duplicated, "identity-dedup reinforcement")
        await _record_evidence(input, restated, "restatement reinforcement")


async def _evidence_due(
    ch: Any, input: MemoryBulkSetInput, *id_lists: list[str]
) -> list[list[str]]:
    """The ids of each list that take an `evidence` event: every one as listed, unless
    the batch is an OKF import's (every entry's trace is one, `is_okf_trace`). An import
    sends its bundle again on every run, so it reinforces a row once: each id once
    across the lists, and none that already holds such an event of the batch's agent. A
    batch with nothing to record, or that is not an import's, sends no statement."""
    if not any(id_lists) or not all(is_okf_trace(e.source_trace) for e in input.entries):
        return list(id_lists)
    from server.memory.store.usage import evidence_recorded_by

    wanted = [i for ids in id_lists for i in ids]
    try:
        seen = await evidence_recorded_by(input.org, input.namespace, wanted, input.agent, ch=ch)
    except Exception as e:  # noqa: BLE001 — a usage bump; the write stands
        # Unread, an import records none: recording would add one event on every run.
        log.warning("bulk_set: evidence read failed, none recorded (non-fatal): %s", e)
        return [[] for _ in id_lists]
    due: list[list[str]] = []
    for ids in id_lists:
        fresh = [i for i in dict.fromkeys(ids) if i not in seen]
        seen.update(fresh)
        due.append(fresh)
    return due


async def _record_evidence(input: MemoryBulkSetInput, memory_ids: list[str], what: str) -> None:
    """One `evidence` usage event per id, each fail-open."""
    from server.memory.store.usage import record_usage_event

    for memory_id in memory_ids:
        try:
            await record_usage_event(
                memory_id=memory_id,
                org=input.org,
                namespace=input.namespace,
                event_type="evidence",
                event_count=1,
                agent=input.agent,
            )
        except Exception as e:  # noqa: BLE001 — a usage bump; the write stands
            log.warning("bulk_set: %s failed (non-fatal): %s", what, e)


async def _bulk_settle_then_audit(
    ch: Any, input: MemoryBulkSetInput, state: _BulkWriteState, plan: BulkVerdictPlan
) -> None:
    """Settle the verdicts, then write the audit row: a conflict whose mark did not land
    is clear in the response, and the audit counts what the response says."""
    try:
        await _bulk_settle_verdicts(ch, input, state, plan)
    finally:
        await _bulk_audit(input, state, plan)


async def _bulk_audit(
    input: MemoryBulkSetInput, state: _BulkWriteState, plan: BulkVerdictPlan
) -> None:
    """Projection leg: the write's one hash-only audit row."""
    # Every write lands in the hash-chained audit log as hashes, not text: what was written,
    # by whom, with which verdict.
    try:
        if state.strict_append:
            await _audit_bulk_write(input, state.memory_rows, plan, operation="memory.append_batch")
        else:
            await _audit_bulk_write(input, state.memory_rows, plan)
    except Exception as e:  # noqa: BLE001 — the ledger row is best-effort
        log.warning("bulk_set: audit row failed (non-fatal): %s", e)


def _bulk_record_write_metrics(state: _BulkWriteState) -> None:
    """Phase 12: one `loom.memory.writes` tick per entry outcome."""
    # Count the write outcomes for this path too: this bulk/extract path inserts into
    # loom.memory directly and skips blacklisted/pinned entries with a log line rather than
    # raising, so without these ticks writes through memory.set_from_messages or the observe
    # worker would read as no traffic on the panel that answers whether anything new is
    # going in.
    try:
        from server.observability.metrics import record_memory_write

        # `skipped_unchanged` is a byte-identical restatement, the same shape `merged` means
        # on the point-write path, so use the same outcome rather than inventing a second name.
        for outcome, count in (
            ("created", state.n_created),
            ("updated", state.n_updated),
            ("blacklisted", len(state.skipped_blacklisted)),
            (
                "rejected",
                len(state.skipped_pinned)
                + len(state.skipped_locked)
                + len(state.skipped_review_required),
            ),
            ("protected", len(state.skipped_protected)),
            # NOT the point path's `merged` (a canonical-form conflict merge).
            # This is a byte-identical restatement, so it gets its own label
            # rather than being indistinguishable in the same series.
            ("unchanged", state.skipped_unchanged),
            # The same bytes live under this identity already.
            ("deduplicated", len(state.identity_duplicates)),
        ):
            for _ in range(count):
                record_memory_write(outcome=outcome)
    except Exception:  # noqa: BLE001 — telemetry must not fail an ingest
        pass


def _projected(
    input: MemoryBulkSetInput, state: _BulkWriteState, *, declared_high: bool = False
) -> tuple[MemoryBulkSetInput, list[Any]]:
    """The entries and results the graph projections see: only entries that wrote a
    live row that may hold graph facts. An entry that wrote nothing (refused, pinned,
    locked, a byte-identical restatement, an identity duplicate, a merge, a pinned
    reject), whose row carries a label or removals (`graph_holders.derives_graph`: no
    graph read applies them), or whose row is 'high' projects nothing, and so records
    nothing for a replay; a re-ingest of a fact already stored no longer re-counts its
    edges. `declared_high` (the edges leg): a 'high' entry stays with only the entities
    its writer declared and no facet nodes, as memory.set projects a high row."""
    # A row is its id and version: two entries of one key share the id.
    rows = {(str(r["memory_id"]), int(r["version"])): r for r in state.memory_rows}
    kept = []
    for entry, res in zip(input.entries, state.results, strict=True):
        row = rows.get((res.memory_id, res.version), {})
        if not res.version or not derives_graph(row):
            continue
        if row.get("sensitivity") != "high":
            kept.append((entry, res))
        elif declared_high:
            declared = {
                "entities": declared_entities(entry.entities),
                "topics": [],
                "files": [],
                "concepts": [],
            }
            kept.append((entry.model_copy(update=declared), res))
    return (
        input.model_copy(update={"entries": [e for e, _r in kept]}),
        [r for _e, r in kept],
    )


async def _bulk_run_projections(
    ch: Any,
    input: MemoryBulkSetInput,
    state: _BulkWriteState,
    plan: BulkVerdictPlan,
    embedder: Any,
    entity_embeddings: dict[str, list[float]],
) -> None:
    """Phase 13: the post-insert legs — settle verdicts, the audit row and the
    graph projections — gathered."""
    # An entry whose key landed superseded writes no current graph facts; the input and
    # its results are filtered together (the writers zip them), and so is the replay.
    p_input, p_results = _projected(input, state)
    # The edges leg also sees the high rows, with their declared entities only.
    e_input, e_results = _projected(input, state, declared_high=True)
    await _drop_undeclared_of_rows_made_high(input, state)

    # Graph/entity projections (entity_vectors / edges / triples / derived).
    # Each leg is fail-open + records a replayable projection_failure.
    def _projection(name: str, write: Any) -> Any:
        async def _run() -> None:
            try:
                await write()
            except Exception as e:  # noqa: BLE001 — a projection; the write stands
                log.warning("%s write failed (non-fatal): %s", name, e)
                await record_input_projection_failure(
                    p_input,
                    projection=failed_projection(name, e),
                    error=e,
                    memory_keys=[r.memory_key for r in p_results],
                    payload=bulk_projection_payload(p_input, p_results, error=e),
                    source_operation="memory.bulk_set",
                    source_resource_id=bulk_source_resource_id(input),
                )

        return _run

    # The settlement of verdicts (peer conflict marks, reinforcement events) then the audit
    # row, and the graph projections, all read this batch's result and write different
    # tables; none reads another's output, so they are awaited together, each
    # with its own fail-open handler. Still awaited before the response: rrf search routes
    # across the entity/graph/temporal planes and may query immediately after ingest, so
    # backgrounding would starve those planes.
    _legs = [
        lambda: _bulk_settle_then_audit(ch, input, state, plan),
        _projection(
            "entity_vectors",
            lambda: write_entity_vectors(
                p_input,
                p_results,
                embedder,
                ch=ch,
                entity_embeddings=entity_embeddings,
            ),
        ),
        # Recorded without the high entries, as memory.set records nothing for a high
        # row's edges: a failure payload never holds a high value, so a failed declared
        # edge of a high row is not replayed.
        _projection(
            "entity_edges",
            lambda: write_entity_edges(e_input, e_results, ch=ch),
        ),
        _projection(
            "entity_triples",
            lambda: write_entity_triples(p_input, p_results, ch=ch),
        ),
        _projection(
            "derived_facts",
            lambda: write_derived_facts(p_input, p_results, ch=ch),
        ),
        lambda: _bulk_resolve_entities(ch, e_input, p_input),
    ]
    if any(e._types is not None for e in input.entries):
        _legs.append(lambda: _write_types(ch, input, state))
    await asyncio.gather(*(leg() for leg in _legs))
    # A revised value drops the walks remembered before it, as memory.set does.
    for row in state.memory_rows:
        previous = state.existing_rows.get(str(row["memory_key"]))
        if previous is not None:
            graph_write_marks.note_revision(previous, row, str(row["content_sha256"]))
    # A row revised in place keeps its id: what it held before is judged against its
    # new value, once its new links are in ('high' and judged-superseded included: it
    # now holds none). A brand-new row held nothing, unless this batch wrote it twice.
    written = Counter(r.memory_id for r in state.results if r.version)
    existed = set(state.existing_ids.values())
    revised = [m for m, n in written.items() if m in existed or n > 1]
    if revised:
        # The versions of high rows: their edge closes are recorded without content.
        high = {
            (str(r["memory_id"]), str(r["content_sha256"]))
            for r in state.memory_rows
            if r.get("sensitivity") == "high"
        }
        await _close_overtaken_edges(e_input, e_results, set(revised), high=high, ch=ch)
        await reconcile_row_facts(p_input, revised, reopen=False, op="memory.bulk_set", ch=ch)


def _mark_stated_facts(input: MemoryBulkSetInput, state: _BulkWriteState) -> None:
    """Mark each result whose row states its facts (`_states_facts`): `_bulk_output`
    answers its notes and `_write_types` types its row. That is a row whose triples the
    batch writes (`_projected`; a proposal's, which count once it is accepted), or the
    stored row an entry that sent `entity_types` restated unchanged, as memory.set types the
    live row it restates. Called once the memory rows are inserted, it counts their
    resolved pairs in `state.types_resolved` before `_write_types` inserts their type rows,
    so a failed type insert keeps the count and is noted instead."""
    _, projected = _projected(input, state)
    for result in projected:
        result._states_facts = True
    for entry, result in zip(input.entries, state.results, strict=True):
        stored = state.existing_rows.get(result.memory_key)
        if (
            not result._states_facts
            and entry.entity_types is not None
            and entry._types is not None
            and result.memory_key in state.unchanged
            and stored is not None
            and states_graph_facts(stored.model_dump())
        ):
            result._states_facts = True
    state.types_resolved = sum(
        len(entry._types or {})
        for entry, result in zip(input.entries, state.results, strict=True)
        if result._states_facts and entry.entity_types is not None
    )


async def _write_types(ch: Any, input: MemoryBulkSetInput, state: _BulkWriteState) -> None:
    """The type rows of each row whose facts an entry states (`_mark_stated_facts`): the
    row it wrote, or the stored row it restated unchanged. No replay record: a failure
    loses that write's votes only, and an entity keeps its type while another live row
    gives it."""
    typed: list[tuple[_BulkSetEntry, str, str]] = []
    for entry, result in zip(input.entries, state.results, strict=True):
        if not result._states_facts:
            continue
        if result.version:  # the row it wrote
            typed.append((entry, result.memory_id, value_sha256(entry)))
        else:  # unchanged: the stored row it restated
            typed.append((entry, *state.unchanged[result.memory_key]))
    try:
        at = to_naive_utc(state.now_utc)  # as the stored typings read back
        await write_entity_types(input, typed, state.existing_rows, typed_at=at, ch=ch)
    except Exception as e:  # noqa: BLE001 — a type only labels an entity; the write stands
        degradations.partial("memory.bulk_set", "entity_types_dropped", e)
        log.warning("entity_types write failed (non-fatal): %s", e)


async def _close_overtaken_edges(
    input: MemoryBulkSetInput,
    results: list[Any],
    revised: set[str],
    *,
    high: set[tuple[str, str]],
    ch: Any,
) -> None:
    """The revised rows' edges end with their value if another write revised it
    again while they were written (`end_overtaken_edges`). An entry with fewer than
    two graph nodes wrote no edge. One read for all of them: a row holds its edges
    while it holds the value, and a 'high' one only while it names every node paired.
    A failed read is recorded for the projection repair, which ends them; `high` (the
    (memory_id, content_sha256) versions of high rows) are recorded without content."""
    paired: dict[tuple[str, str, str], list[str]] = {}
    for entry, res in zip(input.entries, results, strict=True):
        nodes = edge_nodes(entry)
        if res.memory_id in revised and len(nodes) >= 2:
            paired[(res.memory_id, res.memory_key, value_sha256(entry))] = nodes
    if not paired:
        return
    try:
        current = await edge_holders(
            input.org, input.namespace, [(mid, sha) for mid, _, sha in paired], ch=ch
        )
    except Exception as e:  # noqa: BLE001 — recorded; the projection repair ends them
        closes = [
            EdgeClose(memory_id, memory_key, sha, nodes, high=(memory_id, sha) in high)
            for (memory_id, memory_key, sha), nodes in paired.items()
        ]
        await record_edges_closes(input, closes, e, op="memory.bulk_set", ch=ch)
        return
    overtaken = []
    for version, nodes in paired.items():
        memory_id, _, sha = version
        found = current.get((memory_id, sha))
        if found is None:
            overtaken.append(version)
            continue
        sensitivity, entities = found
        if sensitivity == "high" and not set(nodes) <= entities:
            overtaken.append(version)
    if overtaken:
        await end_overtaken_edges(input, sorted(overtaken), op="memory.bulk_set", ch=ch, high=high)


async def _bulk_follow_row_supersessions(
    ch: Any,
    input: MemoryBulkSetInput,
    plan: BulkVerdictPlan,
    value_links: list[Any],
    intra_pairs: list[tuple[str, str]],
    clock: StageClock,
) -> None:
    """Phase 14: the triple plane follows the rows this write retired."""
    # The triple plane follows the rows this write retired. The predecessor's open triples
    # close and the successor triple is written under the predecessor's relation name, after
    # the projections, so a successor the extractor did emit is seen and not repeated.
    # Up to `memory_bulk_follow_max_pairs` pairs are followed in the request; the rest,
    # those whose chain was too long or circular to read, or all of them if the follow
    # fails, are recorded for the projection repair to follow later.
    _pairs: list[tuple[str, str]] = _supersede_pairs(plan)
    _pairs += [(str(ln.older_id), str(ln.newer_id)) for ln in value_links]
    _pairs += intra_pairs
    if _pairs:
        from server.memory.app.triple_follow import follow_row_supersessions
        from server.settings import settings

        cap = settings.memory_bulk_follow_max_pairs
        first, later = _pairs[:cap], _pairs[cap:]
        restated: dict[str, Any] = {}
        try:
            later += (await follow_row_supersessions(input, first, ch=ch)).unfollowed
        except Exception as e:  # noqa: BLE001 — the rows are in; the repair follows them later
            log.warning("bulk_set: triples follow rows failed (recorded for repair): %s", e)
            later = _pairs
            # A fallback's markers whose repair failed: the closes it made.
            restated = restated_repair_payload(e)
        if later:
            await record_input_projection_failure(
                input,
                projection=FOLLOW_ROWS,
                error=f"supersession pairs left for the repair to follow: {len(later)}",
                payload={"pairs": [list(p) for p in later], **restated},
                source_operation="memory.bulk_set",
                source_resource_id=bulk_source_resource_id(input),
            )
    clock.mark("triples_follow_rows")


def _require_append_authority() -> None:
    if not pg.enabled():
        raise ValidationError("memory.append_batch requires the Postgres memory authority")


def _batch_recheck(state: _BulkWriteState) -> Callable[[Any, dict[str, Any] | None], None]:
    """Each key's head at commit against the head the batch read, a deleted head included,
    each row held as memory.set holds it (`pg_memory.write_recheck`). A key the batch
    writes twice is held by both rows."""
    held: dict[Any, list[Callable[[dict[str, Any] | None], None]]] = {}
    for row in state.memory_rows:
        memory_key = str(row["memory_key"])
        read = state.existing_rows.get(memory_key) or state.deleted_heads.get(memory_key)
        restates = state.existing_sha.get(memory_key) == row["content_sha256"]
        held.setdefault(identity_key(row), []).append(write_recheck(read, row, restates=restates))

    def recheck(key: Any, head: dict[str, Any] | None) -> None:
        for check in held[key]:
            check(head)

    return recheck


def _fresh_append_head(_key: Any, head: dict[str, Any] | None) -> None:
    # Checked under the authority's generation and head locks, including deleted heads.
    if head is not None:
        raise ValidationError("memory.append_batch keys must not already exist")


async def handle_memory_append_batch(input: MemoryAppendBatchInput) -> MemoryBulkSetOutput:
    _require_append_authority()
    keys = [entry.memory_key for entry in input.entries]
    if len(set(keys)) != len(keys):
        raise ValidationError("memory.append_batch requires distinct keys")
    batch = MemoryBulkSetInput(
        **input.model_dump(exclude={"entries"}),
        entries=[_BulkSetEntry(**e.model_dump(), memory_type="episodic") for e in input.entries],
        detect_updates=False,
    )
    return await handle_memory_bulk_set(batch, reinforce=False, strict_append=True)


def _require_whole_append(input: MemoryBulkSetInput, state: _BulkWriteState) -> None:
    if not state.strict_append:
        return
    if state.existing_rows or state.deleted_heads:
        raise ValidationError("memory.append_batch keys must not already exist")
    if (
        len(state.memory_rows) != len(input.entries)
        or any(result.version == 0 for result in state.results)
        or state.retyped
        or state.unchecked_keys
    ):
        raise ValidationError("memory.append_batch refused an entry; no items were appended")


async def handle_memory_bulk_set(
    input: MemoryBulkSetInput,
    *,
    dry_run: bool = False,
    conflict_check_cap: int | None = None,
    reinforce: bool = True,
    strict_append: bool = False,
) -> MemoryBulkSetOutput:
    """`_write_batch`, then the namespace's scan-ceiling flag when the batch stored a row,
    as memory.set flags its write. Each entry's ontology notes, and the types its row is
    given (`_BulkSetEntry._types`), are read once a pass has read its keys' stored rows,
    before it writes anything (`_entry_notes`), and the notes answered and counted on its
    result once its row states its facts (`_bulk_output`). A dry run states none, so it
    reads none."""
    if any(e.stage or e.only_for or any(map(is_reserved, e.tags)) for e in input.entries):
        said = [as_said(e, input.session_id) for e in input.entries]
        input = input.model_copy(update={"entries": said})
    out = await _write_batch(
        input,
        dry_run=dry_run,
        conflict_check_cap=conflict_check_cap,
        reinforce=reinforce,
        strict_append=strict_append,
    )
    if not dry_run and any(r.memory_id for r in out.written):
        scan_ceiling.flag_write(input.org, input.namespace)
    return out


async def _entry_notes(
    input: MemoryBulkSetInput, state: _BulkWriteState
) -> Sequence[Sequence[Note]]:
    """Each entry's ontology notes, in order: those an extraction gave every entry with
    its types (`pipeline._fact_notes`), else read from the namespace's vocabulary, which
    also gives each entry that sent `entity_types` the types it stores, judged against the
    entities it names (`_named_entities`)."""
    if all(e._notes is not None for e in input.entries):
        return [e._notes or () for e in input.entries]
    stated = [
        write_notes.Stated(e.relations, e.entity_types, _named_entities(e, state))
        for e in input.entries
    ]
    noted = await write_notes.for_writes(input.org, input.namespace, stated)
    for entry, (_, types) in zip(input.entries, noted, strict=True):
        if entry.entity_types is not None:
            entry._types = types
    return [notes for notes, _ in noted]


def _named_entities(entry: _BulkSetEntry, state: _BulkWriteState) -> Sequence[str]:
    """The entities an entry's `entity_types` are judged against: those it sends, else,
    when it restates the value its key's stored row holds, that row's, which the value
    keeps, as memory.set's (`write._set_read_notes`)."""
    held = state.existing_rows.get(entry.memory_key)
    if (
        entry.entities
        or entry.entity_types is None
        or held is None
        or state.existing_sha.get(entry.memory_key) != value_sha256(entry)
    ):
        return entry.entities
    return public_entities(held.entities)


async def _write_batch(
    input: MemoryBulkSetInput,
    *,
    dry_run: bool,
    conflict_check_cap: int | None,
    reinforce: bool,
    strict_append: bool,
) -> MemoryBulkSetOutput:
    """One CH insert for all rows; one more for embeddings. Versions are
    each unique (nanosecond) to preserve LWW semantics.

    - `dry_run`: return after the verdicts and the commit's refused-value check of the
      rows that would land; no row is inserted.
    - `conflict_check_cap`: overrides `bulk_conflict_check_max_entries`.
    - `reinforce=False`: no `evidence` event for a restatement, merge or identity duplicate.

    Under the Postgres authority the batch's verdicts are checked again at its
    commit; a batch whose scope or keys changed meanwhile starts over, reusing its
    vectors and contexts: until LOOM_PG_ADMISSION_DEADLINE_MS for a moved namespace, at
    most LOOM_PG_ADMISSION_ROUNDS passes for a head or policy that keeps changing. On
    ClickHouse one with a key a blacklist sweep deleted after the pass read it starts over in
    the same number of passes, so every entry is checked against the patterns again. Under
    either authority a commit refused for a protected memory starts over without that key,
    in the same number of passes past the first such refusal."""
    if strict_append:
        _require_append_authority()
    once = functools.partial(
        _bulk_set_once,
        dry_run=dry_run,
        conflict_check_cap=conflict_check_cap,
        reinforce=reinforce,
        strict_append=strict_append,
    )
    from server.settings import settings

    embedder = None if strict_append else ReusedVectors(get_embedder)
    retry = BatchRetry()
    head_moves = 0
    spent = blacklist_guard.regex_work_spent()
    while head_moves < settings.pg_admission_rounds:
        blacklist_guard.rewind_regex_work(spent)
        try:
            with protection.unanswered():
                return await once(input, embedder, retry)
        except protection.MemoryProtectedError as e:
            # Protected since the pass read its head or the rule, or held under the key's
            # other name, which only the pass after a first refusal reads: that one is free.
            head_moves += bool(retry.protected)
            retry.protected.add(str(e.extra["memory_key"]))
        except HeadMoved:
            head_moves += 1
        except AdmissionMoved:
            if retry.passed():
                break
    raise AdmissionContendedError(
        f"writes to {input.namespace!r} kept changing this batch's verdicts"
    )


async def _bulk_set_once(
    input: MemoryBulkSetInput,
    embedder: Any,
    retry: BatchRetry,
    *,
    dry_run: bool,
    conflict_check_cap: int | None,
    reinforce: bool,
    strict_append: bool = False,
) -> MemoryBulkSetOutput:
    ch = get_client()
    # The write names its phases on the response.
    from server.memory.app.search.clock import StageClock

    _bulk_work: dict[str, Any] = {}
    _bulk_clock = StageClock(_bulk_work)
    state = _BulkWriteState(
        retry=retry,
        conflict_check_cap=conflict_check_cap,
        reinforce=reinforce,
        strict_append=strict_append,
        states_scope=input._states_scope,
        extracted=input._extracted,
    )
    if pg.enabled():
        # The verdicts below must see every commit through these generations (`catch_up`, below).
        state.generations, _ = await pg_memory.capture(input.org, input.namespace)
    rules = await _bulk_review(ch, input, state)
    # The commit check of this pass reads the rules no second time.
    with review_policy.known(rules):
        return await _bulk_phases(
            ch, input, state, embedder, _bulk_work, _bulk_clock, dry_run=dry_run
        )


async def _bulk_review(
    ch: Any, input: MemoryBulkSetInput, state: _BulkWriteState
) -> review_policy.ReadRules:
    """Phase 0, once a pass: whether the batch lands as proposals, and the namespace's
    review rule read for it ({} for a batch outside the shared scope or a strict
    append, which is never split). With the rule
    on, or for a capture its writer reviews (`_propose`), `state.review` is set and
    `state.fact_keys` holds the batch's keys that hold an accepted fact. A failed rule
    read refuses the batch with 503.

    A moved head or admission starts the batch over with a new state, so each pass reads
    all of this again: nothing that must happen once belongs here."""
    import server.memory.store as memory_repo

    if input._propose and not state.strict_append:
        # A capture its writer reviews: session-scoped, so the namespace's rule, which
        # covers the namespace-wide scope alone (`review_policy.applies`), is not read.
        state.review = state.capture = True
        state.replaced = dict(input._replaces)
        shas = sorted({_content_sha256(entry.value) for entry in input.entries})
        state.rejected_shas = await capture_review.rejected_before(ch, input, shas)
        state.fact_keys = await memory_repo.keys_holding_facts(
            input.org, input.namespace, [entry.memory_key for entry in input.entries], ch=ch
        )
        return {}
    writer = review_gate.writer()
    covered = review_policy.applies(input.user_id, input.session_id)
    if state.strict_append or not covered:
        return {}
    scope = input.org, input.namespace
    rules = await review_gate.rule_of(ch, *scope)
    if await review_gate.rule_for(*scope, writer, rules[scope]):
        state.review = True
        state.fact_keys = await memory_repo.keys_holding_facts(
            input.org, input.namespace, [entry.memory_key for entry in input.entries], ch=ch
        )
    return rules


async def _bulk_phases(
    ch: Any,
    input: MemoryBulkSetInput,
    state: _BulkWriteState,
    embedder: Any,
    _bulk_work: dict[str, Any],
    _bulk_clock: StageClock,
    *,
    dry_run: bool,
) -> MemoryBulkSetOutput:
    """The phases of a pass once the review rule's outcome is known."""
    strict_append = state.strict_append
    await _bulk_existing_lookup(ch, input, state)
    if not dry_run:  # a dry run states nothing, so it reads no note
        state.notes = await _entry_notes(input, state)
    await _bulk_suite_holds(ch, input, state)

    # A capture its writer reviews also folds into a waiting row of this identity that
    # holds its bytes, as into a live one: two waiting rows of one text would make a
    # decide by key and hash ambiguous. No version is written, so the waiting row keeps
    # its `updated_at`.
    keepers = (*LIVE_STATUSES, "proposed") if state.capture else LIVE_STATUSES
    identity_dupes = {} if strict_append else await _bulk_identity_dupes(ch, input, keepers)

    _bulk_clock.mark("existing_lookup")
    await _bulk_build_rows(input, state, identity_dupes)
    if state.pending:
        # Before the calls it pays for: a vector the coded table cannot take fails the batch.
        await codes_state.refuse_width("memory_embeddings", embedder.dim)

    await _bulk_namespace_row(input, state)
    # The live values the batch revises ride its embed request, for the restate probe.
    retired = [] if dry_run else restates.bulk_retired_texts(state)
    emb_idx_of, value_vectors, entity_embeddings = await _bulk_embed_rows(
        input, state, embedder, _bulk_clock, retired=retired
    )

    # Under Postgres, the peers of every row the captured watermark counts as published,
    # on any replica.
    with sequential_reads() if pg.enabled() else nullcontext():
        plan = await _bulk_verdicts(input, state, emb_idx_of, value_vectors, _bulk_clock)
    _require_whole_append(input, state)
    if dry_run:
        # The rows the insert would send: its commit refuses the batch for one value its
        # writer deleted, which no phase before it reads.
        await refusals.check_rows(ch, state.memory_rows)
        _bulk_clock.finish()
        return _bulk_output(input, state, plan, _bulk_work)
    # After the verdicts: settling the batch moves entries to unchanged or pinned.
    _bulk_log_skips(state)

    _intra_pairs: list[tuple[str, str]] = []
    # A batch of proposals marks and supersedes no row, its own included.
    if not strict_append and not state.review:
        await _bulk_mark_same_key(ch, input, state)
        _intra_pairs = await _bulk_intra_batch_pairs(ch, input, state)

    try:
        await _bulk_insert(ch, state)
    except ChecksRequiredError as e:
        # The call carried every entry's value, so the hash of a `high` entry is its own.
        e.mark_value_carried()
        raise
    _bulk_clock.mark("insert")
    if not strict_append:  # an append states no graph fact
        _mark_stated_facts(input, state)
    try:
        await _bulk_follow_ups(
            ch,
            input,
            state,
            plan,
            embedder,
            entity_embeddings,
            _intra_pairs,
            _bulk_clock,
        )
    except Exception as e:
        _raise_unpublished(state, e)
        raise
    finally:
        # Once per batch the rows are in, whether a follow-up failed or not: a retry
        # finds them as the heads, so no later write hears what they changed of a
        # hypothesis's evidence.
        await kind_status.after_set(
            state.memory_rows,
            [state.existing_rows.get(str(r["memory_key"])) for r in state.memory_rows],
        )
    if state.unpublished is not None:
        raise state.unpublished
    _bulk_clock.finish()
    return _bulk_output(input, state, plan, _bulk_work)


def _bulk_output(
    input: MemoryBulkSetInput, state: _BulkWriteState, plan: BulkVerdictPlan, work: dict[str, Any]
) -> MemoryBulkSetOutput:
    """The response: each entry's result, with its notes once its row states its facts,
    the verdict lists and the write's phase times."""
    advise_branches(state, input.entries)
    _answer_retired(input, state)
    if any(state.notes):
        # One result per entry, in order.
        for result, notes in zip(state.results, state.notes, strict=True):
            if notes and result._states_facts:
                if not result.version:
                    # An unchanged entry wrote no row, so no triple (`_projected`), only
                    # its types: a relation note would say what was not.
                    notes = [n for n in notes if n.kind == "entity_type"]
                result.ontology_notes = write_notes.answered(notes)
    return MemoryBulkSetOutput(
        written=state.results,
        retyped=state.retyped,
        skipped_pinned=state.skipped_pinned,
        skipped_protected=state.skipped_protected,
        skipped_locked=state.skipped_locked,
        # An identity duplicate is a restatement of an existing memory (the point path's
        # `merged` verdict) reached by the hash instead of the cosine check; it is reported
        # under both names.
        merged=[*plan.merged, *[k for k in state.identity_duplicates if k not in plan.merged]],
        rejected_pinned=plan.rejected_pinned,
        duplicates=plan.duplicates,
        conflicted=plan.conflicted,
        unchecked=plan.unchecked,
        identity_duplicates=state.identity_duplicates,
        skipped_blacklisted=state.skipped_blacklisted,
        skipped_checks_required=state.skipped_checks_required,
        skipped_review_required=state.skipped_review_required,
        # A key sent twice is one proposal.
        proposed=list(
            dict.fromkeys(
                str(r["memory_key"]) for r in state.memory_rows if r.get("status") == "proposed"
            )
        ),
        # Proof a server applied `entries[].entity_types`, which one a release behind drops
        # unnamed: absent when no entry sent them.
        types_resolved=(
            state.types_resolved if any(e.entity_types is not None for e in input.entries) else None
        ),
        stage_ms=dict(work.get("stage_ms", {})),
    )


async def _bulk_follow_ups(
    ch: Any,
    input: MemoryBulkSetInput,
    state: _BulkWriteState,
    plan: BulkVerdictPlan,
    embedder: Any,
    entity_embeddings: dict[str, list[float]],
    intra_pairs: list[tuple[str, str]],
    clock: StageClock,
) -> None:
    """What a batch does once its rows are in: retirements, conflict marks and same-key
    supersession, projections, row supersessions, then the restate probe of the values it
    replaced."""
    if state.strict_append:
        # Fresh episodic occurrences have no semantic or graph projections to settle.
        _bulk_record_write_metrics(state)
        await _bulk_audit(input, state, plan)
        return
    if state.review:
        # A batch of proposals changes no row but its own: nothing is retired, superseded
        # or linked, and the triple plane has no retirement to follow.
        last_value_updates_linked.set(0)
        _bulk_record_write_metrics(state)
        await _bulk_run_projections(ch, input, state, plan, embedder, entity_embeddings)
        clock.mark("projections")
        return
    await _record_intra_batch_retirements(input, state, intra_pairs)
    await _refuse_intra_batch_outranked(input, state)

    # A bulk write's retirement intents are left to the repair, which resolves them.
    same_key_follows: list[Follow] = []
    value_links = await _bulk_post_insert_links(ch, input, state, same_key_follows)
    same_key_pairs = [(f.loser, f.winner) for f in same_key_follows]

    clock.mark("value_updates")

    _bulk_record_write_metrics(state)

    await _bulk_run_projections(ch, input, state, plan, embedder, entity_embeddings)
    clock.mark("projections")
    await _bulk_follow_row_supersessions(
        ch,
        input,
        plan,
        value_links,
        intra_pairs + same_key_pairs,
        clock,
    )
    # After the settlement of the batch's verdicts (`_bulk_run_projections`): its peer marks
    # can write the rows a probe flags.
    await restates.flag_bulk(input, state, plan, embedder, clock, same_key_pairs)


async def _bulk_announce(state: _BulkWriteState) -> None:
    """The written rows, to the namespace's webhooks: a key that was live, or
    that an earlier entry of this batch wrote, is revised; any other is
    written. An unchanged restatement writes no row and sends nothing, and neither
    does a proposal, as on memory.set."""
    seen = set(state.existing_ids)
    changes: list[tuple[EventType, dict[str, Any]]] = []
    for row in state.memory_rows:
        if row.get("status") == "proposed":
            continue
        key = str(row["memory_key"])
        changes.append(("memory.revised" if key in seen else "memory.written", row))
        seen.add(key)
    if await webhooks.announce(changes):
        note_budget_shape("webhook")


def _supersede_pairs(plan: BulkVerdictPlan) -> list[tuple[str, str]]:
    """(retired peer, new row) pairs of the plan's `refines` verdicts, for
    the triple plane to follow."""
    return [
        (str(getattr(p, "memory_id", "") or ""), str(new_id))
        for new_id, _new_key, refined in plan.refines
        for p in refined
        if getattr(p, "memory_id", "")
    ]


def _row_policy(ns_row: Mapping[str, Any] | None) -> str | None:
    """The conflict policy of the call's namespace row; None when the row was not read."""
    from server.memory.app.conflicts import policy_from

    return policy_from(ns_row) if ns_row is not None else None


async def _batch_policy(ch: Any, input: MemoryBulkSetInput, state: _BulkWriteState) -> str:
    """The call's conflict policy: from its namespace row, or read now when it has none."""
    from server.memory.app.conflicts import namespace_conflict_policy

    return _row_policy(state.namespace_row) or await namespace_conflict_policy(
        input.org, input.namespace, ch=ch
    )


async def _type_floor(
    org: str, namespace: str, memory_type: str, *, ns_row: Mapping[str, Any] | None
) -> tuple[float, float] | None:
    """The type's (conflict threshold, reach), or None when it cannot be read."""
    from server.memory.app.conflicts import resolve_conflict_floor

    try:
        return await resolve_conflict_floor(org, namespace, memory_type, ns_row=ns_row)
    except Exception as e:  # noqa: BLE001 — each fact's check resolves it again
        log.warning("bulk_set: threshold lookup failed for %r: %s", memory_type, e)
        return None


async def _bulk_conflict_verdicts(
    input: Any,
    memory_rows: list[dict[str, Any]],
    entry_metas: list[tuple[Any, ...]],
    pending: list[tuple[Any, ...]],
    value_vectors: list[list[float]],
    *,
    floors: dict[str, tuple[float, float]],
    cap: int | None = None,
    ns_row: Mapping[str, Any] | None,
) -> dict[int, ConflictResult]:
    """check_on_commit for every searchable entry but one that reads no peer
    (`memory_stage.reads_no_peer`), which is clear without a check, concurrency-bounded.
    Keys are indexes into memory_rows; values are ConflictResults. A bulk past the cap (`cap`,
    else bulk_conflict_check_max_entries) checks the first N of those entries and writes the
    rest unchecked (the caller counts them); a check that errors counts as clear — the write
    must not fail because the check could not run — except one the model-call switch
    holds (`customer.HOLDS`), which the write answers as its own embeds would."""
    import asyncio

    from server.memory.app.conflicts import check_on_commit, duplicate_threshold_from
    from server.settings import settings as _settings

    if not pending or not value_vectors:
        return {}
    if cap is None:
        cap = int(_settings.bulk_conflict_check_max_entries)
    cap = max(cap, 0)
    if not cap:
        return {}  # nothing checked: `unchecked` stays 0 (`apply_bulk_verdicts`)
    sem = asyncio.Semaphore(int(_settings.bulk_conflict_check_concurrency))
    out: dict[int, ConflictResult] = {}
    # A row clear without a check takes no place under the cap.
    pairs = []
    for item, vec in zip(pending, value_vectors, strict=False):
        idx = item[0]
        if memory_stage.reads_no_peer(memory_rows[idx]):
            out[idx] = ConflictResult(verdict="clear", peers=[])
        else:
            pairs.append((item, vec))
    pairs = pairs[:cap]
    if not pairs:
        return out
    # The policy and duplicate threshold come from the call's namespace row and each type's
    # floor is read once; a value not read here is read by each fact's check. Each fact
    # reads its own peers, as memory.set does.
    policy = _row_policy(ns_row)
    dup_threshold = None
    # Under append_only no fact reads peers (`check_on_commit` answers clear first), and
    # the Postgres gap check reads its own reach.
    if policy != APPEND_ONLY_POLICY:
        if ns_row is not None:
            dup_threshold = await duplicate_threshold_from(ns_row, input.org, input.namespace)
        types = dict.fromkeys(str(entry_metas[idx][0].memory_type) for (idx, *_), _v in pairs)
        for mt in types:
            if mt not in floors and (
                floor := await _type_floor(input.org, input.namespace, mt, ns_row=ns_row)
            ):
                floors[mt] = floor

    async def _one(idx: int, vec: list[float]) -> None:
        entry, serialized, tags, _e, _x = entry_metas[idx]
        floor = floors.get(str(entry.memory_type))
        async with sem:
            try:
                out[idx] = await check_on_commit(
                    resolved_policy=policy,
                    resolved_threshold=floor[0] if floor else None,
                    resolved_duplicate_threshold=dup_threshold,
                    org=input.org,
                    namespace=input.namespace,
                    agent=input.agent,
                    memory_type=entry.memory_type,
                    memory_key=entry.memory_key,
                    new_value=serialized,
                    new_embedding=vec,
                    new_run_id=str(getattr(input, "run_id", "") or "-"),
                    new_user_id=input.user_id,
                    new_valid_at=conflict_date(
                        getattr(entry, "valid_at", None), getattr(entry, "valid_to", None)
                    ),
                    write_scope=fact_scope.scope_key(tags, input.session_id),
                    write_tags=tags,
                    undecided=memory_stage.row_stage(memory_rows[idx]) == "undecided",
                )
            except customer.HOLDS:
                raise  # held, as the batch's own embeds would be: the write answers it
            except Exception as e:  # noqa: BLE001 — the fact writes unchecked
                degradations.partial("memory", "conflict_unchecked", e)
                log.warning("bulk_set: conflict check failed for %r: %s", entry.memory_key, e)

    await asyncio.gather(*(_one(idx, vec) for (idx, *_), vec in pairs))
    return out


async def _audit_bulk_write(
    input: Any,
    memory_rows: list[dict[str, Any]],
    plan: BulkVerdictPlan,
    *,
    operation: str = "memory.bulk_set",
) -> None:
    """One hash-chained audit row per bulk write: keys, ids and content hashes ('' for
    a `high` row; never text — set_from_messages carries raw conversation), the writer,
    the verdict counts, the label fields of the stored entries a labelled write computed a
    label for (`_entry_labels`) and the label of each stored row it names that is labelled
    (`audit_label.subject_field`). Best-effort; never fails the write."""
    from server.observability import audit as _audit

    if not memory_rows and not plan.merged and not plan.rejected_pinned:
        return
    named = memory_rows[: labels.AUDITED_ENTRIES]
    try:
        await _audit.emit(
            event_type=operation,
            org=input.org,
            namespace=input.namespace,
            actor=writer_actor() or "-",
            subject={
                "count": len(memory_rows),
                "memory_keys": [str(r["memory_key"]) for r in named],
                "memory_ids": [str(r["memory_id"]) for r in named],
                # '' for a `high` row: the receipt keeps no hash of it.
                "content_sha256": [receipt_hash(r).get("content_sha256", "") for r in named],
                "source_trace": (
                    str(memory_rows[0].get("source_trace") or "") if memory_rows else ""
                ),
                "merged": plan.merged[:50],
                "rejected_pinned": plan.rejected_pinned[:50],
                "duplicates": len(plan.duplicates),
                "conflicted": len(plan.conflicted),
                "unchecked": plan.unchecked,
                **_entry_labels(input, named),
                # The stored rows' labels, of the rows the subject names.
                **audit_label.subject_field(*named),
            },
        )
    except Exception as e:  # noqa: BLE001 — the write stands; logged
        log.warning("bulk_set: audit emit failed (non-fatal): %s", e)


def _entry_labels(input: Any, memory_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The label fields of the entries of `memory_rows` whose label a labelled bulk write
    computed (`labels.bulk_audit_fields`), the last entry of a key sent twice standing
    for its key; none for a write that computed no label."""
    labelled = {
        e.memory_key: e
        for e in getattr(input, "entries", ())
        if getattr(e, "_label", None) is not None
    }
    stored = [
        labelled[k]
        for k in dict.fromkeys(str(r["memory_key"]) for r in memory_rows)
        if k in labelled
    ]
    return labels.bulk_audit_fields([(e.memory_key, e._label) for e in stored])
