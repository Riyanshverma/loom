"""memory.set of an ordinary new memory under ClickHouse alone: the answer follows the row's
insert, and its vectors and conflict verdict follow the answer.

Before the answer the write stores what the answer and its refusals need: its label state,
the `loom.memory` row through the write fence (the erased-content, review-rule, protection
and required-suite refusals), its audit receipt, its same-key supersession and the entity
projection's in-flight mark, which a graph walk on any process reads (`graph_write_marks`).
The answer's `conflict_verdict` is "pending".

After the answer (`after_write.schedule`, step `loom-set-verdict`) the write embeds the row,
writes its search document, then reaches its verdict and lands it on the row while the row
still holds the content judged (`conflicts.judged_write`); the status mirror carries it to
the document, and a hash-only audit row (`VERDICT_EVENT`) records a conflict, a close pinned
row or a duplicate, which the write's receipt could not. A step that fails records a
`set.verdict` drop (`step_failed`), and one cancelled at shutdown records one too
(`cancelled`). What the step spends is a `worker.set_verdict` ledger row under the write's
identity: the request's own row took its total when it answered.

Another op can change the row before its document is in, and then finds no document to
mirror its change onto. So the document is built from the row as it is now, whatever its
status, and written again when the row has a newer version after the insert
(`_write_search_document`): it ends as the document of a write that waits does. A row
retired or made a duplicate meanwhile keeps its document, which a search for replaced or
past facts reads, and is not judged. A row that was deleted, holds other content or became
`high` is owed neither.

The check judges only the rows written before its own (`check_on_commit`'s `inserted`): of
two close writes that both answer before their verdict, the later is judged against the
earlier once the earlier step's document is in, and the earlier never against the later.
When the earlier step's embed ends last, neither is judged against the other, as with two
writes sent at once. A write that waits checks before its own insert and reads every stored
row; a write never retires the row that retired its own since its check
(`conflicts.apply_refines`).

A step that fails or is cancelled before its document is in queues the row for the embedding
worker (`embed_queue.queue_written`), and a process that stops first leaves it to the
worker's orphan scan: the row gets its vector, with no verdict, and a later write close to
it is judged against it. A step whose every insert dropped the document, since the row
kept changing, queues the row too, and still reaches its verdict.
"""

from __future__ import annotations

import asyncio
import calendar
import logging
import time
from typing import Any

import server.memory.store as memory_repo
from server.core import audit_label, pg
from server.core.ch import sequential_reads
from server.core.error_summary import error_summary
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_crud import MemorySetOutput
from server.memory.app import after_write, conflicts, embed_queue, set_chunks
from server.memory.app.auto_resolution import Follow, follow_beside_response
from server.memory.app.drops import record_drop
from server.memory.app.set_commit import (
    _entity_projection_tail,
    _land_plain_clickhouse,
    _lift_before_insert,
    _peer_in_read_scope,
    _relations_and_follow,
    _set_embed,
    _SetWrite,
    _store_label_state,
    _stored_status,
    conflict_check,
    count_write,
    restates_open_idea,
    supersede_same_key,
)
from server.memory.domain import memory_stage
from server.memory.domain.memory_types import is_embedded
from server.memory.domain.sensitivity import receipt_hash
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.store import refusals
from server.memory.store.conflict_resolver import OWED_MARK, stamp_judged
from server.memory.store.lifecycle import finish_followups
from server.memory.store.rows import MemoryRow, build_memory_version_row, identity_key
from server.observability import audit, cost_accumulator, degradations
from server.observability.otel import traced
from server.settings import settings
from server.workers.cost_event import emit_worker_cost_event_for

log = logging.getLogger(__name__)

# The step that embeds a new key and reaches its verdict after the answer.
VERDICT_STEP = "loom-set-verdict"
# The audit event of a verdict the step lands: the write's receipt says `pending`.
VERDICT_EVENT = "memory.set.verdict"

# not a setting: how often a step writes a document whose row changes under each insert
_DOCUMENT_WRITES_MAX = 3

# The writes of this process admitted to answer before their verdict, each until its step
# ends, or until the write ends when it started none.
_admitted = 0


def answers_before_verdict(w: _SetWrite) -> bool:
    """Whether an embedded write answers once its row is in: under ClickHouse alone, a new
    key (no live row under it), stored in the namespace it names (not a labelled write's
    shadow), no `relations`, not pinned, not a proposal, no precondition, a value its
    excerpt holds whole (no chunks), no ask for the verdict (`wait_for_verdict`, a dry run),
    and fewer than `memory_set_verdict_steps_max` writes admitted on this process
    (`_admitted`)."""
    input = w.input
    return not (
        pg.enabled()
        or (w.head is not None and w.head.tombstoned_at is None)
        or w.stored_apart
        or input.relations
        or input.pinned
        or input.proposed
        or input.dry_run
        or input.if_match_sha256
        or input.wait_for_verdict
        or set_chunks.cuts_into_chunks(input.value, input.memory_type, input.memory_key)
        or _admitted >= settings.memory_set_verdict_steps_max
    )


