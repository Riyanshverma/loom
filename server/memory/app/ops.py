"""Memory wire-op handlers; their wire models live in the
server.memory.api.models_<group> modules."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import string
from datetime import UTC, datetime
from typing import Any

from server.core import audit_label, label_scope, usage_counters, write_deadline
from server.core.ch import own_write_reads
from server.core.datetimes import end_of_second, naive_utc_now
from server.core.errors import RequestDeadlineError, SelfLinkError, ValidationError
from server.core.naming import named
from server.embedding.documents import document_vectors
from server.embedding.outage import refused_text
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_admin import (
    MemoryAgentsListInput,
    MemoryAgentsListOutput,
    MemoryReindexInput,
    MemoryReindexOutput,
    MemoryResolveOrphanDuplicatesInput,
    MemoryResolveOrphanDuplicatesOutput,
)
from server.memory.api.models_graph import (
    MemoryAssignCategoryInput,
    MemoryAssignCategoryOutput,
    MemoryLinkInput,
    MemoryLinkOutput,
)
from server.memory.api.models_lifecycle import (
    MemoryRejectInput,
    MemoryRejectOutput,
)
from server.memory.api.models_temporal import (
    MemoryOutcomeInput,
    MemoryOutcomeOutput,
    MemoryOutcomeRunInput,
    MemoryOutcomeRunOutput,
)
from server.memory.app.provenance import label_actor, writer_actor
from server.memory.domain.lock import refuses_retirement
from server.memory.domain.protection import MemoryProtectedError
from server.memory.store import (
    ReindexPosition,
    categories,
    operator_edges,
    protection_gate,
)
from server.memory.store.lifecycle import reject_by_identity
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.store.reads import kind_heads
from server.memory.store.rows import identity_key
from server.memory.store.usage import (
    EVIDENCE_EVENT,
    HARM_EVENT,
    MISLED_EVENT,
    USED_EVENT,
    rejection_count,
)
from server.observability import metrics
from server.observability.budget_shape import note_budget_shape
from server.observability.consumer import UI_CONSUMER, current_consumer
from server.observability.run_context import current_ledger_run, ledger_run_for

log = logging.getLogger(__name__)


async def handle_memory_outcome(input: MemoryOutcomeInput) -> MemoryOutcomeOutput:
    """Record an outcome callback against a memory row.

    Positive appends an evidence usage event (feeds ranking + promote gate), and from the
    dashboard a `used` one too: a person confirms what they relied on.
    Negative is audit-logged and counted as harm and as misleading; once the negative
    count crosses LOOM_MEMORY_NEGATIVE_DEMOTE_THRESHOLD (>0) the memory is auto-quarantined
    (status -> 'rejected') unless it is locked, a definition's namespace-wide row or one
    only a person may change. The
    evidence count is read back from the totals table and is eventually consistent.
    """
    import server.memory.store as memory_repo
    from server.core.ch import get_client

    ch = get_client()
    # Resolve the row first, by key or by id, in the request's namespace and scope: a
    # row outside them answers like a missing one, before any counter is read or written.
    if input.memory_id:
        row = await memory_repo.get_by_id(
            input.memory_id,
            org=input.org,
            namespace=input.namespace,
            fresh=True,
            scope=request_scope(),
        )
    elif input.memory_key:
        ident = memory_repo.Identity(
            org=input.org,
            namespace=input.namespace,
            agent=input.agent or "*",
            user_id=input.user_id,
            session_id="-",
        )
        row = await memory_repo.get_by_key(
            ident, input.memory_key, fresh=True, scope=request_scope()
        )
    else:
        row = None
    if row is None:
        return MemoryOutcomeOutput(recorded=False, evidence_count_after=0)
    memory_id = str(row.memory_id)
    # The label belongs to the run the transport bound this request to, if any, and to
    # the caller's principal: `run.retract_credit` cancels it by either.
    run_id, actor = current_ledger_run(), label_actor()

    async def label(event_type: str, count: int) -> None:
        await memory_repo.record_usage_event(
            memory_id=memory_id,
            org=input.org,
            namespace=input.namespace,
            event_type=event_type,
            event_count=count,
            run_id=run_id,
            actor=actor,
            ch=ch,
        )

    weight = int(input.weight)
    if input.outcome in ("positive", "used"):
        try:
            # `used` = relied on (search-side reinforcement); `evidence` = positive
            # outcome (promote gate + reinforcement).
            if input.outcome == "positive":
                await label(EVIDENCE_EVENT, weight)
            if input.outcome == "used" or current_consumer() == UI_CONSUMER:
                await label(USED_EVENT, weight)
        except Exception:  # noqa: BLE001 — a failed usage write reports recorded=False
            return MemoryOutcomeOutput(recorded=False, evidence_count_after=0)

    quarantined = False
    if input.outcome == "negative":
        from server.settings import settings as _s

        # `harm`: the caller relied on this row and the work ended badly. It
        # is counted in the totals (memory.health) and subtracted from the
        # search-side reinforcement at LOOM_MEMORY_HARM_REINFORCEMENT_WEIGHT,
        # floored at the write-time base. Distinct from the `rejection` counter below, which
        # is the quarantine gate. `misled` names the memory itself as what sent the caller
        # wrong, which a `harm` from a failed run does not.
        try:
            await label(HARM_EVENT, weight)
            await label(MISLED_EVENT, 1)
        except Exception as e:  # noqa: BLE001 — best effort, the audit row stands
            log.warning("memory.outcome harm event failed for %s: %s", memory_id, e)

        threshold = int(_s.memory_negative_demote_threshold)
        if threshold > 0:
            # Count this rejection synchronously so the gate sees it now.
            await ch.insert(
                "loom.memory_usage_events",
                [
                    {
                        "memory_id": memory_id,
                        "org": input.org,
                        "namespace": input.namespace,
                        "event_type": "rejection",
                        "event_count": int(input.weight),
                        "agent": "",
                        "ts": naive_utc_now(),
                    }
                ],
                settings={"async_insert": 0, "wait_for_async_insert": 1},
            )
            rejections = await rejection_count(input.org, input.namespace, memory_id, ch=ch)
            # A locked memory, or a definition's namespace-wide row, is not quarantined; the
            # reject skips every copy that is either, and every one only a person may reject.
            if rejections >= threshold and not refuses_retirement(row):
                leaves = await protection_gate.skipper(input.org, input.namespace, "reject", ch=ch)
                # The row resolved above, as the authority holds it.
                try:
                    rejected = await reject_by_identity(
                        input.org,
                        input.namespace,
                        row.agent,
                        row.user_id,
                        row.memory_key,
                        f"auto-quarantine: {rejections} negative outcomes",
                        skip=lambda copy: refuses_retirement(copy) or leaves(copy),
                        ch=ch,
                    )
                    # Only if the named row itself was rejected: a lock or a delete since
                    # the read above leaves it.
                    quarantined = memory_id in rejected
                except (AdmissionContendedError, MemoryProtectedError):
                    # The outcome is recorded, and a retry would count it again: the
                    # next negative outcome over the threshold quarantines the key.
                    log.warning("memory.outcome: quarantine of %s contended, left", memory_id)

    # The evidence count memory.get serves: the row's raised to its usage totals.
    totals = await memory_repo.usage_totals_by_id(input.org, input.namespace, [memory_id], ch=ch)
    raised = usage_counters.raised({"evidence_count": row.evidence_count}, totals.get(memory_id))
    from server.memory.app.recall_credit import note_closer_from_request

    note_closer_from_request(input.org)  # this consumer closes loops
    return MemoryOutcomeOutput(
        recorded=True,
        evidence_count_after=raised["evidence_count"],
        quarantined=quarantined,
    )


async def handle_memory_reject(
    input: MemoryRejectInput,
) -> MemoryRejectOutput:
    """Mark a memory's live rows 'rejected' (`reject_by_identity`). The decision
    extractor's rows are refused before any write: decision.review marks a mined decision
    wrong, with a record of who marked it and the quote refused with it."""

    from server.core.ch import get_client
    from server.memory.domain.lineage import EXTRACTOR_AGENT
    from server.memory.domain.review_copy import ERROR_COPY
    from server.memory.domain.review_state import USE_DECISION_REVIEW

    if (input.agent, input.user_id) == (EXTRACTOR_AGENT, "-"):
        reason = USE_DECISION_REVIEW
        raise ValidationError(ERROR_COPY[reason], reason=reason, field="agent")
    await reject_by_identity(
        input.org,
        input.namespace,
        input.agent,
        input.user_id,
        input.memory_key,
        input.rejection_reason or "",
        ch=get_client(),
    )
    return MemoryRejectOutput(
        rejected=True,
        rejected_at=datetime.now(UTC),
    )


def _reindex_texts(r: dict[str, Any]) -> tuple[str, str, str]:
    """(excerpt, embed text, key-axis text) of a stored row: memory.set's own
    builder over the stored value (the mirror row carries it as
    `content_excerpt`; a procedural value is parsed back to the dict its text
    comes from). A shared copy's row carries its excerpt, which memory.promote embeds
    alone (`shared.reindex_copies`)."""
    from server.memory.domain.embed_text import embedding_texts

    if r.get("scope") == "shared":
        return r["content_excerpt"], r["content_excerpt"], ""
    serialized = str(r.get("content_excerpt") or "")
    value: Any = serialized
    if str(r.get("memory_type") or "") == "procedural":
        try:
            value = json.loads(serialized)
        except ValueError:
            value = serialized
    return embedding_texts(
        str(r.get("memory_type") or ""), value, serialized, str(r.get("memory_key") or "")
    )


async def _recheck_reindexed_heads(
    rows: list[dict[str, Any]], written: list[dict[str, Any]], *, ch: Any, model: str
) -> None:
    """The heads, re-read after the insert, against what the reindex read (`rows`, each
    with the `memory_version` it read) and wrote (`written`, the same order). No
    write below takes a fresh version: each sits just above the newest version it
    read, so a 'high' write that lands later still fences above it. (The copy paths —
    touch, verify, apply, the entity tagger — never copy a vector under a head that
    is not embedded, so nothing re-emits the reindexed row under a 'high' head.)

    - A head no longer embedded ('high', unsearchable, gone): the key's vectors are
      retired two above the newest version read (the reindexed row, the head).
    - A head whose version changed with the same value and type (a touch, a verify, a
      tag): the reindexed vectors are re-emitted on the current head's columns.
    - A head whose value changed (a newer write landed between the reads, its vector
      may sit under the reindexed one): a dim-0 stub of the current head for the embed
      worker, which fills it at + 1 from the head's value."""
    import server.memory.store as memory_repo
    from server.memory.domain.memory_types import is_embedded
    from server.memory.store import read_your_writes_enabled

    sequential = read_your_writes_enabled()
    read = {identity_key(r): (r, w) for r, w in zip(rows, written, strict=True)}
    heads = await memory_repo.memory_rows_by_identity_keys(list(read), ch=ch, sequential=sequential)
    gone: list[tuple[Any, int]] = []
    changed: list[Any] = []
    for key, (r, w) in read.items():
        head = heads.get(key)
        if head is None or not is_embedded(head.memory_type, head.sensitivity):
            # Two above the newest version read: a read + 1 copy of the reindexed row
            # (touch, verify, the entity tagger) inserted after this retire stays below.
            newest = max(int(w["version"]), int(head.version) if head is not None else 0)
            gone.append((key, newest + 2))
        elif int(head.version) != int(r["memory_version"]):
            changed.append(key)
    if gone:
        await memory_repo.retire_vectors_for_keys(gone, ch=ch)
    if not changed:
        return
    mirror = await memory_repo.memory_mirror_rows_for_keys(changed, ch=ch, sequential=sequential)
    out: list[dict[str, Any]] = []
    for m in mirror:
        r, w = read[identity_key(m)]
        cols = {k: v for k, v in m.items() if k not in ("created_at", "version")}
        version = max(int(m["version"]), int(w["version"])) + 1
        same_text = (m["content_excerpt"], m["memory_type"]) == (
            r["content_excerpt"],
            r["memory_type"],
        )  # the embed text depends on both
        if same_text:  # keep the vectors
            vectors = {
                c: w[c]
                for c in (
                    "content_excerpt",
                    "embedding_model",
                    "embedding_dim",
                    "embedding",
                    "memory_key_embedding",
                    "memory_key_embedding_dim",
                )
            }
            out.append(
                memory_repo.build_embedding_row(
                    **(cols | vectors),
                    embed_attempts=1,
                    created_at=m["created_at"],
                    version=version,
                )
            )
        else:
            out.append(
                memory_repo.build_embedding_row(
                    **cols,
                    embedding_model=model,
                    embedding_dim=0,
                    embedding=[],  # dim 0: the worker's queue
                    tombstoned_at=None,
                    embed_attempts=0,
                    created_at=m["created_at"],
                    version=version,
                )
            )
    if out:
        await memory_repo.insert_embedding_rows(out, ch=ch)
        await memory_repo.retire_copies_under_unembedded_heads(out, ch=ch)


# What the identity in a reindex cursor is sealed for.
_REINDEX_POSITION = "memory.reindex position"

# The keys of a reindex page's row that are not copied into its embedding row as read: the
# version read, the page position (`created_at_s`) and the excerpt the vector embeds
# (`stored_excerpt`) are not columns, and the excerpt, hash and attestation are recomputed
# from the stored value, as memory.set computes them (a shared copy's insert takes the hash
# and attestation of its source).
_REINDEX_KEYS_NOT_COPIED = frozenset(
    {
        "memory_version",
        "created_at_s",
        "stored_excerpt",
        "content_excerpt",
        "content_sha256",
        "verified",
    }
)


def _reindex_attestation(r: dict[str, Any]) -> dict[str, Any]:
    """The hash and attestation of a reindexed memory's row, from its stored value as
    memory.set computes them; none for a shared copy's, whose insert takes its source's."""
    from server.core.hashing import hash_text, served_row_value, sha256_value

    if r.get("scope") == "shared":
        return {}
    canonical_hash = sha256_value(served_row_value({"value": r["content_excerpt"]}))
    return {
        "content_sha256": canonical_hash,
        "verified": int(
            bool(r.get("verified")) and hash_text(r.get("content_sha256")) == canonical_hash
        ),
    }


def _reindex_cursor(p: ReindexPosition, scope: tuple[str, ...]) -> str:
    """The bound cursor of a reindex position, its identity sealed: a cursor names no
    key or user."""
    from server.core.cursors import encode_bound_cursor
    from server.core.secrets_at_rest import seal_handle

    at = datetime.fromtimestamp(p.at, UTC)
    identity = json.dumps([p.agent, p.user, p.session, p.key])
    return encode_bound_cursor(scope, at, seal_handle(_REINDEX_POSITION, identity))