async def insert_then_judge(w: _SetWrite, ch: Any, cfg_task: Any, embedder: Any) -> MemorySetOutput:
    """The label state, the row, its receipt, its same-key supersession and its entity
    projection's start, then the answer; the vectors and the verdict follow it
    (`judge_after_answer`)."""
    global _admitted
    _admitted += 1  # with no await since `answers_before_verdict` read it
    input = w.input
    step = None
    failed = False
    try:
        await _store_label_state(w)
        cfg = await cfg_task
        await _lift_before_insert(w, ch)
        try:
            await _land_plain_clickhouse(w, ch, high=False, verdict="pending")
        finally:
            if w.inserted:
                await finish_followups(_first_write_tail(w, ch, cfg), name="memory.set.post_insert")
    except Exception:
        failed = True
        raise
    finally:
        if w.inserted:  # the row is stored, whatever failed after its insert
            step = after_write.schedule(
                judge_after_answer(
                    w,
                    ch,
                    cfg_task,
                    embedder,
                    # a receipt that failed is held in `pending`, which fails the request too
                    counted=failed or w.pending is not None,
                ),
                name=VERDICT_STEP,
                # a graph walk waits for it, since it can retire or flag a peer
                scope=(input.org, input.namespace),
                cancel_at_drain=True,
            )
        if step is None:
            _release()
        else:  # a step cancelled before it starts runs no code of its own
            step.add_done_callback(_release)
    return MemorySetOutput(
        retyped_from=w.retyped_from,
        version=w.version,
        pinned=input.pinned,
        memory_id=w.memory_id,
        content_sha256=w.new_sha,
        namespace=input.namespace,
        memory_key=input.memory_key,
        degraded=degradations.current(),
        conflict_verdict="pending",
        status=_stored_status(w),
    )


def _release(_step: asyncio.Task[Any] | None = None) -> None:
    """Give back an admitted write's place."""
    global _admitted
    _admitted -= 1


async def _first_write_tail(w: _SetWrite, ch: Any, cfg: Any) -> None:
    """What the insert owes before the answer besides its receipt: the same-key
    supersession, which changes the rows a read serves, and the entity projection's
    in-flight mark; then the follow of the rows the supersession retired."""
    input = w.input
    await after_write.await_followups(
        [
            supersede_same_key(w, ch, cfg),
            *(
                _entity_projection_tail(
                    input, memory_id=w.memory_id, content_sha256=w.new_sha, revised=False
                )
                if w.projects_graph
                else ()
            ),
        ]
    )
    await _relations_and_follow(w, ch)


async def judge_after_answer(
    w: _SetWrite, ch: Any, cfg_task: Any, embedder: Any, *, counted: bool
) -> None:
    """Embed the row `insert_then_judge` answered for, write its search document, then reach
    its verdict and land it (the module docstring). The write's outcome is counted here,
    unless its request failed after the insert and counted it (`counted`)."""
    input = w.input
    outcome = "created"
    owed = True  # the row's search document, until it is written or owed no more
    started = time.monotonic()
    cost_accumulator.begin_op()
    try:
        await _set_embed(w, embedder)
        cfg = await cfg_task
        head, marked, owed = await _write_search_document(w, ch, cfg)
        if head is None or head["status"] not in SERVED_STATUSES:
            return
        created_s = calendar.timegm(w.memory_row["created_at"].utctimetuple())
        _, result = await conflict_check(w, cfg_task, inserted=(created_s, w.version))
        with traced("memory.set.late_verdict", verdict=result.verdict):
            outcome = await _land_verdict(w, ch, cfg, result, judged=str(head["content_sha256"]))
        if not marked and conflicts.resolver_mark(result) is not None:
            with sequential_reads():  # the vector row the verdict's status mirror wrote
                await stamp_judged(head, mark=OWED_MARK, ch=ch)
    except asyncio.CancelledError:
        record_drop(input.org, input.namespace, "set.verdict", "cancelled", item=input.memory_key)
        raise
    except Exception as e:  # noqa: BLE001 — the row is stored; see the module docstring
        log.warning(
            "memory.set %s: its step after the answer failed; %s: %s",
            w.memory_id,
            "it is queued for the embedding worker" if owed else "its search document is in",
            error_summary(e),
        )
        record_drop(input.org, input.namespace, "set.verdict", "step_failed", item=input.memory_key)
    finally:
        emit_worker_cost_event_for(
            org=input.org,
            namespace=input.namespace,
            operation="worker.set_verdict",
            started=started,
            agent=input.agent,
            user_id=input.user_id,
            session_id=input.session_id,
            run_id=input.run_id,
        )
        if owed:
            await embed_queue.queue_written([w.memory_row], ch=ch)
        if not counted:
            count_write(outcome)