def _reindex_position(cursor: str, scope: tuple[str, ...]) -> ReindexPosition:
    """The position a reindex cursor names; one this op did not issue for the org and
    namespace is the caller's error (422)."""
    from server.core.cursors import decode_bound_cursor, not_issued
    from server.core.secrets_at_rest import open_sealed

    at, extra = decode_bound_cursor(cursor, scope)
    try:
        agent, user, session, key = (
            str(v) for v in json.loads(open_sealed(_REINDEX_POSITION, extra) or "")
        )
    except (ValueError, TypeError):
        raise not_issued() from None
    return ReindexPosition(int(at.timestamp()), agent, user, session, key)


async def _page_vectors(
    embedder: Any, texts: list[tuple[str, str, str]]
) -> list[tuple[list[float], list[float]] | None]:
    """Each row's (vector, key-axis vector) of a reindex page, from its `_reindex_texts`:
    one batch of the value texts, then the key texts that exist (memory.set embeds both),
    strictly paired back. A batch refused for one of its texts (`refused_text`) is split in
    halves until each refused text is alone, so k refused texts cost about 2k·log2(n) calls
    and only their rows are left out (None), all of them if need be: a memory the embedding
    worker marked failed may be refused again, and the walk goes on past it. The first
    refusal from the provider embeds a random lowercase word first, which no cache answers
    and no content filter takes for a credential or a number: a provider that refuses it too
    refuses every request (an unknown model, a parameter it does not take, an account
    without access), and that fails the call. Any other failure fails the call too, so the
    caller runs the same cursor again instead of walking past rows nothing embedded. The
    embedding stops `HANDOFF_BEFORE_DEADLINE_S` before the request's write deadline, as an
    erasure's steps do, so the page's writes still start in time: the answer is then the
    rows decided by that point, the first ones of the page, in order. With that much left or
    less it does not start, and the answer is empty."""
    from server.embedding._provider import EmbedderInputTooLarge

    out: list[tuple[list[float], list[float]] | None] = []
    probed = False
    reason = ""

    async def vectors(part: list[tuple[str, str, str]]) -> None:
        nonlocal probed, reason
        keyed = [i for i, (_e, _t, key) in enumerate(part) if key]
        try:
            got = await document_vectors(
                embedder, [t for _e, t, _k in part] + [part[i][2] for i in keyed], path="memory"
            )
        except Exception as e:  # only a refused text is split out; anything else fails the call
            if not (why := refused_text(e)):
                raise
            reason = reason or why
            if not probed and not isinstance(e, EmbedderInputTooLarge):
                probed = True
                word = "".join(secrets.choice(string.ascii_lowercase) for _ in range(8))
                await document_vectors(embedder, [word], path="memory")
            if len(part) == 1:
                out.append(None)
                return
            half = len(part) // 2
            await vectors(part[:half])
            await vectors(part[half:])
            return
        key_vecs = {i: got[len(part) + j] for j, i in enumerate(keyed)}
        out.extend((got[i], key_vecs.get(i, [])) for i in range(len(part)))

    left = write_deadline.left_s()
    handoff = write_deadline.HANDOFF_BEFORE_DEADLINE_S
    if left is not None and left <= handoff:
        return out  # not started: no embedder call, whose answer could start a late write
    stop = asyncio.timeout(None if left is None else left - handoff)
    try:
        async with stop:
            await vectors(texts)
    except TimeoutError:
        if not stop.expired():
            raise  # the provider's own timeout fails the call
        log.warning(
            "memory.reindex: the write deadline ended the page after %d of %d rows",
            len(out),
            len(texts),
        )
    if left_out := out.count(None):
        log.warning("memory.reindex: %d of %d rows left out (%s)", left_out, len(texts), reason)
    return out