async def _land_verdict(w: _SetWrite, ch: Any, cfg: Any, result: Any, *, judged: str) -> str:
    """Land the check's `result` on the row while it holds the content `judged` hashes;
    returns the write's outcome (`count_write`)."""
    input = w.input
    if result.verdict == "conflict":
        peers = [p.memory_id for p in result.peers]
        landed = await conflicts.mark_peers_conflicted(
            org=input.org,
            new_memory_id=w.memory_id,
            peer_ids=peers,
            namespace=input.namespace,
            expected_sha256=judged,
        )
        if landed != "conflict":
            return "created"
        await _audit_verdict(w, judged, verdict="conflict", status="conflicted", peers=peers)
        return "conflicted"
    if result.verdict == "refines" and result.refined_peers:
        follows: list[Follow] = []
        flagged: set[str] = set()
        await conflicts.apply_refines(
            org=input.org,
            namespace=input.namespace,
            new_memory_id=w.memory_id,
            new_memory_key=input.memory_key,
            refined_peers=result.refined_peers,
            ch=ch,
            expected_sha256=judged,
            follows=follows,
            flagged=flagged,
        )
        follow_beside_response(
            org=input.org,
            namespace=input.namespace,
            pairs=follows,
            op="memory.set",
            agent=input.agent,
            user_id=input.user_id,
        )
        return "conflicted" if w.memory_id in flagged else "created"
    canonical = str(result.duplicate_of_id or result.existing_memory_id or "")
    if result.verdict in ("duplicate", "merge") and canonical:
        return await _land_duplicate(w, ch, cfg, result, canonical, judged=judged)
    # A close pinned row flags the row conflicted with it, and stays as it is.
    blocker = str(result.pinned_blocker_id or "")
    if result.verdict == "rejected" and blocker:

        def flagged_by_pin(row: Any) -> dict[str, Any]:
            named = [str(m) for m in row.conflict_with]
            if blocker not in named:
                named.append(blocker)
            return {"status": "conflicted", "conflict_with": named}

        pinned_flag = await conflicts.mark_judged_write(
            org=input.org,
            namespace=input.namespace,
            memory_id=w.memory_id,
            expected_sha256=judged,
            update=flagged_by_pin,
        )
        if not pinned_flag:
            return "created"
        await _audit_verdict(w, judged, verdict="rejected", status="conflicted", peers=[blocker])
        return "conflicted"
    return "created"


async def _land_duplicate(
    w: _SetWrite, ch: Any, cfg: Any, result: Any, canonical: str, *, judged: str
) -> str:
    """Mark the row a duplicate of `canonical`, or of the row that one was itself marked a
    duplicate of since the check. It stays as it is when that row is no longer served (its
    end passed since the check included), is the row itself, or is an idea nobody decided
    that the row restates as decided (`restates_open_idea`). A merge also reinforces the
    canonical when the input allows it (`_reinforce`) and the writer may read it, as the
    merge of a write that waits does. A late merge counts as a duplicate, since its row is
    stored."""
    input = w.input
    canonical_row = await _stored(w, canonical)
    if canonical_row is not None and canonical_row.status == "duplicate":
        canonical = str(canonical_row.duplicate_of or "")
        canonical_row = await _stored(w, canonical) if canonical else None
    if (
        canonical_row is None
        or canonical == w.memory_id
        or canonical_row.status not in SERVED_STATUSES
        or memory_stage.row_ended(canonical_row)
        or restates_open_idea(w, canonical_row)
    ):
        return "created"
    landed = await conflicts.mark_judged_write(
        org=input.org,
        namespace=input.namespace,
        memory_id=w.memory_id,
        expected_sha256=judged,
        update=lambda _row: {"status": "duplicate", "duplicate_of": canonical},
    )
    if not landed:
        return "created"
    await _audit_verdict(w, judged, verdict=result.verdict, status="duplicate", peers=[canonical])
    if result.verdict == "merge" and input._reinforce and _peer_in_read_scope(canonical_row):
        await conflicts.auto_reinforce_peer(input, canonical, ch=ch, cfg=cfg)
    return "duplicate"