async def handle_memory_reindex(input: MemoryReindexInput) -> MemoryReindexOutput:
    """Re-embed a namespace's memories with no vector of the current model (all of them with
    `force`), then the memories and shared copies whose search text holds JSON escapes, a page
    a call. Such an escape is a non-ASCII character as `\\uXXXX`. A memory without a vector of
    the model holds another model's, or a stub waiting or marked failed."""
    import server.memory.store as memory_repo
    from server.core.ch import get_client
    from server.embedding import get_embedder

    embedder = get_embedder()
    ch = get_client()
    target_model = embedder.model_name
    # A walk reads under one `force`: a cursor read back under the other would skip rows.
    scope = ("memory.reindex", input.org, input.namespace, "force" if input.force else "fill")
    rows, position = await memory_repo.find_memories_to_reindex(
        input.org,
        input.namespace,
        embedding_model=target_model,
        force=input.force,
        limit=input.limit,
        after=_reindex_position(input.cursor, scope) if input.cursor else None,
        ch=ch,
    )
    # By rows read, not admitted: a refused insert must not end or repeat the walk.
    next_cursor = _reindex_cursor(position, scope) if position else None

    page = [(r, _reindex_texts(r)) for r in rows]
    # A vector found by its excerpt is current when this build cuts the same excerpt: a
    # backslash the writer put in a procedure's text is no escape.
    stale = [(r, t) for r, t in page if r.get("stored_excerpt") != t[0]]
    rows, texts = [r for r, _t in stale], [t for _r, t in stale]
    current = len(page) - len(stale)
    if not rows:
        return MemoryReindexOutput(
            processed=0,
            next_cursor=next_cursor,
            skipped_already_current=current,
            target_model=target_model,
            target_dim=embedder.dim,
        )

    paired = await _page_vectors(embedder, texts)
    if not paired:
        raise RequestDeadlineError(
            "memory.reindex neither embedded nor left out a memory before the request's "
            "write deadline; retry it, with a smaller limit if it fails again"
        )
    if len(paired) < len(rows):  # the deadline ended the page: the next call goes on from here
        rows, texts = rows[: len(paired)], texts[: len(paired)]
        next_cursor = _reindex_cursor(ReindexPosition.of(rows[-1]), scope)
    embedded = [(r, t, v) for r, t, v in zip(rows, texts, paired, strict=True) if v is not None]

    # The embedding row mirrors its memory row (status, validity, provenance,
    # facets): a row built from defaults would serve a superseded fact as
    # active and drop its attestation under FINAL. Its excerpt and vectors are
    # memory.set's, so a reindexed row sits where the same row written fresh
    # would; a key without axis text gets memory.set's zero vector at dim 0.
    embedding_rows = []
    for r, (excerpt, _t, _k), (vec, key_vec) in embedded:
        embedding_rows.append(
            memory_repo.build_embedding_row(
                **{k: v for k, v in r.items() if k not in _REINDEX_KEYS_NOT_COPIED},
                **_reindex_attestation(r),
                content_excerpt=excerpt,
                embedding_model=target_model,
                embedding_dim=embedder.dim,
                embedding=vec,
                memory_key_embedding=list(key_vec) or [0.0] * embedder.dim,
                memory_key_embedding_dim=embedder.dim if key_vec else 0,
                embed_attempts=1,
            )
        )
    admitted = await memory_repo.insert_embedding_rows(embedding_rows, ch=ch)
    # A shared copy's insert proved it against its source under the publication fence.
    own = [
        (r, w)
        for (r, _t, _v), w in zip(embedded, embedding_rows, strict=True)
        if r.get("scope") != "shared"
    ]
    await _recheck_reindexed_heads(
        [r for r, _w in own], [w for _r, w in own], ch=ch, model=target_model
    )
    # One above versions read before the embed call: under the BM25 watermark.
    await memory_repo.index_late_rows(admitted, ch=ch)

    return MemoryReindexOutput(
        processed=len(admitted),
        left_out=paired.count(None),
        next_cursor=next_cursor,
        skipped_already_current=current,
        target_model=target_model,
        target_dim=embedder.dim,
    )


async def handle_memory_resolve_orphan_duplicates(
    input: MemoryResolveOrphanDuplicatesInput,
) -> MemoryResolveOrphanDuplicatesOutput:
    """Re-activate orphaned duplicate rows in (org, namespace).

    Scans for active-head rows stuck at status='duplicate' whose canonical is
    gone (`memory_repo.find_orphan_duplicates`) or that name one another in a ring
    (`duplicate_rings`), then re-emits each with status='active', carrying every
    column forward (conflicts_repo.mark_active_by_ids →
    memory_repo.write_versions_by_ids).

    `dry_run=True` returns the candidates without writing. Idempotent: a
    re-activated row is no longer status='duplicate', so a re-run finds nothing.
    """
    import server.memory.store as memory_repo
    from server.memory.app.dedup import duplicate_rings
    from server.memory.store import conflicts as conflicts_repo

    # Every row, as the scan reads: one the caller's label scope leaves out can close a ring.
    rings = await duplicate_rings(
        input.org, label_scope.every_row(input.namespace), limit=input.limit
    )
    rows = await memory_repo.find_orphan_duplicates(
        input.org, input.namespace, rings=rings, batch_size=input.limit
    )
    memory_ids = [r.memory_id for r in rows if r.memory_id]

    if input.dry_run:
        return MemoryResolveOrphanDuplicatesOutput(
            candidates=len(memory_ids),
            reactivated=0,
            dry_run=True,
            memory_ids=memory_ids,
        )

    reactivated = await conflicts_repo.mark_active_by_ids(
        input.org, memory_ids, namespace=input.namespace
    )
    return MemoryResolveOrphanDuplicatesOutput(
        candidates=len(memory_ids),
        reactivated=reactivated,
        dry_run=False,
        memory_ids=memory_ids,
    )