async def _audit_verdict(
    w: _SetWrite, judged: str, *, verdict: str, status: str, peers: list[str]
) -> None:
    """The hash-only audit row of a verdict the step landed on the row holding the hash
    `judged` (left out for a `high` row, as on its receipt: `receipt_hash`): the `status` it
    left and the `peers` it was reached against (the canonical row of a duplicate). The
    audit row carries the label of each row it names, so a reader the label scope keeps from
    any of them is not served it, and it leaves out a peer deleted or replaced since the
    check, whose head the read no longer returns. Never raises: a failed read of the peers
    drops the audit row, and `audit.emit` counts an insert that fails."""
    input = w.input
    try:
        heads = await memory_repo.heads_by_ids_for_write(
            input.org, input.namespace, peers, strong=True
        )
    except Exception as e:  # noqa: BLE001 — the verdict is landed; only its audit row is lost
        audit.count_dropped(VERDICT_EVENT, 1)
        log.warning(
            "memory.set %s: its verdict's audit row was not written: %s",
            w.memory_id,
            error_summary(e),
        )
        return
    named = [peer for peer in peers if peer in heads]
    await audit.emit(
        VERDICT_EVENT,
        org=input.org,
        namespace=input.namespace,
        actor=w.writer_actor or "-",
        subject={
            "memory_id": w.memory_id,
            "memory_key": input.memory_key,
            **receipt_hash({**w.memory_row, "content_sha256": judged}),
            "verdict": verdict,
            "status": status,
            "peers": named,
            **audit_label.subject_field(w.memory_row, *(heads[peer] for peer in named)),
        },
    )


async def _document_head(w: _SetWrite, ch: Any) -> dict[str, Any] | None:
    """The row as last written, whatever its status; None when it was deleted, holds other
    content or is no longer embedded (made `high`): it is owed no document."""
    key = identity_key(w.memory_row)
    heads = await memory_repo.memory_rows_by_identity_keys(
        [key], ch=ch, sequential=memory_repo.read_your_writes_enabled()
    )
    row = heads.get(key)
    if (
        row is None
        or str(row.memory_id) != w.memory_id
        or not is_embedded(row.memory_type, row.sensitivity)
    ):
        return None
    head = build_memory_version_row(row)
    # By the value, as the document's insert compares it: an attestation stores the hash of
    # the value as served, which differs from the one sent for a null member or a whole float.
    return head if refusals.holds(head, w.new_sha) else None


async def _stored(w: _SetWrite, memory_id: str) -> MemoryRow | None:
    """The row `memory_id` of the write's namespace as last written, whoever may read it."""
    return await memory_repo.get_by_id(
        memory_id,
        org=w.input.org,
        namespace=w.input.namespace,
        scope=WHOLE_NAMESPACE,
        fresh=True,
        strong=True,
    )


async def _write_search_document(
    w: _SetWrite, ch: Any, cfg: Any
) -> tuple[dict[str, Any] | None, bool, bool]:
    """The row's search document, with the conflict resolver's mark when another session
    holds the key (`same_key_mark`); its BM25 statistics after it. The row is read again
    after each insert: an op that changed it before the document was in mirrored nothing,
    and the insert drops a document whose row changed its status or content
    (`refusals.publication`), so a newer version writes the document again
    (`_DOCUMENT_WRITES_MAX` times at most). A later op finds the document. One whose row
    was deleted meanwhile is retired. Returns the row as last read (`_document_head`),
    whether the document carries the mark, and whether the row is still owed one."""
    head = await _document_head(w, ch)
    if head is None:
        return None, False, False
    mark = await conflicts.same_key_mark(
        None,
        org=w.input.org,
        namespace=w.input.namespace,
        memory_row=head,
        policy=cfg.policy,
    )
    written: list[dict[str, Any]] = []
    for _ in range(_DOCUMENT_WRITES_MAX):
        document = memory_repo.search_document_row(
            head,
            embedding_model=w.embedder.model_name,
            embedding=w.embedding,
            key_embedding=w.key_embedding,
            key_text=w.key_text,
            excerpt=w.excerpt,
            conflict_checked_at=mark,
        )
        with traced(
            "ch.insert.memory_embeddings",
            table="loom.memory_embeddings",
            embedding_dim=w.embedder.dim,
        ):
            written = await memory_repo.insert_embedding_rows([document], ch=ch) or written
        head = await _document_head(w, ch)
        if head is None:
            await memory_repo.retire_copies_under_unembedded_heads(written, ch=ch, sequential=True)
            return None, False, False
        if head["version"] == document["version"]:
            break
    after_write.index_late_rows(written, ch=ch)
    return head, mark is not None, not written