async def handle_memory_agents_list(
    input: MemoryAgentsListInput,
) -> MemoryAgentsListOutput:
    from server.core.ch import get_client

    ch = get_client()
    params: dict[str, Any] = {"org": input.org}
    label = await label_scope.scope(input.org, [input.namespace])
    # A condition that reads a label column holds of a row's newest version only, so it
    # reads under FINAL; the plain filter names the namespace alone, and its read merges
    # nothing.
    final = " FINAL" if label.reads_labels else ""
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT agent
        FROM loom.memory_embeddings{final}
        WHERE org = {{org:String}}
          AND {label_scope.namespaces_sql(label, params)}
          AND tombstoned_at IS NULL
        ORDER BY agent
        """,
        params=params,
    )
    return MemoryAgentsListOutput(
        agents=[r["agent"] for r in rows if r.get("agent")],
    )


_EDGE_EVIDENCE_ITEM_LIMIT = 500


async def _open_conflict_for_edge(org: str, namespace: str, from_key: str, to_key: str) -> bool:
    """An agent-asserted `contradicts` edge between two LIVE memories flags
    both rows conflicted (conflict_with populated) so the contradiction
    reaches conflicts.list next to the ones loom detects on write. Entity
    endpoints (not memory keys) open nothing. Best-effort: the edge is
    written regardless."""
    import server.memory.store as memory_repo
    from server.memory.app.conflicts import mark_peers_conflicted

    ident = memory_repo.Identity(
        org=org, namespace=namespace, agent="*", user_id="-", session_id="-"
    )
    try:
        a = await memory_repo.get_by_key(
            ident, from_key, fresh=True, strong=True, scope=WHOLE_NAMESPACE
        )
        b = await memory_repo.get_by_key(
            ident, to_key, fresh=True, strong=True, scope=WHOLE_NAMESPACE
        )
    except Exception as e:  # noqa: BLE001 — the edge is kept
        log.warning("memory.link contradicts: lookup failed (%s); edge kept", e)
        return False
    if a is None or b is None or not getattr(a, "memory_id", "") or not getattr(b, "memory_id", ""):
        return False
    if str(a.memory_id) == str(b.memory_id):
        return False
    try:
        # A superseded or retired endpoint is not flagged: no conflict opened then.
        verdict = await mark_peers_conflicted(
            org=org,
            new_memory_id=str(a.memory_id),
            peer_ids=[str(b.memory_id)],
            namespace=namespace,
        )
    except Exception as e:  # noqa: BLE001 — the edge is kept
        log.warning("memory.link contradicts: mark_peers_conflicted failed: %s", e)
        return False
    return verdict == "conflict"


async def link_edge(*rows: dict[str, Any]) -> None:
    """Insert `loom.operator_edges` rows in one insert: every edge write goes through here
    (a link, a re-affirm, a re-point, a decision's premise, the edges a move carries)."""
    from server.core.ch import get_client
    from server.core.ch_writes import batched_insert_settings

    await get_client().insert("loom.operator_edges", list(rows), settings=batched_insert_settings())


def edge_author() -> str:
    """The calling token's subject, which an edge it writes names as its author; "" for
    a caller with no auth context."""
    from server.auth.context import current_auth

    try:
        auth = current_auth()
    except Exception:  # noqa: BLE001 — background callers (workers, CLI) have no auth context
        return ""
    return (auth.subject if auth else "") or ""


def edge_row(
    input: MemoryLinkInput, from_key: str, to_key: str, relation: str, author: str
) -> dict[str, Any]:
    """The `loom.operator_edges` row a call's own fields make, declared now. A write of a
    live `depends_on`, `derived_from` or evidence edge keeps the stored `declared_at`
    instead (`upstream_settle.plan_link`, `kind_edges.link_structural`,
    `handle_memory_link`), except a rerun's restated outcome (`experiment.record`)."""
    now = naive_utc_now()
    return {
        "org": input.org,
        "namespace": input.namespace,
        "from_key": from_key,
        "to_key": to_key,
        "relation": relation,
        "label": input.label,
        "explanation": input.explanation.strip(),
        "evidence": [
            str(e).strip()[:_EDGE_EVIDENCE_ITEM_LIMIT]
            for e in (input.evidence or [])
            if str(e).strip()
        ],
        "confidence": float(input.confidence),
        "weight": float(input.weight),
        "author": author,
        "run_id": (input.run_id or "-").strip() or "-",
        "created_at": now,
        "tombstoned_at": now if input.tombstone else None,
        # `operator_edges.watched_edge_rows` selects every column written here: a copy of a
        # stored edge spreads its row, and a column left out would be written as its default.
        "declared_at": now,
    }


async def handle_memory_link(input: MemoryLinkInput) -> MemoryLinkOutput:
    """Insert the caller's row of an edge into loom.operator_edges, carrying its
    justification (explanation / evidence / confidence / run_id) and a canonical verb; a
    `contradicts` edge between two memories also opens a conflict. A key never links to
    itself (422 SELF_LINK, counted); a tombstone retracts the caller's row alone and
    answers how many other authors still hold the edge (`other_authors`). A watched edge
    (`depends_on`, `derived_from`) and a re-affirm read the stored edges and the keys' rows
    first, to answer what the write settles (`upstream_settle`). An evidence edge
    (`supports`, `validates`, `refutes`, `tests`) written or removed sets the status of the
    hypothesis it points at (`kind_status.recompute`), once every replica keeps it, and a
    re-link of a live one keeps its `declared_at`; an outcome edge from an experiment
    whose readable rows are all planned is refused."""
    from server.memory.app import kind_status, upstream_settle
    from server.memory.app.kind_records import kinds_open
    from server.memory.domain.edge_relations import canonical_edge
    from server.memory.domain.record_kinds import (
        EVIDENCE_RELATIONS,
        OUTCOME_RELATIONS,
        PLANNED_HAS_OUTCOME,
        planned_experiment,
    )
    from server.memory.domain.upstream import watches_upstream

    # An edge without a verb is a co-occurrence, which loom.entity_edges already records, and
    # most authored edges arrive without one. Store the honest fallback and say so on the
    # output, so the row can guide a read and the ledger can count the habit.
    from_key, to_key, relation, relation_defaulted = canonical_edge(
        input.from_key, input.to_key, input.relation
    )
    successor_key = input.successor_key or None
    if not input.tombstone and from_key in (to_key, successor_key):
        # After the verb's direction, before any read. A tombstone of a self link stored
        # before this refusal is accepted, so its writer can still retract it.
        metrics.record_links_refused({"self_link": 1})
        field = "to_key" if from_key == to_key else "successor_key"
        raise SelfLinkError(
            f"memory.link joins {from_key!r} to itself through {field}; link two different keys",
            field=field,
        )
    upstream_settle.refuse_fields(
        reaffirm=input.reaffirm,
        tombstone=input.tombstone,
        to_key=to_key,
        successor_key=successor_key,
    )
    evidence = relation in EVIDENCE_RELATIONS
    gate = evidence and await kinds_open()
    if gate and relation in OUTCOME_RELATIONS and not input.tombstone:
        # Only the rows the caller can read: a refusal never tells of another's row. Read
        # sequentially: a lagging replica could still show an experiment just recorded done
        # as planned.
        with own_write_reads():
            heads = await kind_heads(input.org, input.namespace, [from_key], scope=request_scope())
        rows = [h for h in heads if h.memory_type == "experiment"]
        if rows and all(planned_experiment(h.memory_type, h.tags) for h in rows):
            raise ValidationError(
                PLANNED_HAS_OUTCOME, reason="planned_has_outcome", field="relation"
            )
    row = edge_row(input, from_key, to_key, relation, edge_author())
    out = MemoryLinkOutput(
        linked=not input.tombstone,
        from_key=from_key,
        to_key=to_key,
        relation=relation,
        confidence=float(input.confidence),
        relation_defaulted=relation_defaulted,
    )
    if input.reaffirm or watches_upstream(relation, from_key, row["run_id"]):
        plan = await upstream_settle.plan_link(
            row, reaffirm=input.reaffirm, successor_key=successor_key
        )
        for written in plan.writes:
            await link_edge(written)
        if input.tombstone:
            out.other_authors = await _other_authors(row)
        # No evidence edge takes this path: a re-affirm of one is refused before any write.
        return plan.answer(out)
    if evidence and not input.tombstone:
        # A re-link of a live evidence edge keeps the time the status dates its assessment
        # by: the same edge again is no new evidence. An edge declared before the column
        # (NULL) is dated at the end of its write's second (`kind_status._winners`), never
        # at this write's. Read sequentially: a lagging replica could miss the edge a retry
        # repeats.
        with own_write_reads():
            stored = await operator_edges.edge_rows_out(
                input.org, input.namespace, [from_key], relations=[relation]
            )
        for r in stored:
            if r["to_key"] == to_key and r["tombstoned_at"] is None:
                row["declared_at"] = r["declared_at"] or end_of_second(r["created_at"])
    await link_edge(row)
    if input.tombstone:
        out.other_authors = await _other_authors(row)
    if relation == "contradicts" and not input.tombstone:
        out.conflict_opened = await _open_conflict_for_edge(
            input.org, input.namespace, from_key, to_key
        )
    if evidence:
        note_budget_shape("evidence")
        if gate:
            out.status_set = await kind_status.recompute(
                input.org, input.namespace, [to_key], actor=writer_actor()
            )
        else:
            out.status_deferred = True
    return out


async def _other_authors(row: dict[str, Any]) -> int:
    """How many other authors still hold the edge of the tombstone `row` just written live.
    Read sequentially, so a lagging replica does not miss another author's recent row."""
    with own_write_reads():
        return await operator_edges.other_authors(
            row["org"],
            row["namespace"],
            row["from_key"],
            row["to_key"],
            row["relation"],
            row["author"],
        )


async def handle_memory_assign_category(
    input: MemoryAssignCategoryInput,
) -> MemoryAssignCategoryOutput:
    """Link the key to the named category, or rescind the link; a name the namespace
    has not registered is a 404. memory.import links through the same statements."""
    ids = await categories.registered_ids(input.org, input.namespace, [input.category_name])
    cat_id = ids.get(input.category_name)
    if cat_id is None:
        from fastapi import HTTPException

        raise HTTPException(
            status_code=404,
            detail={
                "code": "CATEGORY_NOT_FOUND",
                "message": (
                    f"Category {input.category_name!r} is not registered "
                    f"in {input.org}/{input.namespace}. "
                    "Call namespace.register_category first."
                ),
            },
        )
    await categories.link(
        input.org, input.namespace, [(input.memory_key, cat_id)], tombstone=input.tombstone
    )
    return MemoryAssignCategoryOutput(
        assigned=not input.tombstone,
        category_id=cat_id,
    )


async def _recalled_rows(
    input: MemoryOutcomeRunInput, keys: list[str], ch: Any
) -> list[dict[str, Any]]:
    """The live rows of the namespace at `keys`, any identity's, with their label columns:
    each id an outcome is recorded for."""
    rows: list[dict[str, Any]] = await ch.query_all(
        """
        SELECT toString(memory_id) AS memory_id, memory_key, org, namespace,
               input_namespaces, label_set_id, reach_removed
        FROM loom.memory FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND memory_key IN {keys:Array(String)} AND tombstoned_at IS NULL
        """,
        params={"org": input.org, "ns": input.namespace, "keys": keys},
    )
    return rows


async def handle_memory_outcome_run(input: MemoryOutcomeRunInput) -> MemoryOutcomeRunOutput:
    """Apply an outcome to every memory recalled under a run_id, in one call.

    The run→recalled-keys mapping comes from loom.search_trace_log (returned_keys
    per run_id), so this requires LOOM_SEARCH_TRACE_LOG_ENABLED. Positive records
    an evidence event per resolved memory (feeds ranking via usage_fold);
    negative records a harm event per resolved memory (the memories a failed run relied on
    lose earned reinforcement, floored at
    their write-time base, never their cosine rank), matching memory.outcome.
    """
    import server.memory.store as memory_repo
    from server.core.ch import get_client

    ch = get_client()
    # Prefer the explicit key set the caller recalled; fall back to the run's
    # recorded keys in the trace log when only a run_id is given.
    keys = [str(k) for k in (getattr(input, "memory_keys", None) or []) if k]
    if not keys and named(input.run_id):
        key_rows = await ch.query_all(
            """
            SELECT DISTINCT arrayJoin(returned_keys) AS memory_key
            FROM loom.search_trace_log
            WHERE org = {org:String} AND namespace = {ns:String}
              AND run_id = {rid:String}
            LIMIT {lim:UInt32}
            """,
            params={
                "org": input.org,
                "ns": input.namespace,
                "rid": input.run_id,
                "lim": int(input.max_keys),
            },
        )
        keys = [str(r["memory_key"]) for r in key_rows if r.get("memory_key")]
    keys = keys[: int(input.max_keys)]
    if not keys:
        return MemoryOutcomeRunOutput(applied=0, keys_matched=0, run_id=input.run_id)

    id_rows = await _recalled_rows(input, keys, ch)
    applied = 0
    event_type = {"positive": "evidence", "used": "used", "negative": "harm"}[input.outcome]
    # The labels belong to the run named (else the one the transport bound) and the
    # caller's principal: `run.retract_credit` cancels them by either.
    run_id, actor = ledger_run_for(input.run_id), label_actor()
    # The call's audit rows name a memory it may read only to its label's readers; the read
    # leaves no row out, so a row it may not read is noted for none.
    await audit_label.note_admitted(input.org, input.namespace, *id_rows)
    for r in id_rows:
        try:
            await memory_repo.record_usage_event(
                memory_id=r["memory_id"],
                org=input.org,
                namespace=input.namespace,
                event_type=event_type,
                event_count=int(input.weight),
                run_id=run_id,
                actor=actor,
                ch=ch,
            )
            applied += 1
        except Exception:  # noqa: BLE001 - best-effort, per-row
            continue
    from server.memory.app.recall_credit import note_closer_from_request

    note_closer_from_request(input.org)  # this consumer closes loops
    return MemoryOutcomeRunOutput(applied=applied, keys_matched=len(keys), run_id=input.run_id)
