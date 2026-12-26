"""Memory plane handlers — long-tail RMT path against `loom.memory`.

memory.set additionally writes to `loom.memory_embeddings` when the type
is searchable (semantic, procedural, preference). Episodic memory is
session-scoped and not embedded.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable, Collection, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final, NamedTuple

from fastapi import HTTPException

from server.auth import machines
from server.auth.context import current_auth
from server.code.app.member_writes import assert_own_row
from server.core import (
    audit_label,
    governance_journal,
    label_scope,
    naming,
    pg,
    request_work,
    tenant_slots,
)
from server.core.background import gather_or_cancel, register_deferred_task, retrieve_task
from server.core.ch import (
    BestEffortClaim,
    BestEffortSlots,
    BusyError,
    best_effort,
    best_effort_limit,
    get_client,
    query_step_tag,
)
from server.core.datetimes import naive_utc_now
from server.core.error_summary import error_summary
from server.core.errors import (
    BackendUnavailableError,
    GovernanceOutboxUnavailable,
    PastTimeUnsupportedError,
    ValidationError,
)
from server.core.hashing import served_content_sha256
from server.core.naming import SENTINEL, named
from server.core.past_time import Instants
from server.core.read_envelope import Coverage
from server.embedding import get_embedder
from server.identity.app.policy_gate import gate_row
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, narrower
from server.memory.api.models_crud import (
    MemoryClearInput,
    MemoryClearOutput,
    MemoryDeleteInput,
    MemoryDeleteOutput,
    MemoryDeleteVersionInput,
    MemoryDeleteVersionOutput,
    MemoryGetByIdInput,
    MemoryGetByIdOutput,
    MemoryGetInput,
    MemoryGetOutput,
    MemorySetInput,
    MemorySetOutput,
    MemoryTouchInput,
    MemoryTouchOutput,
    MemoryTouchResult,
    MemoryUnpinInput,
    MemoryUnpinOutput,
    _RecallByAgent,
)
from server.memory.api.models_instructions import InstructionRef
from server.memory.api.models_kinds import kind_state
from server.memory.app import (
    graph_write_marks,
    labels,
    names_replaced,
    past_time,
    pg_admission,
    private_notes,
    searched,
    webhooks,
)
from server.memory.app.code_state import (
    CodeStateOut,
    read_states,
    set_dependencies,
    set_states,
    wants_dependencies,
    wants_states,
)
from server.memory.app.decision_trust import apply_row_trust, row_trust
from server.memory.app.expiry import FailedMirrors
from server.memory.app.extract.line_isolation import in_line_rows
from server.memory.app.get_output import (
    duplicate_of_shown,
    item_fields,
    past_output,
    reads_usage_totals,
    row_output,
    verdict_from_status,
)
from server.memory.app.protected_marks import mark_protected
from server.memory.app.provenance import writer_actor
from server.memory.app.read_coverage import id_read_coverage, present_read_coverage
from server.memory.app.upstream import RowUpstream, upstream_changes
from server.memory.app.write import handle_memory_set
from server.memory.domain import fact_scope, protection
from server.memory.domain import lock as _lock
from server.memory.domain import trust as _trust
from server.memory.domain.delete_marks import delete_version_trace
from server.memory.domain.entity_sentinels import public_entities
from server.memory.domain.event_refs import EventRef
from server.memory.domain.fact_scope import ServeLine
from server.memory.domain.labels import Pair
from server.memory.domain.past_time import Verdict
from server.memory.domain.provenance import chunk_class, fenced_class
from server.memory.domain.record_kinds import KINDS
from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.domain.resolved_head import assert_head_at
from server.memory.domain.review_policy import holds_fact
from server.memory.domain.search_types import NotesRead
from server.memory.domain.served import served_totals
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.domain.webhook_events import memory_change
from server.memory.store import key_write_lock, pg_delete_checks, protection_gate
from server.memory.store.delete_checks import (
    WITHDRAWAL_MIGRATION,
    checked_state_sha256,
    refuses,
)
from server.memory.store.embeddings import vector_models
from server.memory.store.inserts import insert_memory_versions
from server.memory.store.lifecycle import hear_new_rows
from server.memory.store.lookups import with_parent_classes
from server.memory.store.pg_memory import AdmissionContendedError, SourceDeletedError, unchanged
from server.memory.store.rows import (
    Identity,
    MemoryRow,
    key_in_namespace,
    next_version,
    row_field,
    version_over,
)
from server.memory.store.shared import fetch_shared
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.settings import settings

log = logging.getLogger(__name__)

MEMORY_PIN = "memory.pin"
# The source_trace of the tombstone memory.delete leaves on a version of the key the
# caller is not served, or under the other name than the one it deleted.
DELETED_LABEL_TRACE = "deleted:label"


# Leaf module (no internal imports) shared with memory.app.retrieval to
# avoid a circular import.
from server.memory.domain.memory_types import (  # noqa: E402
    KIND_TYPES,
    is_embedded,
    is_searchable_type,
)
from server.memory.domain.sensitivity import reads_high, value_reads_high  # noqa: E402


def existing_context_limit(msgs: list[dict[str, str]], limit: int) -> int:
    """How many existing memories an extraction sees. A short transcript (the compact-prompt
    tier) states one or two facts, often an update of one already stored, and an update's
    target ranks 1st or 2nd of the namespace's facts, so it gets
    `memory_extract_existing_short_limit` rows (`limit` when that is 0). A long transcript
    gets none: shown the namespace's facts, the extractor links a later session's details to
    them instead of writing them. The write path's checks catch the exact and near-exact
    repeats, and `loom.verify_durable` drops a coding capture's restatements of a stored
    memory."""

    short = int(settings.memory_extract_existing_short_limit)
    tier = int(settings.memory_extract_compact_prompt_max_chars)
    chars = sum(len(str(m.get("content", ""))) for m in msgs)
    if tier <= 0 or chars > tier:
        return 0
    return min(limit, short) if short > 0 else limit


async def _fetch_relevant_existing_memories(
    identity: Any,  # memory_repo.Identity
    msgs: list[dict[str, str]],
    *,
    limit: int = 50,
    line: ServeLine | None = None,
    write_tags: Sequence[str] | None = None,
) -> list[dict[str, str]]:
    """Retrieve the `limit` existing memories under `identity` most
    semantically relevant to `msgs`, as extractor cross-session dedup
    context (recency alone loses early sessions in long haystacks). With
    `line`, only the rows that line is served: a session or branch row of
    another line is no context for this capture. With `write_tags`, the tags its facts are
    written with, nor is a row one of their repositories is not served
    (`fact_scope.covers_repositories`): a fact left out as already known would be served in
    no session there.

    Returns `{memory_key, value, content_sha256, scope}` dicts, `scope` the
    row's `fact_scope.scope_id`. Fail-open: caller wraps in try/except; we
    never block extraction.
    """
    query_text = (
        " ".join(str(m.get("content", "")).strip() for m in msgs if m.get("role") == "user")[:1024]
        or " ".join(str(m.get("content", "")).strip() for m in msgs)[:1024]
    )
    if not query_text:
        return []

    top_k = existing_context_limit(msgs, limit)
    if top_k <= 0:
        return []
    repos = [t for t in write_tags or () if t.startswith(fact_scope.REPO_PREFIX)]
    if write_tags is not None and not repos:
        # The bare prefix names no repository: the search keeps only rows with no `repo:`
        # tag, all that a capture with none is shown.
        repos = [fact_scope.REPO_PREFIX]
    nearest = await nearest_existing_rows(identity, query_text, top_k, repo_tags=repos)
    return [
        {
            "memory_key": r.memory_key,
            "value": str(r.value)[:200] if r.value is not None else "",
            # sha over canonical JSON so the caller can hash-dedup extractions.
            "content_sha256": served_content_sha256(r.value),
            "scope": fact_scope.scope_id(r.tags, r.session_id),
        }
        for r in in_line_rows(nearest, line)
        if write_tags is None or fact_scope.covers_repositories(r.tags, write_tags)
    ]


async def nearest_existing_rows(
    identity: Any,  # memory_repo.Identity
    query_text: str,
    top_k: int,
    *,
    query_vec: list[float] | None = None,
    tags: list[str] | None = None,
    repo_tags: Collection[str] = (),
) -> list[Any]:
    """The rows read back for the fact hits of `identity`'s agent and user, in any
    session, nearest `query_text` (`query_vec` when the caller has its vector), nearest
    first: each hit's key as the row a read of it in any session serves, a live row before
    a retired one. With `tags`, only hits and rows that carry one of them; with `repo_tags`,
    no hit tagged only with other repositories takes a place. Never a row that is or reads
    'high': the callers show these rows to an LLM provider."""
    import server.memory.store as memory_repo
    from server.memory.app import retrieval as memory_search

    embedder = get_embedder()
    if query_vec is None:
        query_vec = await embedder.embed(query_text)
    search_query = memory_search.SearchQuery(
        org=identity.org,
        namespace=identity.namespace,
        scope="private",
        agent=identity.agent,
        embedding_model=embedder.model_name,
        query_vec=query_vec,
        top_k=top_k,
        user_id=identity.user_id,
        query_text=query_text,
        search_mode="semantic",
        tags=tags or [],
        repo_tags=tuple(repo_tags),
        # Only a fact row can be updated or restated. Chunk hits would take about half of
        # the slots and resolve to nothing, and the chunk leg would be a second query on
        # every extraction.
        execution_planes=["fact"],
        chunk_max_share=0.0,
    )
    # Not on the request's vector-scan slot, as a write's conflict check is not: a refusal
    # here would store a duplicate or miss a forget.
    with tenant_slots.uncounted():
        hits = await memory_search.vector_search(search_query)
    if not hits:
        return []

    # Resolve the exact vector hits by key (not via memory.list, which caps
    # and would drop old-but-relevant memories in long-lived namespaces).
    hit_keys: list[str] = []
    seen: set[str] = set()
    for h in hits:
        if h.memory_key not in seen:
            seen.add(h.memory_key)
            hit_keys.append(h.memory_key)
    # The hits come from every session of this identity; resolve them across sessions too.
    # Keyed to the session being written, the lookup would return nothing for any row an
    # earlier session wrote, and most extraction calls are the first call of their session.
    any_session = memory_repo.Identity(
        org=identity.org,
        namespace=identity.namespace,
        agent=identity.agent,
        user_id=identity.user_id,
        session_id="*",
    )
    # A 'high' row never goes into a prompt, which is sent to the LLM provider; the read
    # leaves them out before it picks one per key, so another session's 'high' row hides
    # no plain one.
    rows = await memory_repo.get_many_by_keys(
        any_session, hit_keys, scope=request_scope(), exclude_high_sensitivity=True
    )
    by_key = {r.memory_key: r for r in rows}
    found = [by_key.get(h.memory_key) for h in hits]
    # The read takes the row of a key it serves in any session, which may carry none of
    # `tags` where the hit did. A row whose value reads as high, whatever its label, is not
    # shown to the model.
    return [
        r
        for r in found
        if r is not None and (not tags or set(tags) & set(r.tags)) and not value_reads_high(r.value)
    ]


def split_chunk_key(memory_key: str) -> tuple[str, int | None]:
    """`chunk:<session_id>:<chunk_index>` → (session_id, chunk_index); ("", None)
    when the key is not a chunk id. The session id keeps its own colons."""
    if not memory_key.startswith("chunk:"):
        return "", None
    body = memory_key[len("chunk:") :]
    session_id, sep, idx_s = body.rpartition(":")
    if not sep or not session_id:
        return "", None
    try:
        return session_id, int(idx_s)
    except ValueError:
        return "", None


def chunk_parent_key(memory_key: str) -> str:
    """The parent memory key a memory.set chunk id names, "" for anything else. memory.set
    writes a key's chunks under the session id `memory.set:<memory_key>`, so the parent is
    readable from the id alone."""
    session_id, idx = split_chunk_key(memory_key)
    if idx is None or not session_id.startswith("memory.set:"):
        return ""
    return session_id[len("memory.set:") :]


async def _get_chunk_with_neighbors(input: MemoryGetInput) -> MemoryGetOutput:
    """Resolve a `chunk:{session_id}:{chunk_index}` key from
    loom.memory_chunks, plus chunk_index ±1 neighbors, stitched into the
    `value` field so callers get a coherent passage. The passage names the class of
    the strictest of its chunks (`provenance.chunk_class`), from their traces and their
    parents' classes (`with_parent_classes`)."""
    # `chunk:<session_id>:<chunk_index>` — the session id may itself carry colons
    # (`memory.set:<memory_key>`), so the index is the last field, not the third.
    session_id, idx = split_chunk_key(input.memory_key)
    if not session_id or idx is None:
        return MemoryGetOutput(found=False)

    # The read's user bound — the body's user, or the one a token is pinned to
    # (read_user_id; a body naming another user is refused, as memory.search
    # refuses it) — keeps the chunk and its neighbours to that user's rows;
    # chunks stamped '-' (no user) are not served under a bound.
    from server.identity.domain.read_scope import resolve_read_filters

    bound = resolve_read_filters(
        requested="namespace", user_id=input.user_id, session_id=None, auth=current_auth()
    ).user_id
    params: dict[str, Any] = {
        "org": input.org,
        "sid": session_id,
        "lo": max(0, idx - 1),
        "hi": idx + 1,
    }
    # A chunk carries its memory row's label columns: one the request may not read is
    # absent, as its row is.
    in_label = await label_scope.where(params, org=input.org, targets=[input.namespace])
    user_pred = ""
    if bound is not None:
        user_pred = "AND user_id = {uid:String}"
        params["uid"] = bound
    ch = get_client()
    rows = await ch.query_all(
        f"""
        SELECT chunk_index, content, parent_memory_key, embedding_dim, source_url,
               namespace, label_set_id, reach_removed
        FROM loom.memory_chunks FINAL
        WHERE org = {{org:String}}
          AND {in_label}
          AND session_id = {{sid:String}}
          AND chunk_index BETWEEN {{lo:UInt32}} AND {{hi:UInt32}}
          {user_pred}
          AND tombstoned_at IS NULL
        ORDER BY chunk_index ASC
        """,
        params=params,
    )
    if not rows:
        return MemoryGetOutput(found=False)

    target = next((r for r in rows if int(r["chunk_index"]) == idx), None)
    if target is None:
        return MemoryGetOutput(found=False)

    # A chunk that reads as high, or that was written without a vector for holding part
    # of a high shape, is served only when its own key is read, and that read is audited
    # as a key read of a 'high' row is. A neighbour is context the caller did not name: a
    # held one is left out of the passage.
    def held(row: dict[str, Any]) -> bool:
        return int(row["embedding_dim"]) == 0 or reads_high(str(row["content"]))

    if held(target):
        from server.observability import audit as _audit

        note_budget_shape("audited")
        await _audit.emit(
            "memory.sensitive_read",
            org=input.org,
            namespace=input.namespace,
            actor=writer_actor(input.agent),
            subject={
                "memory_key": input.memory_key,
                "session_id": session_id,
                "chunk_index": idx,
                **audit_label.subject_field(target),
            },
        )
    rows = [r for r in rows if r is target or not held(r)]
    stitched = "\n\n".join(str(r["content"]) for r in rows)
    # The passage is built from several chunks: it takes the strictest of their classes.
    copied = chunk_class(
        *await with_parent_classes(rows, org=input.org, namespace=input.namespace, ch=ch)
    )

    return MemoryGetOutput(
        found=True,
        memory_type="episodic",
        value={
            "session_id": session_id,
            "chunk_index": idx,
            "parent_memory_key": str(target.get("parent_memory_key") or ""),
            "content": stitched,
            "neighbor_count": len(rows) - 1,
        },
        confidence=1.0,
        version=0,
        pinned=False,
        tags=[],
        entities=[],
        source_class=copied,
    )


def same_user(row: Any, identity: Any) -> bool:
    """Whether a row an any-agent (`agent="*"`) lookup returned belongs to the caller's
    user. That lookup keeps a named user but opens the axis for the unset user '-', which
    only the scope it is given (`user_scope`) narrows: the check keeps `user_id`'s
    partition (tests/integration/test_memory_get.py::test_per_user_isolation) under any
    scope. After a read under `user_scope` it cannot fail; it stays as the fail-closed
    backstop for a lookup whose scope is widened. The agent does not partition memory."""
    return str(getattr(row, "user_id", "") or "") == str(getattr(identity, "user_id", "") or "")


def user_scope(user_id: str) -> ReadFilters | None:
    """The request's read scope narrowed to `user_id`'s rows: a lookup under the `*` agent
    then reads the newest row of that user, not of the namespace, so another user's newer
    row of a key never hides the caller's own. None, which a caller answers as a miss, when
    the request's scope is already narrowed to another user: narrowing never widens it."""
    requested = request_scope()
    if requested.narrowed and requested.user_id != user_id:
        return None
    return ReadFilters(
        scope=narrower(requested.scope, "own_user"),
        user_id=user_id,
        session_id=requested.session_id,
    )


async def _held_by_another_user(identity: Any, memory_key: str, *, strong: bool = False) -> str:
    """The user_id a live, unexpired row of `memory_key` is held under, for a caller that
    named no user and holds no live row of the key; '' when it named one or no such row lies
    inside its read scope. The read keeps the request's scope and, under the `*` agent, the
    caller's session, so it names no row the caller could not read by naming that user.
    The hint is read from the row, so the run's record takes the row's label columns as a
    served row's (`request_work.note_served_row`).
    `strong`: read as the miss it explains did, so a replica's older version is not named."""
    import server.memory.store as memory_repo
    from server.memory.app.read_receipts import row_label
    from server.observability.otel import traced

    if identity.user_id != SENTINEL:
        return ""
    # A concrete agent's miss falls back to any session; a `*` agent's read kept its own.
    session = identity.session_id if identity.agent == "*" else "*"
    wide = identity.model_copy(update={"agent": "*", "session_id": session})
    with traced("ch.query.memory", op="held_by_another_user", memory_key=memory_key):
        row = await memory_repo.get_by_key(
            wide,
            memory_key,
            fresh=True,
            strong=strong,
            include_expired=False,
            scope=request_scope(),
        )
    held = str(getattr(row, "user_id", "") or "") if row is not None else ""
    if row is None or not held or held == identity.user_id:
        return ""
    request_work.note_served_row(str(row.namespace), **row_label(row))
    return held


def _held_elsewhere(user_id: str, session: str | None = None) -> str:
    """The hint for a no-user miss; `session`: the one session the hint read, when any."""
    where, there = (f" in session_id {session!r}", " there") if session else ("", "")
    return (
        f"No live, unexpired row of this key without a user_id{where}; it is live{there} "
        f"under user_id {user_id!r}."
    )


async def _get_miss(identity: Any, memory_key: str) -> MemoryGetOutput:
    """memory.get's answer for a key the caller's user holds no live, unexpired row of. A
    get under the `*` agent that named no user already read the key across users, and one
    that named a user is told of no other (`_held_by_another_user`), so nothing is asked
    again."""
    held = "" if identity.agent == "*" else await _held_by_another_user(identity, memory_key)
    why = f"{_held_elsewhere(held)} Send that user_id to read it." if held else ""
    return MemoryGetOutput(found=False, next=why)


def _nothing_deleted(
    user_id: str, held: str = "", session: str | None = None
) -> MemoryDeleteOutput:
    """memory.delete's answer when it deleted nothing: no live row of the key for `user_id`,
    or, for a call that named no user, the user_id `held` the key is live under. `session`:
    the one session a delete under the `*` agent read, when it named one."""
    whose = "without a user_id" if user_id == SENTINEL else f"for user_id {user_id!r}"
    where = f"in session_id {session!r}" if session else "or session"
    why = (
        _held_elsewhere(held, session)
        if held
        else f"No live row of this key {whose}, under any agent {where} "
        "(deleted already, or never written)."
    )
    return MemoryDeleteOutput(
        tombstoned=False, found=False, version=next_version(), next=f"Nothing deleted. {why}"
    )


async def _point_lookup(
    identity: Any, input: MemoryGetInput, *, wide: bool = True, fallback_at_once: bool = False
) -> MemoryRow | None:
    """The row at `input.memory_key` for this identity, else, when `wide`, the same
    user's row under any agent and session, with its usage counters as stored: memory.get
    raises them to the totals (`counted_row`).

    A get names a key, not the agent that wrote it: a Claude Code session (agent
    `claude-code`) asking for a key loom_search just served must find the row even when the
    MCP default agent wrote it. The caller's own row wins over a namesake; the `*` form is
    the fallback, filtered to the caller's user, and it answers a live row before another
    agent's retired one (`reads.WILDCARD_KEY_ORDER`). With `fallback_at_once` (the memory.get
    op), on ClickHouse, the fallback is read at once with the own row when its lane
    (`_fallback_slots`) and the pool each have a slot free, and the lookup stops waiting for
    it once the own row answers; otherwise it is read after a miss."""
    import server.memory.store as memory_repo
    from server.observability.otel import traced

    strong = bool(getattr(input, "_strong_read", False))  # procedure RMW: latest version

    async def read(who: Any, filters: ReadFilters, op: str) -> MemoryRow | None:
        with traced("ch.query.memory", op=op, memory_key=input.memory_key):
            return await memory_repo.get_by_key(
                who,
                input.memory_key,
                # moot here: the caller's own_write_reads makes it one sequential read
                fresh=True,
                strong=strong,
                include_expired=False,  # an expired fact reads as gone, like search
                scope=filters,
            )

    scope = user_scope(identity.user_id) if wide and identity.agent != "*" else None
    if scope is None:
        return await read(identity, request_scope(), "point_lookup")
    namespace_wide = memory_repo.Identity(
        org=identity.org,
        namespace=identity.namespace,
        agent="*",
        user_id=identity.user_id,
        session_id="*",
    )
    read_any_agent = functools.partial(read, namespace_wide, scope, "point_lookup_wide")
    any_agent_task = None
    if fallback_at_once and not pg.enabled():
        # Built outside the lane and kept for the request (`namespace_labels.scope_memo`),
        # so the lookup reuses it and is the lane's only statement.
        await label_scope.scope(identity.org, [identity.namespace])
        claim = BestEffortClaim(_fallback_slots(), width=asyncio.Semaphore(1))
        # Not `create_deferred_task`: on a miss this is the get's own read, so it keeps the
        # request's ClickHouse blocks. Not cancelled after a hit: that closes its pooled
        # connection.
        with best_effort(claim), query_step_tag("any_agent_at_once"):
            any_agent_task = asyncio.create_task(
                read_any_agent(), name="memory.get any-agent lookup"
            )
        register_deferred_task(any_agent_task)
        any_agent_task.add_done_callback(retrieve_task)
    try:
        own = await read(identity, request_scope(), "point_lookup")
    except asyncio.CancelledError:
        if any_agent_task is not None:
            any_agent_task.cancel()  # the get was cut
        raise
    if own is not None:
        return own
    if any_agent_task is None:
        found = await read_any_agent()
    else:
        try:
            found = await any_agent_task
        except BusyError:  # no slot was free at once: read it in turn
            found = await read_any_agent()
    return found if found is not None and same_user(found, identity) else None


@functools.cache
def _fallback_slots() -> BestEffortSlots:
    """The lane of memory.get's at-once any-agent lookups (`ch.best_effort_limit`)."""
    return BestEffortSlots(limit=best_effort_limit())


def _within_read_scope(input: MemoryGetInput) -> MemoryGetInput:
    """Exact-key reads are still reads: the token's read-scope ceiling applies before the
    point-lookup identity is built, so a token pinned to one end user cannot name another
    user in the body and read that row by key."""
    from server.identity.domain.read_scope import resolve_read_filters

    filters = resolve_read_filters(
        requested="namespace",
        user_id=input.user_id,
        session_id=input.session_id,
        auth=current_auth(),
    )
    identity_updates: dict[str, str] = {}
    if filters.user_id is not None and filters.user_id != input.user_id:
        identity_updates["user_id"] = filters.user_id
    if filters.session_id is not None and filters.session_id != input.session_id:
        identity_updates["session_id"] = filters.session_id
    return input.model_copy(update=identity_updates) if identity_updates else input


class ReadableRow(NamedTuple):
    """A row `readable_version` found: its version, its served content hash, the identity
    tuple it is stored under, its status, whether it awaits review and its provenance
    pointer, never its value."""

    version: int
    content_sha256: str
    agent: str
    user_id: str
    session_id: str
    status: str
    requires_review: bool
    source_trace: str


async def readable_version(input: MemoryGetInput, *, exact: bool = False) -> ReadableRow | None:
    """The row `memory.get` would serve the caller at `input.memory_key`, or None when it
    serves none; with `exact`, only a row stored under the input's own identity tuple.
    Nothing of the row is served, so no read exposure or sensitive-read audit is
    recorded."""
    import server.memory.store as memory_repo
    from server.core.ch import own_write_reads

    if input.memory_key.startswith("chunk:"):
        return None
    input = _within_read_scope(input)
    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    with own_write_reads():
        row = await _point_lookup(identity, input, wide=not exact)
    if row is None:
        return None
    return ReadableRow(
        int(row.version or 0),
        served_content_sha256(row.value),
        row.agent,
        row.user_id,
        row.session_id,
        row.status,
        row.requires_review,
        row.source_trace,
    )


async def readable_by_id(org: str, namespace: str, memory_id: str) -> ReadableRow | None:
    """What `live_row_by_id` finds for `memory_id` in `namespace`, as a `ReadableRow`."""
    row = await live_row_by_id(org, namespace, memory_id)
    if row is None:
        return None
    return ReadableRow(
        int(row.version or 0),
        served_content_sha256(row.value),
        row.agent,
        row.user_id,
        row.session_id,
        row.status,
        row.requires_review,
        row.source_trace,
    )


async def live_row_by_id(org: str, namespace: str, memory_id: str) -> Any | None:
    """The live row `memory.get_by_id` would serve the caller for `memory_id` in
    `namespace`, or None: a tombstoned or absent row, one outside the request's read
    scope, or a `high` row past its retention. Nothing of the row is served, so no read
    receipt and no sensitive-read audit is recorded."""
    import server.memory.store as memory_repo

    row = await memory_repo.get_by_id(
        memory_id, org=org, namespace=namespace, fresh=True, scope=request_scope()
    )
    if row is None:
        return None
    expires_at = row.expires_at
    if (
        row.sensitivity == "high"
        and expires_at
        and expires_at.replace(tzinfo=None) <= naive_utc_now()
    ):
        return None
    return row


async def live_versions_by_ids(org: str, namespace: str, ids: list[str]) -> dict[str, int]:
    """The newest version of each of `ids` the caller reads by id in `namespace` now, in
    one statement; an id `readable_by_id` finds no row for is absent. Nothing of a row
    is served, so no read receipt and no sensitive-read audit is recorded."""
    import server.memory.store as memory_repo

    return await memory_repo.versions_by_ids(org, namespace, ids, scope=request_scope())


async def rows_by_keys(org: str, namespace: str, keys: list[str]) -> list[Any]:
    """The row of each of `keys` the caller reads in `namespace`, whichever agent, user
    or session wrote it, in one read: the row `memory.bulk_get` answers under the
    wildcard agent, inside the request's read scope. A key with no such row is absent.
    No receipt, audit row or exposure is recorded: the caller records what it serves."""
    import server.memory.store as memory_repo

    wide = memory_repo.Identity(org=org, namespace=namespace, agent="*")
    return await memory_repo.get_many_by_keys(wide, keys, scope=request_scope())


# The namespace's own rows: those stored under no user and no session.
_NAMESPACE_OWN = ReadFilters(scope="own_session", user_id=SENTINEL, session_id=SENTINEL)


async def namespace_rows_by_keys(org: str, namespace: str, keys: list[str]) -> list[Any]:
    """The served row of each of `keys` the namespace itself holds, under no user and no
    session, whichever agent wrote it, picked as `rows_by_keys` picks one. The request's
    read scope does not narrow it, so its answer is the same for every caller. A key held
    only by a user's or a session's row, by a row graded `high`, or by a row no read
    serves (a pending proposal) is absent. No receipt, audit row or exposure is
    recorded: the caller serves no value."""
    import server.memory.store as memory_repo

    wide = memory_repo.Identity(org=org, namespace=namespace, agent="*")
    rows = await memory_repo.get_many_by_keys(
        wide, keys, scope=_NAMESPACE_OWN, exclude_high_sensitivity=True
    )
    return [row for row in rows if row.status in SERVED_STATUSES]


async def namespace_head_versions(
    org: str, namespace: str, keys: list[str]
) -> dict[str, tuple[int, bool]] | None:
    """The version of the row `namespace_rows_by_keys` answers for each of `keys`, and
    whether a redaction rewrote it at that version, read with no part of its value: a
    row at a version read before, and not redacted, serves the value it served then.
    None under the Postgres authority (`head_versions_by_keys`): read the rows with
    `namespace_rows_by_keys`."""
    import server.memory.store as memory_repo

    # The same arguments as `namespace_rows_by_keys`: the two locate the same row.
    wide = memory_repo.Identity(org=org, namespace=namespace, agent="*")
    rows = await memory_repo.head_versions_by_keys(
        wide, keys, scope=_NAMESPACE_OWN, exclude_high_sensitivity=True
    )
    if rows is None:
        return None
    return {
        str(r["memory_key"]): (int(r["version"]), bool(r["redacted"]))
        for r in rows
        if r["status"] in SERVED_STATUSES
    }


async def handle_memory_get(
    input: MemoryGetInput, *, fallback_at_once: bool = False
) -> MemoryGetOutput:
    """memory.get. `fallback_at_once` is the op's: on ClickHouse it reads the any-agent row
    beside the own row and leaves that read running after an own-row hit, which a caller in
    process that bounds and awaits its reads must not have (`_point_lookup`)."""
    from server.operations import read_projection

    input = _within_read_scope(input)
    instants = past_time.instants_of(
        "memory.get",
        known_as_of=input.known_as_of,
        as_of=input.as_of,
        # the validator took a decimal string to an int
        version=None if input.version is None else int(input.version),
        stated_dates_only=input.stated_dates_only,
        todays={
            "follow": input.follow,
            "if_version": input.if_version is not None,
            "include_recall_breakdown": input.include_recall_breakdown,
            "include_shared": input.include_shared,
            "include_embedding_models": input.include_embedding_models,
            "with_entity_types": input.with_entity_types,
        },
    )

    # Resolve the field whitelist before the read so an unknown name is a 422 that cost no
    # statement; None = every field.
    keep = read_projection.resolve(
        MemoryGetOutput,
        list(input.fields or []),
        always=read_projection.GET_ALWAYS if instants is None else read_projection.GET_AT_ALWAYS,
    )
    if instants is not None:
        out = await _memory_get_at(input, instants)
        out._projection = keep
        return out
    from server.core.ch import own_write_reads

    with own_write_reads():  # the value a set/update just wrote
        out = await _handle_memory_get(input, fallback_at_once=fallback_at_once)
    out._projection = keep
    if out.found and not out.unchanged:  # an unchanged poll exposes no body
        from server.memory.app.query import _record_read_exposure

        _record_read_exposure("memory.get", input, [input.memory_key])
    return out


async def handle_memory_get_op(input: MemoryGetInput) -> MemoryGetOutput:
    """The memory.get op: `_memory_get_op`, with what it covered when it read the present
    (`present_read_coverage`)."""
    out = await _memory_get_op(input)
    if out.coverage is None:
        out.coverage = present_read_coverage(int(out.found))
    return out


async def _memory_get_op(input: MemoryGetInput) -> MemoryGetOutput:
    """`handle_memory_get`, and for a key the namespace holds no row of, the caller's own
    private note under it, else where it looked (`searched`). Only the op answers a note:
    a handler that reads a team's row in process never gets one."""
    out = await handle_memory_get(input, fallback_at_once=True)
    if out.found:
        return out
    another_time = any(v is not None for v in (input.as_of, input.known_as_of, input.version))
    notes: NotesRead = ""
    if not another_time and input.agent != "*":
        unread = MemoryGetOutput(found=False)
        note = await private_notes.beside("memory.get", functools.partial(_own_note, input), unread)
        if note is not None:
            # For a person who has none too: the team's ledger shows the budget of each call.
            # Last: the read of a note notes the shape of its own kind.
            note_budget_shape("private")
            if note.found:
                return note
        notes = "failed" if note is unread else "read"
    told = await searched.told(
        "memory.get", input.org, input.namespace, [input.namespace], notes=notes
    )
    if told.own != told.team:
        # The team's ledger does not say that this caller has notes to read.
        request_work.file_in(input.org, SENTINEL)
    out.searched = told.own
    return out


async def _own_note(input: MemoryGetInput) -> MemoryGetOutput | None:
    """The caller's private note about `input.namespace` under the key, read in their own
    namespace, where this call's rows are then filed; not `found` for a person who has none
    under it, None for a caller the notes are not for."""
    to = await private_notes.reach(input.org, input.namespace, if_room=True)
    if to is None:
        return None
    none = MemoryGetOutput(found=False)
    if not await private_notes.holds(to):
        return none
    heads = await private_notes.heads(input.org, to.home, [input.memory_key], team=to.team)
    if not heads:
        return none
    identity = {"agent": heads[0]["agent"], "user_id": SENTINEL, "session_id": SENTINEL}
    note = await handle_memory_get(input.model_copy(update={"namespace": to.home, **identity}))
    if not note.found:
        return none
    request_work.file_in(input.org, to.home)
    # An unchanged poll carries no tags to tell a private note by.
    note.private, note.private_to, note.namespace = True, to.team, to.home
    return note


async def _memory_get_at(input: MemoryGetInput, instants: Instants) -> MemoryGetOutput:
    """memory.get for another time: the answer comes from the key's version history. It
    leaves the receipt, the sensitive-read audit row and the exposure-ledger row a read
    leaves, and nothing else."""
    if input.memory_key.startswith("chunk:"):
        raise PastTimeUnsupportedError(
            "memory.get cannot answer for another time for a chunk key: a chunk keeps "
            "no version history. Send the key without the time field."
        )
    read = await past_time.read_keys(
        input.org,
        input.namespace,
        (input.agent, input.user_id, input.session_id),
        [input.memory_key],
        instants,
        stated_dates_only=input.stated_dates_only,
    )
    answer = read.answers[input.memory_key]
    row = answer.row
    if answer.serves_value and row is not None:
        from server.memory.app.query import _record_read_exposure
        from server.memory.app.read_receipts import note_row

        if answer.high:
            await past_time.audit_high_reads(
                input.org, input.namespace, input.agent, [(input.memory_key, row)]
            )
        note_row(row, high=answer.high)
        _record_read_exposure("memory.get", input, [input.memory_key])
    return past_output(answer, read.coverage)


async def _audit_sensitive_get(input: MemoryGetInput, row: MemoryRow) -> None:
    if str(getattr(row, "sensitivity", "") or "") == "high":
        from server.observability import audit as _audit

        note_budget_shape("audited")
        await _audit.emit(
            "memory.sensitive_read",
            org=input.org,
            namespace=input.namespace,
            # The reader, from the token: a bulk or wildcard read names no agent.
            actor=writer_actor(input.agent),
            subject={
                "memory_key": input.memory_key,
                "memory_id": str(row.memory_id),
                **audit_label.subject_field(row),
            },
        )


_NAMES_FIELDS: Final = frozenset({"names_replaced", "names_replaced_more"})


def _serves_names(input: MemoryGetInput) -> bool:
    return not input.fields or not _NAMES_FIELDS.isdisjoint(input.fields)


def _prepare_names(input: MemoryGetInput) -> None:
    """Have the list of replaced decisions built beside the row's read."""
    if _serves_names(input):
        names_replaced.prepare(input.org, input.namespace)


async def _names_replaced(input: MemoryGetInput, row: MemoryRow) -> names_replaced.RowMarks:
    if not _serves_names(input):
        return names_replaced.RowMarks()
    return await names_replaced.row_marks(input.org, row, op="memory.get")


async def _counted_row(row: MemoryRow, *, followed: bool) -> MemoryRow:
    """`row` with the usage totals `memory.get` serves; nothing else in its gather reads a
    counter."""
    import server.memory.store as memory_repo

    if followed:
        return row  # a followed canonical carries its totals
    if not reads_usage_totals():
        return row  # a Postgres head carries its folded counters
    [counted] = await memory_repo.overlay_usage_totals_many([row])
    return counted


async def _recall_breakdown_rows(
    input: MemoryGetInput, row: MemoryRow
) -> list[dict[str, Any]] | None:
    """The recall breakdown's rows, keyed on the key's live rows inside the reader's
    scope: an agent read puts its event on the newest copy of the key in its own scope,
    which need not be the row this read resolved. A reader narrowed to one user never
    counts another's copy. None without the breakdown, or when the read failed."""
    if not input.include_recall_breakdown:
        return None
    from server.memory.store.served import served_by_agent

    try:
        return await served_by_agent(row.org, row.namespace, row.memory_key, scope=request_scope())
    except Exception as e:  # noqa: BLE001 — the served figures are optional detail on memory.get
        degradations.partial("memory.get", "served_unread", e)
        log.warning("served lookup failed (non-fatal): %s", e)
        return None


async def _handle_memory_get(
    input: MemoryGetInput, *, fallback_at_once: bool = False
) -> MemoryGetOutput:
    import server.memory.store as memory_repo

    # Chunk-prefixed keys come from memory.search chunk hits; route to
    # loom.memory_chunks (with ±1 neighbors), not loom.memory.
    if input.memory_key.startswith("chunk:"):
        return await _get_chunk_with_neighbors(input)

    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    _prepare_names(input)
    row = await _point_lookup(identity, input, fallback_at_once=fallback_at_once)
    if row is None:
        return await _get_miss(identity, input.memory_key)

    # `follow` serves the canonical a duplicate points to.
    resolved_from: str | None = None
    if input.follow:
        from server.memory.app.query import follow_duplicate

        row, resolved_from = await follow_duplicate(input, row)

    # The caller holds this version already; say so and stop.
    # No body, no sensitive-read audit (nothing was read out), no breakdown. The class is
    # named as the full answer names it, so the fence reads a copied row's type as copied.
    if input.if_version is not None and int(row.version or 0) == int(input.if_version):
        return MemoryGetOutput(
            found=True,
            unchanged=True,
            memory_id=str(row.memory_id),
            version=row.version,
            memory_type=row.memory_type,
            updated_at=getattr(row, "updated_at", None) or row.created_at,
            pinned=bool(getattr(row, "pinned", False)),
            source_class=fenced_class(row.source_class),
        )

    await _audit_sensitive_get(input, row)

    # content_sha256 isn't stored on loom.memory; compute from canonical
    # JSON so the wire shape matches the SDK precondition.
    sha = served_content_sha256(row.value)
    from server.memory.app.read_receipts import note_row

    note_row(row)  # past the unchanged poll: this answer carries the row
    from server.memory.app.query import _canonical_keys_for_rows

    canonical = await _canonical_keys_for_rows(input.org, input.namespace, [row])
    duplicate_of = duplicate_of_shown(row, canonical.get(input.memory_key))
    from server.memory.app.code_link_reads import head_of
    from server.memory.app.event_ref_reads import events_of
    from server.memory.app.instructions import instruction_refs_of
    from server.memory.app.served_superseded import shown_successors

    wants_events = not input.fields or "events" in input.fields
    wants_refs = not input.fields or "instruction_refs" in input.fields
    # A decision's use guidance reads the row's upstream state.
    wants_upstream = (
        not input.fields
        or "upstream_changes" in input.fields
        or (row.memory_type == "decision" and "use_guidance" in input.fields)
    )

    async def code_states() -> dict[str, CodeStateOut]:
        if not (wants_states(input.fields) or wants_dependencies(input.fields)):
            return {}
        return await read_states("memory.get", input.org, [row], within_s=None)

    async def events() -> list[EventRef]:
        return await events_of(input.org, head_of(row)) if wants_events else []

    async def instruction_refs() -> list[InstructionRef]:
        if not wants_refs:
            return []
        return await instruction_refs_of(
            input.org, row.namespace, str(row.memory_id), sha, op="memory.get"
        )

    async def upstream() -> RowUpstream:
        if not wants_upstream:
            return RowUpstream([], 0)
        return await upstream_changes(input.org, row, scope=request_scope(), op="memory.get")

    (
        successors,
        states,
        served_events,
        refs,
        (upstream_read, replaced, counted, agent_rows),
        trust,
    ) = await asyncio.gather(
        shown_successors(input.org, input.namespace, [row]),
        code_states(),
        events(),
        instruction_refs(),
        # Nested: `gather` is typed for six awaitables at most.
        asyncio.gather(
            upstream(),
            _names_replaced(input, row),
            _counted_row(row, followed=resolved_from is not None),
            _recall_breakdown_rows(input, row),
        ),
        row_trust(
            input.org,
            row,
            input.fields,
            with_reviews=input.include_reviews,
            guidance_op="memory.get",
        ),
    )
    recall_by_agent: list[_RecallByAgent] = []
    served: dict[str, Any] = {}
    if agent_rows is not None:
        served = served_totals(agent_rows, counted.recall_count, counted.last_recalled_at)
        recall_by_agent = [
            _RecallByAgent(agent=str(r["agent"]), count=int(r["n_30d"]), last_at=r["last_at"])
            for r in sorted(agent_rows, key=lambda r: -int(r["n_30d"]))
            if int(r["n_30d"]) > 0
        ]
    out = row_output(
        counted,
        sha=sha,
        canonical_key=(
            str(row.memory_key) if resolved_from is not None else canonical.get(input.memory_key)
        ),
        duplicate_of=duplicate_of,
        superseded_by=successors.get(str(row.memory_id), ""),
        events=served_events,
        resolved_from=resolved_from,
        conflict_verdict=verdict_from_status(row.status, duplicate_of),
        recall_by_agent=recall_by_agent,
        instruction_refs=refs,
        upstream_changes=upstream_read.changes,
        upstream_changes_more=upstream_read.more,
        names_replaced=list(replaced.marks),
        names_replaced_more=replaced.more,
        label=await labels.view_of(input.org, row),
        **served,
    )
    set_states([out], states)
    set_dependencies(out, states)
    apply_row_trust(out, trust, upstream_state=upstream_read.state)
    await asyncio.gather(
        mark_protected(input.org, [(out, row)]), _read_flagged_fields(input, row, sha, out)
    )
    return out


async def _read_flagged_fields(
    input: MemoryGetInput, row: MemoryRow, sha: str, out: MemoryGetOutput
) -> None:
    """The fields memory.get answers only when a flag asks, each from one more keyed read
    about the row it serves; the reads run at once."""

    async def embedding_models() -> None:
        # The vectors of the served row's own key, under the identity the read resolved,
        # that are of its text.
        out.embedding_models = await vector_models(
            input.org, row.namespace, key_in_namespace(row), sha
        )

    async def shared() -> None:
        # Keyed as memory.demote keys the copy it removes: the namespace and the key.
        copy = await fetch_shared(input.org, row.namespace, str(row.memory_key))
        out.shared = copy is not None and copy["tombstoned_at"] is None

    reads: list[Awaitable[None]] = []
    # None read for a field list that leaves its field out.
    if input.include_embedding_models and (not input.fields or "embedding_models" in input.fields):
        reads.append(embedding_models())
    if input.include_shared:
        reads.append(shared())
    if input.with_entity_types and (not input.fields or "entity_types" in input.fields):
        reads.append(_read_entity_types(out, input.org, row, op="memory.get"))
    await gather_or_cancel(*reads)


async def _read_entity_types(
    out: MemoryGetOutput | MemoryGetByIdOutput, org: str, row: MemoryRow, *, op: str
) -> None:
    """`out.entity_types`: the served type of each entity of `row.entities` that has one,
    in the namespace that holds the row, from one vote (`facts.memory_entity_types`)."""
    from server.memory.app.facts import memory_entity_types

    entities = public_entities(row.entities)
    out.entity_types = await memory_entity_types(org, row.namespace, entities, op=op)
    out._entity_types_read = True


async def handle_memory_pin_op(input: MemorySetInput) -> MemorySetOutput:
    """memory.pin over the wire: its label is computed as memory.set's is
    (`write.handle_memory_set_op`)."""
    return await handle_memory_pin(input, labelled=True)


async def handle_memory_pin(input: MemorySetInput, *, labelled: bool = False) -> MemorySetOutput:
    """Explicit-save variant. Forces `pinned=True`; otherwise shares the
    `memory.set` write path, `labelled` as it takes it."""
    input.pinned = True
    return await handle_memory_set(input, op=MEMORY_PIN, retry_what="the pin", labelled=labelled)


async def handle_memory_unpin(input: MemoryUnpinInput) -> MemoryUnpinOutput:
    """Lift a pin by writing one full carried-forward RMT version row."""
    import server.memory.store as memory_repo

    ch = get_client()
    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    # The caller's user's rows only, as memory.delete reads them: another user's newer
    # row of the key neither hides the caller's own nor is unpinned in its place.
    scope = user_scope(input.user_id)
    if scope is None:
        return MemoryUnpinOutput(unpinned=False, reason="not_found")
    # The version the caller is served under the target or its derived shadow, its own
    # writes included; a version it is not served answers as a missing key.
    own = writer_actor() or ""
    existing = (
        await labels.key_pair(identity, input.memory_key, scope=scope, own_actor=own)
    ).served
    if existing is None and identity.agent != "*":
        existing = (
            await labels.key_pair(
                identity.model_copy(update={"agent": "*", "session_id": "*"}),
                input.memory_key,
                scope=scope,
                own_actor=own,
            )
        ).served
        if existing is not None and not same_user(existing, identity):
            existing = None
    if existing is None:
        return MemoryUnpinOutput(unpinned=False, reason="not_found")
    assert_own_row(existing, op="memory.unpin")
    # Read again and written under the key's lock, as a pin and a resolver write are: a
    # retirement landing between the read and the unpinned copy would be written over.
    from server.memory.store.key_write_lock import key_lock_for

    async with key_lock_for(
        input.org,
        existing.namespace,
        existing.agent,
        existing.user_id,
        existing.session_id,
        existing.memory_key,
        what="the unpin",
        operation="memory.unpin",
    ):
        head = await memory_repo.get_by_id(
            str(existing.memory_id),
            org=input.org,
            namespace=naming.target_of(existing.namespace),
            scope=WHOLE_NAMESPACE,
            fresh=True,
            strong=True,
            own_actor=own,
        )
        if head is None:
            return MemoryUnpinOutput(unpinned=False, reason="not_found")
        if not bool(getattr(head, "pinned", False)):
            return MemoryUnpinOutput(
                unpinned=False, reason="not_pinned", memory_id=str(head.memory_id)
            )
        version = version_over(head)
        row = memory_repo.build_memory_version_row(
            head, version=version, updated_at=memory_repo.written_now(), pinned=False
        )
        await memory_repo.insert_versions_over_heads([row], [head], ch=ch)
    return MemoryUnpinOutput(unpinned=True, memory_id=str(head.memory_id), version=version)


def note_webhook_shape() -> None:
    """The shape of a delete announced to a webhook: `webhook_kinds` when its tombstone,
    or an earlier write of the call, recomputed hypotheses (`lifecycle.hear_kind_changes`
    noted `kinds`), since the last shape noted is the one judged."""
    kinds = current_budget_shape() in ("kinds", "webhook_kinds")
    note_budget_shape("webhook_kinds" if kinds else "webhook")


def _removal(path: str, row: Any, body: dict[str, Any]) -> Any:
    """The governance removal of `row`'s key on `path`, filed under the identity of `row`
    (a stored row, or the identity a key was looked up under) and its target, the name the
    caller asked for whichever name the key's versions are stored under; a Postgres-held
    head writes its record in the tombstone's commit."""
    return governance_journal.removal(
        path,
        org=row.org,
        namespace=naming.target_of(row.namespace),
        body=body,
        actor=writer_actor(),
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
        in_pg_commit=pg.enabled(),
    )


async def handle_memory_delete(
    input: MemoryDeleteInput, *, expected_version: int | None = None
) -> MemoryDeleteOutput:
    """Refuse the exact live value, then carry it into a higher-version tombstone.

    The complete row remains available for history; ordinary reads exclude its
    tombstone, and later intake cannot restore the removed content.

    `expected_version` is the head its caller resolved (the forget step of
    memory.set_from_messages, and memory.apply under Postgres): the key is read under the
    call's exact identity, 409 when its live head is another version, and only the chunks of
    the removed value that no other served row of the key inside the request's read scope
    holds are retired, as memory.delete_version retires them.

    Every refusal (a 4xx: the head at another version, a lock, a row that is not the
    caller's, a memory only a person may delete) is raised before the tombstone is sent,
    so a caller reads one as nothing removed (`pipeline._refused`).
    """
    import server.memory.store as memory_repo
    from server.observability.otel import traced

    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    delete_scope = user_scope(input.user_id)
    if delete_scope is None:
        return _nothing_deleted(input.user_id)
    # The key's versions under the target and its derived shadow: the caller deletes the
    # one it is served, its own writes included, and the rest go with it unannounced.
    own = writer_actor() or ""
    with traced("ch.query.memory.precheck", op="tombstone_lookup"):
        # A strong read: a delete right after a set must not no-op on a replica lag miss.
        pair = await labels.key_pair(identity, input.memory_key, scope=delete_scope, own_actor=own)
    existing, unserved, asked = pair.served, list(pair.hidden), identity
    if existing is None and identity.agent != "*" and expected_version is None:
        # A delete names a key, not the identity that wrote it (hooks write under their own
        # agent/session; a chat client deleting the key holds another), and an exact-identity
        # miss would read as success. Look namespace-wide, over the versions served alone.
        wide = memory_repo.Identity(
            org=input.org,
            namespace=input.namespace,
            agent="*",
            user_id=input.user_id,
            session_id="*",
        )
        pair = await labels.key_pair(wide, input.memory_key, scope=delete_scope, own_actor=own)
        # '-' opens the wide form's user axis; another user's row is not ours.
        ours = [r for r in pair.hidden if same_user(r, identity)]
        existing = pair.served
        if existing is not None and not same_user(existing, identity):
            existing = None
        unserved, asked = _distinct_heads([*unserved, *ours]), wide
    held_by = None if existing is None else _identity_of(existing)
    if held_by is not None and held_by != identity:
        # A read under the wildcard agent holds one head a name, maybe another identity's:
        # the versions the delete removes with the served one are its identity's.
        pair = await labels.key_pair(held_by, input.memory_key, scope=delete_scope, own_actor=own)
    if existing is None:
        if expected_version is None and unserved:
            await _delete_unserved(unserved, asked)
        held = (
            ""
            if expected_version is not None
            else await _held_by_another_user(identity, input.memory_key, strong=True)
        )
        session = named(input.session_id, wildcard=True) if identity.agent == "*" else None
        return _nothing_deleted(input.user_id, held, session)
    if expected_version is not None:
        assert_head_at(existing, expected_version)
    _lock.assert_unlocked(existing, "delete", op="memory.delete")
    assert_own_row(existing, op="memory.delete")
    # Before the removal's record: replayed, it would delete a row this call may not. A
    # version the caller is not served stays, unnamed.
    others = list(pair.others(existing.namespace))
    await protection_gate.refuse_early([existing, *pair.admitted(others)], "delete")
    others = await protection_gate.left_to(others, "delete")
    # The version is drawn here, right before the insert: the vector retire skips rows at
    # or above it, so the later it is drawn the fewer late vector writes it leaves live.
    version = version_over(existing)
    async with _removal("memory.delete", existing, {"ids": _ids([existing, *others])}):
        await _write_tombstone_row(existing, version=version, refuse_value=True)
        try:
            await _retire_followers(
                existing,
                version=version,
                op="memory.delete",
                only_its_chunks=expected_version is not None,
            )
        finally:
            # The tombstone is in: a retry finds no live row and returns found=False, so
            # the event is recorded whatever fails while retiring what was derived from it.
            if await webhooks.announce([("memory.tombstoned", memory_change(existing, version))]):
                note_webhook_shape()
        tombstoned, downgraded = await _retire_other_names(existing, others, pair)
    return MemoryDeleteOutput(
        tombstoned=True,
        version=version,
        dependents_tombstoned=tombstoned,
        dependents_downgraded=downgraded,
    )


async def _retire_other_names(
    existing: Any, others: Sequence[Any], pair: Pair[Any]
) -> tuple[int, int]:
    """Tombstone `others`, the versions of the key's `pair` under the other name than the
    deleted `existing` that go with it, then judge the summaries that cite the key; a
    failure raises only when a version the caller is served stays."""
    left: Exception | None = None
    try:
        await tombstone_unannounced(
            others,
            trace=DELETED_LABEL_TRACE,
            op="memory.delete",
            key_retired={existing.memory_type},
        )
    except Exception as e:  # noqa: BLE001 — the summaries are judged whatever stays
        left = e
    counts = await _retire_summaries(
        existing, op="memory.delete", served=await _admits(existing.org, existing.namespace)
    )
    if left is not None:
        if pair.admitted(others):
            raise left  # reads now serve that version: the caller deletes again
        # Only hidden versions stay, for the next delete or keyed write: an error would say
        # they exist.
        log.warning(
            "memory.delete: versions the caller is not served stay: %s", error_summary(left)
        )
    return counts


async def _delete_unserved(rows: Sequence[Any], asked: Any) -> None:
    """Delete `rows`, the live versions of a key the caller is not served, for a delete
    that answers as for a missing key: inside the key's governance removal, filed under
    `asked` (the identity the key was looked up under), so a restore takes them out again.
    The summaries that cite the key and that the caller reads are left as they are, so
    nothing the caller reads says the versions existed. When the removal's record cannot
    be written nothing is removed, and when a write of the removal fails what it did not
    remove stays: either way the answer is still the missing key's (an error would tell
    the caller the key holds a version), and what stays goes with the next delete or keyed
    write. A version only a person may delete stays the same way, and no record names it."""
    try:
        rows = await protection_gate.left_to(rows, "delete")
        if not rows:
            return
        async with _removal("memory.delete", asked, {"ids": _ids(rows)}):
            gone = await tombstone_unannounced(rows, trace=DELETED_LABEL_TRACE, op="memory.delete")
            if not gone:
                governance_journal.removed_nothing()
                return
            await _retire_summaries(
                gone[0],
                op="memory.delete",
                served=await _admits(asked.org, asked.namespace),
                leave_served=True,
            )
    except Exception as e:  # noqa: BLE001 — the missing-key answer must not reveal a hidden version
        log.warning("memory.delete: versions the caller is not served stay: %s", error_summary(e))


def _ids(rows: Sequence[Any]) -> list[str]:
    """The memory ids of `rows`, each once: a revision may hold one id under both names."""
    return list(dict.fromkeys(str(r.memory_id) for r in rows))


def _identity_of(row: Any) -> Any:
    """The identity tuple of `row`, under the namespace the request names (its target)."""
    import server.memory.store as memory_repo

    return memory_repo.Identity(
        org=row.org,
        namespace=naming.target_of(row.namespace),
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
    )


def _distinct_heads(rows: Sequence[Any]) -> list[Any]:
    """`rows` without a second read of the same head (one name and identity)."""
    seen: dict[tuple[str, str, str, str], Any] = {}
    for r in rows:
        seen.setdefault((r.namespace, r.agent, r.user_id, r.session_id), r)
    return list(seen.values())


async def _admits(org: str, namespace: str) -> Callable[[Any], bool]:
    """The request's label condition of `namespace`'s target, as a test of one stored row
    (`label_scope.admits`)."""
    scope = await label_scope.scope(org, [naming.target_of(namespace)])
    return functools.partial(label_scope.admits, scope=scope)


async def tombstone_unannounced(
    rows: Sequence[Any],
    *,
    trace: str,
    op: str,
    superseded: bool = False,
    key_retired: Collection[str] = (),
) -> list[Any]:
    """Tombstone each of `rows`, live versions of a key that a keyed write or delete leaves
    behind (those under the other name than the row it stored or deleted, or those the
    caller is not served), `trace` as their source_trace. A `superseded` version, one a
    keyed write revised under the other name, takes only its vectors and chunks
    (`_retire_searched`): the key lives on, so its procedure's run ledger, its kind's
    record and the summaries that cite it stay. A deleted one takes its run ledger and
    kind record too (`_retire_followers`). Those are the key's, so they go once for each
    memory type, and not for a type in `key_retired`, whose went with the version a
    delete served. The delete judges the summaries that cite the key once every version
    of it is gone (`_retire_summaries`). No webhook or value refusal goes with them, on
    ClickHouse no audit row, and no audit row of the request takes their labels
    (`audit_label.unnoted`), so the caller learns nothing of a version it could not
    read. Each is drawn over the version read: one that moved since stays, and reads
    resolve the two names by the served version. Returns the rows tombstoned."""
    done = []
    retired = set(key_retired)
    for row in rows:
        version = version_over(row)
        # No audit row of the request names a version left behind, so none takes its label:
        # a caller's own row of a plain key is listed as with no such version.
        with audit_label.unnoted():
            try:
                await _write_tombstone_row(row, version=version, trace=trace, exact=True)
            except AdmissionContendedError:
                continue
            done.append(row)
            if superseded or row.memory_type in retired:
                await _retire_searched(row, version=version)
            else:
                retired.add(row.memory_type)
                await _retire_followers(row, version=version, op=op)
    if done:
        log.debug("label pair: %d version(s) tombstoned unannounced", len(done))
    return done


async def handle_memory_delete_version(
    input: MemoryDeleteVersionInput,
) -> MemoryDeleteVersionOutput:
    """Tombstone one version of a key under this exact identity, or nothing when the row
    under it has moved on. Conditional writes of the key wait for the key lock (under
    Postgres, those of this process; the commit's head recheck orders another replica's). A
    plain write takes none: one that committed after the version check is put back above the
    tombstone here, and one still in flight lands above it: on ClickHouse it lifts itself
    (`write_fence`); under Postgres a tombstone it did not read refuses its commit and it
    starts over above it (`pg_memory.write_recheck`), and the check reads the key's history
    once ClickHouse holds every row of the key committed (`_history_in_clickhouse`).
    Either way the write after the named version stays.

    `withdraw_version` writes the same tombstone, check and removal record and records no
    refusal of the removed text. It answers 503 `rollout_incomplete` until every live
    replica reads a check's choice (`WITHDRAWAL_MIGRATION`); a delete never waits."""
    import server.memory.store as memory_repo

    if input.agent == "*":
        raise ValidationError("memory.delete_version needs a concrete agent, not '*'")
    # Cached: a caller withdrawing many copies sends one call per row. A replica a release
    # behind does not read a check's choice, so its recovery of this withdrawal's check
    # would record a refusal, which nothing lifts.
    if input.withdraw_version:
        await machines.require_fleet_cached(WITHDRAWAL_MIGRATION)
    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    try:
        async with key_write_lock.key_write_locks.hold(
            input.org,
            input.namespace,
            input.agent,
            input.user_id,
            input.session_id,
            input.memory_key,
        ):
            return await _delete_version_locked(input, identity)
    except _DeleteDeferred:
        # Written once the key lock is released: the insert may wait out the same outage.
        await _audit_deferred(input)
        raise


async def _delete_version_locked(
    input: MemoryDeleteVersionInput, identity: Identity
) -> MemoryDeleteVersionOutput:
    """`handle_memory_delete_version` under the key lock."""
    import server.memory.store as memory_repo

    existing = await memory_repo.get_by_key(
        identity, input.memory_key, fresh=True, strong=True, scope=request_scope()
    )
    if existing is None:
        # A retry of a delete of this version whose check is owed (it answered 503)
        # runs the check now and answers as the delete would have.
        ident = (
            input.org,
            input.namespace,
            input.agent,
            input.user_id,
            input.session_id,
            input.memory_key,
        )
        # The lookup names this call's choice. A check of the other choice is another
        # removal's, left to its own retry or the worker: until it has run, this call
        # answers as a read of the key does, which finds no row. So a caller that asked
        # for a refusal is never told its text is refused when the open check records none.
        find = pg_delete_checks.find_open if pg.enabled() else memory_repo.find_delete_check
        check = await find(
            *ident, checked=int(input.version), refuse_value=not input.withdraw_version
        )
        if check is not None and not check["done"]:
            try:
                answer = await rerun_delete_check(check)
            except Exception as e:  # still owed: the next retry or the worker runs it
                raise _check_deferred(e) from e
            if answer is not None:
                return answer
        return MemoryDeleteVersionOutput(tombstoned=False, found=False)
    # The call's audit row, a deferred one too, names the row it acts on to its readers.
    audit_label.note(existing)
    if existing.version != input.version:
        return MemoryDeleteVersionOutput(tombstoned=False, reason="version_changed")
    _lock.assert_unlocked(existing, "delete", op="memory.delete_version")
    assert_own_row(existing, op="memory.delete_version")
    await protection_gate.refuse_early([existing], "delete")  # as handle_memory_delete does
    version = version_over(existing)
    # The check this delete owes after its tombstone, recorded first: when the check
    # cannot run now, a retry or the delete_version_check worker runs it, so a write it
    # would have found is never left under the tombstone. A record whose insert failed
    # leaves nothing to run, but one that timed out can still commit: it answers the
    # same 503, and a retry or the worker finishes that delete. Under Postgres the
    # tombstone's commit inserts the check's job instead, so both land or neither does.
    # The check holds the caller's choice, which a tombstone its recovery writes reads.
    check = {
        "org": existing.org,
        "namespace": existing.namespace,
        "agent": existing.agent,
        "user_id": existing.user_id,
        "session_id": existing.session_id,
        "memory_key": existing.memory_key,
        "checked": int(input.version),
        "tombstone": version,
        "checked_state_sha256": checked_state_sha256(existing),
        "refuse_value": not input.withdraw_version,
    }
    owed = check if pg.enabled() else None
    body: dict[str, Any] = {"ids": [existing.memory_id], "version": int(input.version)}
    if input.withdraw_version:
        body["withdrawn"] = True  # the record says the removal refused no text
    # The recovery and the check run inside the removal too: a tombstone the recovery
    # writes commits the record, and what the check retires goes as quorum writes.
    async with _removal("memory.delete_version", existing, body):
        try:
            if owed is None:
                await memory_repo.record_delete_check(check, done=False)
            # `exact`: a withdrawal takes no forget fence, so the head compare under the
            # key fence is asked for by name, not left to follow from the refusal.
            await _write_tombstone_row(
                existing,
                version=version,
                trace=_own_trace(check),
                refuse_value=check["refuse_value"],
                exact=True,
                owed=owed,
            )
        except AdmissionContendedError:
            # The tombstone was refused before it was sent: reconcile the newer head rather
            # than treat it as an uncertain insert. Under Postgres the refused commit took
            # the check's job with it, so a tombstone written now owes one.
            try:
                answer = await rerun_delete_check(check, owes_job=owed is not None)
            except Exception as e:  # a recorded check must remain owed on an uncertain result
                raise _check_deferred(e) from e
            if answer is None or not answer.tombstoned:
                governance_journal.removed_nothing()  # the key moved on, or was erased
            return answer or MemoryDeleteVersionOutput(tombstoned=False, found=False)
        except GovernanceOutboxUnavailable:  # its record was refused: nothing was written
            raise
        except Exception as e:  # a retry finishes it, or the worker once the check is recorded
            raise _check_deferred(e) from e
        try:
            try:
                return await finish_delete_check(existing, check)
            except AdmissionContendedError:
                # A write since refused the check's copy-back: the check runs once more.
                return await finish_delete_check(existing, check)
        except Exception as e:  # a retry or the worker finishes the recorded check
            raise _check_deferred(e) from e


async def _audit_deferred(input: MemoryDeleteVersionInput) -> None:
    """The op's audit row for a call that answers the deferred 503. The transport writes one
    only for a call that succeeds, and the delete may stand once a retry or the worker runs
    its check: the row names the call as the transport would, its outcome `deferred`. The
    worker that finishes it writes none; a retry is its own call with its own row. Best
    effort, as every audit row is (it goes to the ClickHouse that just failed). Never
    raises."""
    from server.core.logging_config import request_id_var
    from server.observability import audit

    auth = current_auth()
    await audit.emit(
        "memory.delete_version",
        org=input.org,
        namespace=input.namespace,
        actor=auth.subject if auth is not None else "anonymous",
        subject={**audit.input_subject(input), "outcome": "deferred"},
        request_id=request_id_var.get() or "",
    )


class _DeleteDeferred(BackendUnavailableError):
    """The 503 of a delete that did not finish (`_check_deferred`)."""


def _check_deferred(e: Exception) -> _DeleteDeferred:
    """The 503 of a delete that did not finish: its check record, its tombstone, the check
    after it, or a retry's run of an owed check failed. A recorded check stays owed."""
    degradations.partial("memory.delete_version", "check_deferred", e)
    log.warning("memory.delete_version: the delete did not finish: %s", e)
    return _DeleteDeferred(
        "the delete did not finish; a retry finishes it, or the background worker once its "
        "check is recorded"
    )


async def finish_delete_check(
    existing: Any,
    check: dict[str, Any],
    *,
    tombstone: int | None = None,
    deadline: float | None = None,
) -> MemoryDeleteVersionOutput:
    """The check memory.delete_version owes after its tombstone (the recorded one, or
    `tombstone` when recovery wrote it again), and its answer: when the key moved on
    (`_key_moved_on`) nothing derived is retired; otherwise the delete stands and what
    `existing` (the removed version) derived retires. The recorded check is then marked
    done. A retry and the delete_version_check worker run it again for a delete whose own
    run failed or was not marked done; a run under a narrower read scope than an earlier one
    (the worker's) retires again a chunk that run put back for a row outside it. `deadline`
    bounds the wait for ClickHouse (`_history_in_clickhouse`)."""
    checked = int(check["checked"])
    tombstone = int(check["tombstone"]) if tombstone is None else tombstone
    # Not for the delete's own tombstone: `_after_checked` sets it aside, and one whose
    # flush went unanswered stays owed under its writer's lease past this wait's budget.
    await _history_in_clickhouse(existing, except_version=tombstone, deadline=deadline)
    moved_on = await _key_moved_on(
        existing, checked=checked, tombstone=tombstone, withdrawn=not refuses(check)
    )
    if moved_on is not None:
        answer = moved_on
    else:
        # The reply counts the summaries the caller reads, as memory.delete's does.
        tombstoned, downgraded = await _retire_derived(
            existing,
            version=tombstone,
            op="memory.delete_version",
            only_its_chunks=True,
            served=await _admits(existing.org, existing.namespace),
        )
        answer = MemoryDeleteVersionOutput(
            tombstoned=True,
            version=tombstone,
            dependents_tombstoned=tombstoned,
            dependents_downgraded=downgraded,
        )
        # Here, where every finish of the delete passes (the call itself, a retry of
        # a deferred one, the delete_version_check worker).
        if await webhooks.announce([("memory.tombstoned", memory_change(existing, tombstone))]):
            note_webhook_shape()
    try:
        await _close_check(check)
    except Exception as e:  # noqa: BLE001 — a check left open runs again
        log.warning("memory.delete_version: the check ran but was not marked done: %s", e)
    return answer


async def rerun_delete_check(
    check: dict[str, Any],
    *,
    deadline: float | None = None,
    owes_job: bool = False,
) -> MemoryDeleteVersionOutput | None:
    """Run an owed check (the caller holds the key lock) and answer as its delete would
    have, or close it and answer None when the removed version was erased since. When the
    tombstone is missing from the key's history (its insert failed), the check runs against
    another tombstone of this same delete (a retry's), or writes one when nothing came
    after the removed version, at a new version so the namespace's watermark moves, or
    otherwise answers how the key moved on. An insert that timed out can still commit: it
    lands aimed at the same version and counts as this same delete (`_key_moved_on`). A
    tombstone the other choice wrote over that version, a withdrawal's for a delete or a
    delete's for a withdrawal, is never this check's (`_own_trace`, `_after_checked`).
    `deadline` bounds the waits for ClickHouse (`_history_in_clickhouse`). `owes_job`,
    under Postgres only: no job of the check exists, so a tombstone written here commits
    one; a retry and the worker run a check whose job exists."""
    import server.memory.store as memory_repo

    checked, tombstone = int(check["checked"]), int(check["tombstone"])
    ident = (check["agent"], check["user_id"], check["session_id"])
    # Before the first history read: the removed version or the tombstone may still be
    # unpublished, and either one missing would close the check or misread it.
    await _history_in_clickhouse(check, deadline=deadline)
    rows = await memory_repo.fetch_version_rows(
        check["org"],
        check["namespace"],
        [(check["memory_key"], checked), (check["memory_key"], tombstone)],
        sequential=True,
    )
    mine = {r.version: r for r in rows if (r.agent, r.user_id, r.session_id) == ident}
    removed = mine.get(checked)
    committed = mine.get(tombstone)
    own = _own_trace(check)
    if committed is not None and (committed.tombstoned_at is None or committed.source_trace != own):
        committed = None
    if committed is not None:
        # History can lose the checked state to a same-version collision. The
        # committed tombstone carries the content this deletion actually removed.
        removed = committed.model_copy(update={"version": checked, "tombstoned_at": None})
    # A retry and the worker run the check outside the delete's own block, whose removal its
    # first call recorded: the tombstone the check writes again, the copy it writes back,
    # what it retires and its done row go on that removal's path, as quorum writes.
    with governance_journal.journalled_by("memory.delete_version"):
        if removed is None:
            await _close_check(check)
            return None
        if committed is None:
            recovered = await _recover_missing_tombstone(
                removed, check, tombstone, owes_job=owes_job
            )
            if isinstance(recovered, MemoryDeleteVersionOutput):
                return recovered
            tombstone = recovered
            if tombstone != int(check["tombstone"]):
                committed = await _version_row(removed, tombstone)
                if committed.tombstoned_at is None or committed.source_trace != own:
                    raise BackendUnavailableError(
                        "the recovered tombstone no longer matches its check"
                    )
                removed = committed.model_copy(update={"version": checked, "tombstoned_at": None})
        return await finish_delete_check(removed, check, tombstone=tombstone, deadline=deadline)


def _own_trace(check: dict[str, Any]) -> str:
    """The trace of every tombstone the removal of `check` writes: its choice's marker
    over the version it removed. A check without a choice refuses (`refuses`)."""
    return delete_version_trace(check["checked"], withdrawn=not refuses(check))


async def _close_check(check: dict[str, Any]) -> None:
    """Mark `check` done once it has run to its end: ClickHouse-only's `done = 1` row, or
    under Postgres its ready jobs deleted (`pg_delete_checks.close`)."""
    import server.memory.store as memory_repo

    if pg.enabled():
        await pg_delete_checks.close(check)
    else:
        await memory_repo.record_delete_check(check, done=True)


async def _history_in_clickhouse(
    row: Any, *, except_version: int | None = None, deadline: float | None = None
) -> None:
    """Under Postgres, wait until ClickHouse holds every memory row of the key of `row`
    committed so far, so a check reads the key's whole history (`_after_checked`): a write
    answers at its commit, before its publication. Other keys' rows, and the key's rows at
    `except_version`, are not waited for. A wait that runs out (LOOM_PG_PROJECTION_WAIT_MS,
    or at `deadline`, monotonic) raises, and the check stays owed."""
    if pg.enabled():
        await pg_admission.wait_key_published(
            row_field(row, "org"),
            row_field(row, "namespace"),
            key_in_namespace(row),
            except_version=except_version,
            deadline=deadline,
        )


async def _recover_missing_tombstone(
    removed: Any, check: dict[str, Any], tombstone: int, *, owes_job: bool = False
) -> int | MemoryDeleteVersionOutput:
    """Retry known pre-send races; an uncertain send leaves the check owed. The tombstone
    written here refuses the removed text or not as the check's choice says (`refuses`: a
    check without one refuses). `owes_job`: it commits the check's job
    (`rerun_delete_check`)."""
    for _ in range(4):
        same_delete, others = await _after_checked(
            removed,
            checked=int(check["checked"]),
            tombstone=tombstone,
            withdrawn=not refuses(check),
        )
        if same_delete:
            return max(same_delete)
        if others:
            return tombstone
        expected = check.get("checked_state_sha256", "")
        if not expected or checked_state_sha256(removed) != expected:
            # No write can recover the requested full state from a numeric version.
            # Close this terminal check so it cannot starve newer recovery jobs.
            await _close_check(check)
            return MemoryDeleteVersionOutput(tombstoned=False, reason="version_changed")
        current = await _strong_head(removed)
        # A same-version collision is invisible to the history's version range.
        if not unchanged(removed, current):
            await _close_check(check)
            if current is None or current.tombstoned_at is not None:
                return MemoryDeleteVersionOutput(tombstoned=False, found=False)
            return MemoryDeleteVersionOutput(tombstoned=False, reason="version_changed")
        try:
            replacement = _above_lift_band(tombstone)
            await _write_tombstone_row(
                removed,
                version=replacement,
                trace=_own_trace(check),
                refuse_value=refuses(check),
                exact=True,
                owed=check if owes_job else None,
            )
            return replacement
        except AdmissionContendedError:
            continue
    raise AdmissionContendedError("the memory kept changing during deletion recovery")


async def _key_moved_on(
    existing: Any, *, checked: int, tombstone: int, withdrawn: bool
) -> MemoryDeleteVersionOutput | None:
    """The answer when the key moved on after the version check (`checked`), read with
    sequential consistency; None when it did not. Every tombstone of this same delete (the
    split `_after_checked` makes for its choice, `withdrawn`) is set aside, and the newest
    version left decides. A live row means `version_changed`; another remover's tombstone
    (a delete, a sweep, a dedup, a conflict resolution, or the other choice's removal of
    this version) means it removed the key, not this one (`found=False`). Either one below
    this delete's newest tombstone is written again above it (under Postgres only over
    this delete's own tombstone, `_write_above`), a tombstone stamped as this delete's own
    so the key's head is the row it removed; a head that already carries that row is
    left, and so is the other choice's tombstone, which holds the row this delete names.
    A write still in flight lands above it (`write_fence`, whose module docstring says
    how under each authority)."""
    same_delete, others = await _after_checked(
        existing, checked=checked, tombstone=tombstone, withdrawn=withdrawn
    )
    if not others:
        return None
    row = await _version_row(existing, max(others))
    gone = row.tombstoned_at is not None  # another remover took the key
    top = max([tombstone, *same_delete])
    # A copy of the other choice's tombstone under this delete's marker would read as a
    # tombstone this delete wrote, with the refusal or without it as this choice says.
    rival = gone and row.source_trace == delete_version_trace(checked, withdrawn=not withdrawn)
    if not rival and (
        row.version == top
        or (row.version < top and not (gone and await _head_carries(existing, top, row)))
    ):
        # A sweep's marker stays on the sweep's tombstone, which keeps the writes it caught.
        trace = delete_version_trace(checked, withdrawn=withdrawn) if gone else None
        await _write_above(row, tombstone=top, source_trace=trace)
    if gone:
        return MemoryDeleteVersionOutput(tombstoned=False, found=False)
    return MemoryDeleteVersionOutput(tombstoned=False, reason="version_changed")


# What a copy of a tombstone does not carry from it: its own version and write stamps, and
# the trace a copy replaces with this delete's marker.
_NOT_CARRIED = frozenset({"version", "updated_at", "tombstoned_at", "source_trace"})


async def _head_carries(existing: Any, top: int, row: Any) -> bool:
    """Version `top` of the key, this delete's newest tombstone, already carries every
    column of `row` a copy would: a copy this delete wrote back, or its own tombstone of
    the row another remover took. Then it is not copied again. What the removing write
    stamped is not the row's: the `tombstoned` status of a by-id tombstone (a sweep, dedup,
    conflict resolution) and a sweep's marker over the row's own reason."""
    import server.memory.store as memory_repo
    from server.memory.domain.expire_reasons import SWEEP_REASON_PREFIX

    head = await _find_version_row(existing, top)
    if head is None:
        return False
    skip = set(_NOT_CARRIED)
    if row.status == "tombstoned":
        skip.add("status")
    if row.expire_reason.startswith(SWEEP_REASON_PREFIX):
        skip.add("expire_reason")
    mine, theirs = (memory_repo.build_memory_version_row(r) for r in (head, row))
    return all(mine[c] == theirs[c] for c in mine if c not in skip)


async def _restore_newer_chunks(
    existing: Any, *, tombstone: int, op: str, scope: ReadFilters
) -> None:
    """Put back the chunks the removed row `existing` shares with a value search still
    serves: the key's newest value after it, and every other row of the key `scope` may
    read, since a key's memory.set chunk rows are shared by every user, agent and session
    holding it. A chunk row is named by its index and text, so a value keeping a passage at
    the same index shares the row, and its write may land after the delete's check but
    before the retire. On ClickHouse a write inserts its row before its chunks, and this
    read follows the retire, so it sees any write whose chunks it caught; under Postgres a
    first write's row may follow its chunks, so the values are read from the authority's
    heads (`served_key_rows`), the deleter's own newer head included. The values are read
    again after the restore: a delete, or a write the chunks no longer serve, that found
    them retired and left them has them retired again."""
    from server.memory.app import set_chunks as _set_chunks

    removed = _set_chunks.passage_identities(existing.value, existing.memory_type)
    if not removed:
        return  # a value of no searchable type wrote no chunks
    ch = get_client()
    key_chunks = {
        "org": existing.org,
        "namespace": existing.namespace,
        "memory_key": existing.memory_key,
        "user_id": str(existing.user_id or "-"),
    }
    try:
        shared = removed & await _served_chunks(existing, tombstone=tombstone, scope=scope)
        if not await _set_chunks.restore_set_chunks(identities=shared, ch=ch, **key_chunks):
            return
    except Exception as e:  # noqa: BLE001 — the newer row stands; its chunks only aid search
        log.warning("%s: shared chunks of %s not restored: %s", op, existing.memory_key, e)
        return
    try:
        stale = shared - await _served_chunks(existing, tombstone=tombstone, scope=scope)
    except Exception as e:  # noqa: BLE001 — unread, the restored chunks retire again
        log.warning("%s: head of %s unread: %s", op, existing.memory_key, e)
        stale = shared
    if not stale:
        return
    try:
        await _set_chunks.tombstone_set_chunks(only=stale, strong=True, ch=ch, **key_chunks)
    except Exception as e:  # noqa: BLE001 — the delete stands; the chunks only aid search
        log.warning("%s: restored chunks of %s not retired again: %s", op, existing.memory_key, e)


async def _served_chunks(
    existing: Any, *, tombstone: int, scope: ReadFilters
) -> frozenset[tuple[int, str]]:
    """The chunk identities search still serves under the key of `existing`: those of its
    own newest value after it (other than the delete's own `tombstone`), and those of every
    other row of the key that `scope` may read and search serves. A row counts when it is
    embedded too (a high row's chunks stay retired). Under Postgres the authority's heads
    hold the own newest value as well (`served_key_rows`), so no history is read."""
    import server.memory.store as memory_repo
    from server.memory.app import set_chunks as _set_chunks

    served: set[tuple[int, str]] = set()
    # Only rows inside the scope: under a token bounded to one user, whether a chunk comes
    # back must not tell the caller that another user's row holds its passage.
    for r in await memory_repo.served_key_rows(
        existing.org,
        existing.namespace,
        existing.memory_key,
        besides=(existing.agent, existing.user_id, existing.session_id),
        scope=scope,
    ):
        value = memory_repo.parse_memory_value(str(r["value"]))
        served |= _set_chunks.set_chunk_identities(
            value, str(r["memory_type"]), existing.memory_key
        )
    if pg.enabled():
        return frozenset(served)
    return frozenset(served | await _own_newer_chunks(existing, tombstone=tombstone))


async def _own_newer_chunks(existing: Any, *, tombstone: int) -> frozenset[tuple[int, str]]:
    """The chunk identities of the key's newest value after `existing` under its own
    identity (other than the delete's own `tombstone`) when search serves it."""
    from server.memory.app import set_chunks as _set_chunks

    # Either choice's tombstone of the version is the same removal to a chunk read.
    same_delete, others = await _after_checked(
        existing, checked=int(existing.version), tombstone=tombstone, withdrawn=None
    )
    if not others or max(same_delete, default=0) > max(others):
        return frozenset()  # nothing after it, or this delete's own tombstone on top
    newer = await _version_row(existing, max(others))
    if newer.tombstoned_at is not None:
        return frozenset()
    if not is_embedded(newer.memory_type, newer.sensitivity):
        return frozenset()
    return _set_chunks.set_chunk_identities(newer.value, newer.memory_type, newer.memory_key)


async def _after_checked(
    existing: Any, *, checked: int, tombstone: int, withdrawn: bool | None
) -> tuple[list[int], list[int]]:
    """The key's committed versions above `checked` under the identity of `existing`, read
    with sequential consistency, other than the delete's own `tombstone`: the other
    tombstones of this same delete (aimed at `checked`: a late or retried insert of it, or a
    copy it wrote back), and the rest. A check reads it after `_history_in_clickhouse`.

    `withdrawn` is the delete's choice, and only that choice's tombstones are its own. One
    the other choice wrote over `checked` is another remover's while none of its own is
    in: a delete then answers `found=False` and never says a withdrawal's tombstone
    refused the text, and a withdrawal never says a delete's refused none. Beside a
    tombstone of its own it is set aside, so each removal stands and retires what the
    version derived. None counts either choice's as the same removal of the version."""
    import server.memory.store as memory_repo

    key = {
        "agent": existing.agent,
        "user_id": existing.user_id,
        "session_id": existing.session_id,
        "memory_key": existing.memory_key,
        "version": checked,
    }
    committed = await memory_repo.versions_above(existing.org, existing.namespace, [key])
    above = committed.get(
        (existing.agent, existing.user_id, existing.session_id, existing.memory_key), []
    )
    own: list[int] = []
    rival: list[int] = []
    others: list[int] = []
    for v, deleted, target, _sha, by_withdrawal in above:
        if not deleted or target != checked:
            others.append(v)
        elif withdrawn is None or by_withdrawal == withdrawn:
            own.append(v)
        else:
            rival.append(v)
    return [v for v in own if v != tombstone], (others if own else others + rival)


async def _find_version_row(existing: Any, version: int) -> Any | None:
    """Version `version` of the key under the identity of `existing`, read with sequential
    consistency; None when it is not committed."""
    import server.memory.store as memory_repo

    ident = (existing.agent, existing.user_id, existing.session_id)
    rows = await memory_repo.fetch_version_rows(
        existing.org, existing.namespace, [(existing.memory_key, version)], sequential=True
    )
    return next((r for r in rows if (r.agent, r.user_id, r.session_id) == ident), None)


async def _version_row(existing: Any, version: int) -> Any:
    """`_find_version_row` for a version a listing just saw committed."""
    row = await _find_version_row(existing, version)
    if row is None:
        raise RuntimeError(f"version {version} of {existing.memory_key!r} was listed, not read")
    return row


def _above_lift_band(tombstone: int) -> int:
    """A version drawn on this process's clock, but above the band the write fence lifts
    writes into over `tombstone` (`write_fence.LIFT_BAND_NS`), so it cannot tie with one
    when another process's clock put the tombstone ahead of this one."""
    from server.memory.app import write_fence

    return max(next_version(), tombstone + write_fence.LIFT_BAND_NS + 1)


async def _write_above(row: Any, *, tombstone: int, source_trace: str | None = None) -> None:
    """`row` written again above `tombstone` (`_above_lift_band`), `source_trace` replacing
    its own when given. Under Postgres a write below the head never becomes the head, so
    `row` is copied only when the head is the tombstone itself, and only over that very
    head: a write landing since refuses the copy (`ADMISSION_CONTENDED`)."""
    import server.memory.store as memory_repo

    if not pg.enabled():
        copy = _copy_above(row, tombstone, source_trace)
        await insert_memory_versions([copy], ch=get_client())
        # Over this delete's tombstone, as under Postgres `insert_versions_over_heads`
        # hears it: an experiment counts again, a hypothesis is live over no live row.
        await hear_new_rows([copy])
        return
    head = await _strong_head(row)
    if head is None or head.version != tombstone or head.tombstoned_at is None:
        return  # the head is not this delete's tombstone
    back = _copy_above(row, tombstone, source_trace)
    await memory_repo.insert_versions_over_heads([back], [head], ch=get_client())


def _copy_above(row: Any, tombstone: int, source_trace: str | None) -> dict[str, Any]:
    """The version row of `row` at a new version above `tombstone`."""
    import server.memory.store as memory_repo

    changes = {} if source_trace is None else {"source_trace": source_trace}
    return memory_repo.build_memory_version_row(
        row,
        version=_above_lift_band(tombstone),
        updated_at=memory_repo.written_now(),
        **changes,
    )


async def _strong_head(row: Any) -> Any:
    """The key's head under the identity of `row`, a tombstone included, read strongly."""
    import server.memory.store as memory_repo

    return await memory_repo.get_by_key(
        Identity(
            org=row.org,
            namespace=row.namespace,
            agent=row.agent,
            user_id=row.user_id,
            session_id=row.session_id,
        ),
        row.memory_key,
        fresh=True,
        strong=True,
        include_tombstoned=True,
        scope=WHOLE_NAMESPACE,
    )


async def _write_tombstone_row(
    existing: Any,
    *,
    version: int,
    trace: str = "",
    refuse_value: bool = False,
    exact: bool = False,
    moved_to: str = "",
    owed: dict[str, Any] | None = None,
) -> None:
    """The loom.memory tombstone of `existing` at `version`, `trace` as its source_trace;
    `moved_to` names the row memory.move wrote in its place (`duplicate_of`). `owed`, given
    under Postgres only: the memory.delete_version check whose job the tombstone's commit
    inserts (`pg_delete_checks.job`)."""
    import server.memory.store as memory_repo
    from server.observability.otel import traced

    now = datetime.now(UTC)
    # build_memory_version_row carries every live column forward (avoiding
    # silent column loss); only the tombstone deltas override.
    tombstone_row = memory_repo.build_memory_version_row(
        existing,
        version=version,
        updated_at=memory_repo.written_now(),
        tombstoned_at=now,
        source_trace=trace,
        expires_at=None,
        **({"duplicate_of": moved_to} if moved_to else {}),
    )
    with traced("ch.insert.memory.tombstone", table="loom.memory"):
        # Over the head it read: a lock taken since is never dropped by the tombstone.
        await memory_repo.insert_versions_over_heads(
            [tombstone_row],
            [existing],
            ch=get_client(),
            exact=exact or refuse_value,
            refuse_values=refuse_value,
            caused=[] if owed is None else [pg_delete_checks.job(owed)],
        )


async def _retire_derived(
    existing: Any,
    *,
    version: int,
    op: str,
    only_its_chunks: bool = False,
    keep_runs: bool = False,
    served: Callable[[Any], bool] | None = None,
) -> tuple[int, int]:
    """Retire what was derived from the row a tombstone at `version` removed
    (`_retire_followers`) and judge the summaries built from its key
    (`_retire_summaries`, which counts those `served` keeps). Returns how many
    consolidated summaries it tombstoned and downgraded."""
    await _retire_followers(
        existing, version=version, op=op, only_its_chunks=only_its_chunks, keep_runs=keep_runs
    )
    return await _retire_summaries(existing, op=op, served=served)


async def _retire_followers(
    existing: Any,
    *,
    version: int,
    op: str,
    only_its_chunks: bool = False,
    keep_runs: bool = False,
) -> None:
    """Retire what follows the row a tombstone at `version` removed, the summaries of its
    key aside: its vectors, its chunks, a procedure's run ledger at its key (unless
    `keep_runs`: a caller that may keep another row at the key leaves the ledger to its
    purge, which takes the procedure's own runs) and a decision's record. The ledger and
    the record are the key's, written under its target whichever name the row is stored
    under."""
    import server.memory.store as memory_repo

    await _retire_searched(existing, version=version, only_its_chunks=only_its_chunks)
    if only_its_chunks and is_searchable_type(existing.memory_type):
        await _restore_newer_chunks(existing, tombstone=version, op=op, scope=request_scope())

    target = naming.target_of(existing.namespace)
    # A procedure's run ledger goes with it, unless the caller leaves it to its purge of
    # the key (`keep_runs`). Best-effort: the tombstone above is the erasure of record; a
    # ledger failure is logged, not raised, and namespace erasure sweeps it anyway.
    if existing.memory_type == "procedural" and not keep_runs:
        try:
            await memory_repo.delete_procedure_runs_by_key(
                existing.org, target, existing.memory_key
            )
        except Exception as e:  # noqa: BLE001 — the tombstone stands
            log.warning(
                "%s: procedure_runs cascade failed for %s: %s",
                op,
                existing.memory_key,
                error_summary(e),
            )
    # A kind's record is retired once its writer's row is gone, or reads of the record
    # (a run's decisions on run.get) keep serving the text the writer deleted; under
    # Postgres the tombstone's publication retires it (`pg_publish.retire_kind_records`).
    if existing.memory_type in KIND_TYPES and not pg.enabled():
        try:
            await memory_repo.tombstone_kind_records(
                existing.org,
                target,
                [existing.memory_key],
                schema=KINDS[existing.memory_type].schema,
                version=version,
                ch=get_client(),
            )
        except Exception as e:  # noqa: BLE001 — the tombstone stands
            log.warning(
                "%s: %s record not retired for %s: %s",
                op,
                existing.memory_type,
                existing.memory_key,
                error_summary(e),
            )


async def _retire_summaries(
    existing: Any,
    *,
    op: str,
    served: Callable[[Any], bool] | None = None,
    leave_served: bool = False,
) -> tuple[int, int]:
    """Judge the summaries built from `existing`'s key, read under its target and the
    target's derived shadow, once the key's versions are tombstoned: one none of whose
    sources has a live version under either name goes too, and the rest say something
    their evidence no longer supports, so each is downgraded to `conflicted` (review
    queue) with a `stale-source:<key>` tag. `served`, the request's label condition
    (`label_scope.admits`), picks the summaries counted; with `leave_served` those are
    left as they are (`downgrade_consolidated_dependents`). Best effort, as the delete
    never fails on it: returns how many it tombstoned and downgraded, none when it
    failed."""
    import server.memory.store as memory_repo

    try:
        return await memory_repo.downgrade_consolidated_dependents(
            existing.org,
            existing.namespace,
            existing.memory_key,
            ch=get_client(),
            served=served,
            leave_served=leave_served,
        )
    except Exception as e:  # noqa: BLE001 — the tombstone stands
        log.warning(
            "%s: dependent summaries not downgraded for %s: %s",
            op,
            existing.memory_key,
            error_summary(e),
        )
        return 0, 0


async def _retire_searched(existing: Any, *, version: int, only_its_chunks: bool = False) -> None:
    """Retire what search serves of the row a tombstone at `version` removed: its vectors
    and, for a searchable type, its verbatim chunks (`only_its_chunks`: those of its own
    value, not a newer one's)."""
    import server.memory.store as memory_repo

    ch = get_client()
    # Propagate the tombstone to memory_embeddings — search reads that table, so without it
    # soft-deleted memories keep surfacing. Each live row of the key (one per scope and
    # embedding model) is re-emitted with every column and its vectors carried, so it
    # collapses onto the original under the RMT sort key. Every memory type takes this path:
    # the set paths skip the row for a non-searchable type, but the table can hold one anyway
    # (dim-0 stubs, rows other paths wrote). A key with no live row writes nothing.
    try:
        await memory_repo.tombstone_embeddings_for_key(
            existing.org,
            existing.namespace,
            existing.agent,  # the row's own identity, which may differ from the caller's
            existing.user_id,
            existing.session_id,
            existing.memory_key,
            ts=naive_utc_now(),
            version=version,
            ch=ch,
        )
    except Exception as e:  # noqa: BLE001 — the memory row tombstone already landed; mirror is best-effort
        log.warning("memory_embeddings tombstone write failed (non-fatal): %s", error_summary(e))

    # The verbatim chunks a long value wrote under this key go with it, or search keeps
    # lifting a deleted fact through its own body.
    if is_searchable_type(existing.memory_type):
        from server.memory.app import set_chunks as _set_chunks

        # A delete held to one version removes that version: a newer value's chunks stay.
        await _set_chunks.tombstone_row_chunks_fail_open(
            existing, ch=ch, only_its_own=only_its_chunks
        )


async def handle_memory_clear(input: MemoryClearInput) -> MemoryClearOutput:
    """Bulk-tombstone for `memory.clear`.

    Defenses: a concrete `user_id` or `agent` other than `'-'` is required (`"*"` opens
    an axis; a scope-less clear is the job of `erasure.request` with
    `scope_type: namespace`), and `confirm_subject` must match one (guard against
    UI-dropdown accidents).

    Same tombstone semantics as `memory.delete`.
    """
    import server.memory.store as memory_repo

    # "*" opens an axis as it does on reads; matched literally it would clear nothing.
    user_id = None if input.user_id == "*" else input.user_id
    agent = None if input.agent == "*" else input.agent
    # One axis must name someone: "-" (no user, no agent) beside an open axis selects most
    # of a namespace, which is erasure's job too, and anyone can type it to confirm.
    named = [v for v in (user_id, agent) if v not in (None, "-")]
    if not named:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "MISSING_SCOPE",
                "message": (
                    "memory.clear requires a concrete `user_id` or `agent` other than '-' "
                    '("*" means every value of that field). Clearing a whole namespace is an '
                    "erasure: its admin asks for it with erasure.request and scope_type "
                    "namespace over HTTP, with `loom erasure request --namespace <namespace>`, "
                    "or with Erase data on the dashboard."
                ),
            },
        )
    if input.confirm_subject not in named:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "CONFIRM_SUBJECT_MISMATCH",
                "message": (
                    "`confirm_subject` must equal the concrete user_id or agent "
                    'being cleared ("*" and "-" never confirm). This is a mid-weight '
                    "defense against destructive UI-dropdown accidents."
                ),
            },
        )

    async def announce_page(rows: list[dict[str, Any]]) -> None:
        await webhooks.announce([("memory.tombstoned", row) for row in rows])

    # The tombstoned rows are read back only for a namespace with a webhook that takes them.
    subscribed = await webhooks.subscribers(input.org, input.namespace, "memory.tombstoned")
    # The record names the filter, not the rows: the clear tombstones what it finds. An
    # open axis (the session's always) is "*" in the body and the identity columns alike,
    # never "-", which is the value of a row with no agent, user or session.
    scope_agent = "*" if agent is None else agent
    scope_user = "*" if user_id is None else user_id
    filter_ = {
        "agent": scope_agent,
        "user_id": scope_user,
        "session_id": "*",
        "before": naive_utc_now().isoformat(),
    }
    async with governance_journal.removal(
        "memory.clear",
        org=input.org,
        namespace=input.namespace,
        body=filter_,
        actor=writer_actor(),
        agent=scope_agent,
        user_id=scope_user,
        session_id="*",
        in_pg_commit=pg.enabled(),
    ):
        counts = await memory_repo.bulk_tombstone_scope(
            org=input.org,
            namespace=input.namespace,
            user_id=user_id,
            agent=agent,
            on_tombstoned=announce_page if subscribed else None,
        )
    locked_skipped = int(counts.pop("locked_skipped", 0) or 0)
    skipped_protected = int(counts.pop("skipped_protected", 0) or 0)
    return MemoryClearOutput(
        cleared_at=naive_utc_now(),
        rows_affected=counts,
        total=sum(counts.values()),
        locked_skipped=locked_skipped,
        skipped_protected=skipped_protected,
    )


def _touch_rows(
    input: MemoryTouchInput,
    wanted: list[str],
    by_key: dict[str, Any],
    new_expires_at: datetime | None,
    leaves: Callable[[Any], bool] | None,
) -> tuple[list[dict[str, Any]], list[Any], dict[str, int]]:
    """One version row for each wanted key that has a head, less those `leaves` keeps from
    ending sooner: the rows, the head each is built from, in the same order, and the version
    each key is written at."""
    import server.memory.store as memory_repo

    touch_rows: list[dict[str, Any]] = []
    touched: list[Any] = []
    versions: dict[str, int] = {}
    for key in wanted:
        existing = by_key.get(key)
        if existing is None:
            continue
        version = version_over(existing)
        # Mirror every persisted column; only the touch deltas override.
        overrides: dict[str, Any] = {"version": version, "expires_at": new_expires_at}
        if input.clear_expiry:
            # They told how and why the expiry just cleared would end the row.
            overrides |= {"on_expire": "", "expire_reason": ""}
        if input.on_expire:
            overrides["on_expire"] = input.on_expire
        if input.expire_reason:
            overrides["expire_reason"] = input.expire_reason[:512]
        row = memory_repo.build_memory_version_row(existing, **overrides)
        if leaves and protection.refused_change(row, existing) and leaves(existing):
            continue
        versions[key] = version
        touch_rows.append(row)
        touched.append(existing)
    return touch_rows, touched, versions


async def handle_memory_touch(
    input: MemoryTouchInput,
    *,
    expected_version: int | None = None,
    failed: FailedMirrors | None = None,
) -> MemoryTouchOutput:
    """Change only the expiry: write a new RMT(version) row with the same
    value and every other column, and the new (or cleared)
    expires_at. Cheaper than a full set, and it leaves entities, conflict
    state and reinforcement untouched. `memory_keys` does the same for many
    keys of one identity in one read, one insert and one batched embedding
    re-emit, and leaves a memory the namespace's protection keeps from ending sooner,
    which a touch of that one key is refused.

    `expected_version`, for a call with one `memory_key`, is the head its caller
    resolved: the touch is written only over that version (409 when the key's live
    head is another or gone, and the insert is exact), so an expiry built from a head
    never lands above a write its caller did not see.

    `failed` collects a failed search mirror for a caller that records its rows' failures
    once (`memory.apply`); without it the touch records its own."""
    if input.clear_expiry_at_version is not None:
        if expected_version is not None:
            raise ValueError("the touch already names a version")
        expected_version = int(input.clear_expiry_at_version)
        input = input.model_copy(update={"clear_expiry": True, "clear_expiry_at_version": None})
    if expected_version is not None and input.memory_keys:
        raise ValueError("`expected_version` names the head of one `memory_key`")
    if input.memory_keys:
        return await protection_gate.rejudged_apart(
            lambda held: _touch(input, failed=failed, held=held), "expire"
        )
    try:
        return await _touch(input, expected_version=expected_version, failed=failed)
    except SourceDeletedError as e:
        e.extra["retryable"] = True  # nothing was written, though a touch is not idempotent
        raise


async def _touch(
    input: MemoryTouchInput,
    *,
    expected_version: int | None = None,
    failed: FailedMirrors | None = None,
    held: Callable[[Any], bool] | None = None,
) -> MemoryTouchOutput:
    """One pass of `handle_memory_touch`, which leaves a served head `held` is true for."""
    import server.memory.store as memory_repo

    own = failed is None
    if failed is None:
        failed = FailedMirrors("memory.touch")
    ch = get_client()
    ident = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    # The caller's user's rows only, as memory.delete reads them: under `*` another user's
    # newer row of a key does not take the new expiry.
    scope = user_scope(input.user_id)
    leaves = None
    if input.memory_keys:
        leaves = await protection_gate.skipper(input.org, input.namespace, "expire", ch=ch)
        wanted = list(dict.fromkeys(k for k in input.memory_keys if k))
        rows = (
            await memory_repo.get_many_by_keys(ident, wanted, ch=ch, strong=True, scope=scope)
            if scope is not None
            else []
        )
    else:
        wanted = [input.memory_key]
        one = (
            await memory_repo.get_by_key(
                ident,
                input.memory_key,
                fresh=True,  # touch follows set
                strong=True,  # the head feeds a write
                scope=scope,
            )
            if scope is not None
            else None
        )
        if expected_version is not None:
            assert_head_at(one, expected_version)
        rows = [one] if one is not None else []
    by_key = {r.memory_key: r for r in rows}
    for r in rows:
        _lock.assert_unlocked(r, "expire", op="memory.touch")

    new_expires_at = None
    if not input.clear_expiry:
        new_expires_at = datetime.now(UTC) + timedelta(seconds=input.ttl_seconds or 0)
    naive_expiry = new_expires_at.replace(tzinfo=None) if new_expires_at else None
    free = {k: r for k, r in by_key.items() if held is None or not (holds_fact(r) and held(r))}
    touch_rows, touched, versions = _touch_rows(input, wanted, free, new_expires_at, leaves)
    if touch_rows:

        def revived() -> None:
            # A row that had expired holds its pairs again and writes no edge: the walks
            # remembered while it held none are dropped. A touch of a live row records
            # nothing. Called once the rows are in, so a call that raises after that
            # (holder cleanup cancelled, a publication that fails) still records it.
            for existing, row in zip(touched, touch_rows, strict=True):
                graph_write_marks.mark_revision(existing, row, str(row["content_sha256"]))

        async def settled() -> None:
            # The single-valued relations of a row that holds again are settled once the
            # rows are in ClickHouse, which under Postgres is after their publication:
            # the settle reads the holders there.
            for existing, row in zip(touched, touch_rows, strict=True):
                graph_write_marks.settle_revision(existing, row, str(row["content_sha256"]))

        await memory_repo.insert_versions_over_heads(
            touch_rows,
            touched,
            ch=ch,
            exact=expected_version is not None,
            on_commit=revived,
            landed=settled,
        )
        # search filters on the denormalized memory_embeddings.expires_at, so mirror the new
        # expiry there or a touched row vanishes from search at its old expiry. A versioned
        # re-emit of the keys' live embedding rows, not an in-place UPDATE (which would leave
        # a patch part on the vector table); many keys go as one batch. Non-fatal: the
        # loom.memory write above already committed, and a failure is recorded for
        # `projection_repair`, which copies each head's expiry onto its vectors.
        mirror = [
            (
                (r.org, r.namespace, r.agent, r.user_id, r.session_id, r.memory_key),
                {
                    "expires_at": naive_expiry,
                    **(
                        {"version": versions[r.memory_key]}
                        if is_content_hash(r.content_sha256)
                        else {}
                    ),
                },
            )
            for r in (by_key[k] for k in versions)
            # a 'high' head keeps no vector: never copy one forward under it
            if is_embedded(r.memory_type, r.sensitivity)
        ]
        if mirror:
            try:
                # Without a hash, update expiry at the vector's next version only.
                hashes = {
                    key: by_key[key[-1]].content_sha256 for key, ov in mirror if "version" in ov
                }
                await memory_repo.reemit_embedding_rows_for_keys(mirror, ch=ch, of_content=hashes)
            except Exception as e:  # noqa: BLE001 — expiry mirror is best-effort; memory rows already updated
                log.warning("memory_embeddings expiry mirror failed (non-fatal): %s", e)
                # A replayed demote copies the head's expiry, confidence and tags.
                failed.add([(key, versions[key[-1]], "demote") for key, _ in mirror], e)
            if own:
                await failed.record()

    results = [
        MemoryTouchResult(
            memory_key=k,
            touched=k in versions,
            version=versions.get(k),
            expires_at=naive_expiry if k in versions else None,
        )
        for k in wanted
    ]
    if not input.memory_keys:
        r0 = results[0]
        return MemoryTouchOutput(touched=r0.touched, version=r0.version, expires_at=r0.expires_at)
    return MemoryTouchOutput(
        touched=bool(versions),
        expires_at=naive_expiry if versions else None,
        results=results,
        touched_count=len(versions),
        skipped_protected=[k for k in wanted if k in by_key and k not in versions],
    )


def _by_id_output(row: Any, *, sha: str, omit_value: bool, **extra: Any) -> MemoryGetByIdOutput:
    """The memory.get_by_id answer for one stored row; `extra` carries the instruction
    refs and what only an answer for another time has."""
    return MemoryGetByIdOutput(
        found=True,
        sensitivity=str(getattr(row, "sensitivity", "") or ""),
        memory_id=row.memory_id,
        namespace=row.namespace,
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
        memory_key=row.memory_key,
        memory_type=row.memory_type,
        value=None if omit_value else row.value,
        confidence=row.confidence,
        version=row.version,
        created_at=row.created_at,
        expires_at=row.expires_at,
        on_expire=getattr(row, "on_expire", "") or "",
        expire_reason=getattr(row, "expire_reason", "") or "",
        valid_at=getattr(row, "valid_at", None),
        valid_to=getattr(row, "valid_to", None),
        pinned=row.pinned,
        # The hash of a short secret names it as well as the value does.
        content_sha256="" if omit_value else sha,
        verified_by=getattr(row, "verified_by", "") or "",
        actor=getattr(row, "actor", "") or "",
        source_class=fenced_class(getattr(row, "source_class", "") or ""),
        **_lock.lock_state(row),
        verified_at=getattr(row, "verified_at", None),
        # From the stored hash, also when the answer omits it.
        verification=_trust.verification_state(
            getattr(row, "verified_by", ""), getattr(row, "verified_sha256", ""), sha
        ),
        kind_state=kind_state(row.memory_type, row.tags),
        **extra,
    )


async def _history_namespace_of_id(org: str, memory_id: str) -> str | None:
    """The one target whose history, or its derived shadow's, holds `memory_id` and that
    the caller reaches, as `id_namespace.one_reached_holder` answers it for a live head. An
    id deleted since has no live head, so a read of the past finds its namespace here."""
    from server.memory.app.id_namespace import one_reached_holder
    from server.memory.store import past_time as past_time_store

    # A revision may have held the id under a target and its derived shadow: one target.
    stored = await past_time_store.namespaces_of_id(org, memory_id)
    return await one_reached_holder(org, sorted({naming.target_of(n) for n in stored}))


async def _memory_get_by_id_at(
    input: MemoryGetByIdInput, instants: Instants
) -> MemoryGetByIdOutput:
    """memory.get_by_id for another time. The id's namespace is authorized as for a read
    with no time field; an id the caller cannot reach, an erased one and one that never
    existed answer alike, coverage included."""
    import uuid

    from server.memory.app.id_namespace import namespace_for_id

    def missing() -> MemoryGetByIdOutput:
        # As an id no namespace holds answers, so the call's ledger row names none.
        request_work.drop_row_namespace()
        blank = past_time.unresolved(instants)
        verdict: Verdict = "no_recorded_assertion" if instants.settled else "pending"
        return MemoryGetByIdOutput(found=False, verdict=verdict, coverage=blank.coverage)

    try:
        memory_id = str(uuid.UUID(input.memory_id))
    except ValueError:
        return missing()
    namespace = await namespace_for_id(input.org, memory_id, strong=False)
    live = namespace is not None
    if namespace is None:
        namespace = await _history_namespace_of_id(input.org, memory_id)
    if namespace is None:
        return missing()
    key = await past_time.key_of_id(input.org, namespace, memory_id, live=live)
    if key is None:
        return missing()
    read = await past_time.read_keys(
        input.org,
        namespace,
        key[:3],
        [key[3]],
        instants,
        stated_dates_only=input.stated_dates_only,
        widen=False,
        admitted=True,
    )
    answer = read.answers[key[3]]
    row = answer.row
    if answer.dropped:
        return missing()
    await gate_row("memory.get_by_id")
    if row is not None and str(row.memory_id) != memory_id:
        # The version that decides belongs to another id of the same key.
        return MemoryGetByIdOutput(
            found=False, verdict="no_recorded_assertion", coverage=read.coverage
        )
    if not answer.found or row is None:
        status = row.status if answer.verdict == "withdrawn" and row is not None else None
        return MemoryGetByIdOutput(
            found=False, verdict=answer.verdict, status=status, coverage=read.coverage
        )
    if not answer.serves_value:
        return _by_id_marker(row, answer, read.coverage)
    fields = item_fields(answer)
    omit_value = answer.high and input.omit_high_value
    from server.memory.app.read_receipts import note_row

    note_row(row, high=answer.high)
    if answer.high and not omit_value:
        await past_time.audit_high_reads(input.org, namespace, "-", [(row.memory_key, row)])
    out = _by_id_output(
        row,
        sha=served_content_sha256(row.value),
        omit_value=omit_value,
        status=row.status,
        coverage=read.coverage,
        **fields,
    )
    out.sensitivity = answer.sensitivity
    return out


def _by_id_marker(
    row: MemoryRow, answer: past_time.KeyAnswer, coverage: Coverage | None
) -> MemoryGetByIdOutput:
    """memory.get_by_id's answer at another time for a version it serves no text of (a
    refused or redacted one): what the version is and the class the fence reads the text
    it still carries by (`provenance.fenced_class`)."""
    return MemoryGetByIdOutput(
        found=True,
        memory_id=str(row.memory_id),
        namespace=row.namespace,
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
        memory_key=row.memory_key,
        memory_type=row.memory_type,
        version=row.version,
        created_at=row.created_at,
        valid_to=row.valid_to,
        sensitivity=answer.sensitivity,
        actor=row.actor,
        source_class=fenced_class(row.source_class),
        status=row.status,
        coverage=coverage,
        **item_fields(answer),
    )


def _not_served() -> MemoryGetByIdOutput:
    """memory.get_by_id's answer for a row its namespace holds and the read does not serve
    (outside the caller's read scope, or `high` and past its retention). It is the answer
    for an id no namespace holds, so the call's ledger row names no namespace either
    (`request_work.drop_row_namespace`)."""
    request_work.drop_row_namespace()
    return MemoryGetByIdOutput(found=False)


async def handle_memory_get_by_id(
    input: MemoryGetByIdInput, *, to_reader: bool = False, in_namespace: str | None = None
) -> MemoryGetByIdOutput:
    """Resolve an opaque memory_id to the full memory row (latest version,
    non-tombstoned). `to_reader`: with the state of the code it is linked to and what it
    names that a replaced decision was about. `in_namespace`: the namespace an in-process
    caller names for the row, read there and in no other holder of the id; a read with a
    time field resolves by the id alone and takes none. Returns found=False if no row
    matches."""
    import server.memory.store as memory_repo
    from server.memory.app.id_namespace import namespace_for_id, namespace_named

    instants = past_time.instants_of(
        "memory.get_by_id",
        known_as_of=input.known_as_of,
        as_of=input.as_of,
        stated_dates_only=input.stated_dates_only,
        todays={"with_entity_types": input.with_entity_types},
    )
    if instants is not None:
        if in_namespace is not None:
            raise ValueError("a read at a past time takes no named namespace")
        return await _memory_get_by_id_at(input, instants)
    # Addressed by an org-wide id: the transport had no namespace to bind, so a
    # namespace the caller cannot read is hidden, not refused.
    if in_namespace is None:
        namespace = await namespace_for_id(input.org, input.memory_id, strong=False)
    else:
        namespace = await namespace_named(input.org, in_namespace)
    if namespace is None:
        return MemoryGetByIdOutput(found=False)
    row = await memory_repo.get_by_id(
        input.memory_id,
        org=input.org,
        namespace=namespace,
        fresh=True,
        scope=request_scope(),
    )
    if row is None:
        return _not_served()
    # A 'high' row past its retention window is never served, as memory.bulk_get leaves it out.
    expires_at = row.expires_at
    if (
        row.sensitivity == "high"
        and expires_at
        and expires_at.replace(tzinfo=None) <= naive_utc_now()
    ):
        return _not_served()
    await gate_row("memory.get_by_id")
    high = str(getattr(row, "sensitivity", "") or "") == "high"
    # A caller that only names the row (the dashboard's conflict peer) never reads a
    # high value, so nothing sensitive was read and nothing is audited.
    omit_value = high and input.omit_high_value
    sha = served_content_sha256(row.value)
    from server.memory.app.read_receipts import note_row

    note_row(row)
    if high and not omit_value:
        # Key-only read of a 'high' row: audited. Never raises.
        from server.observability import audit as _audit

        note_budget_shape("audited")
        await _audit.emit(
            "memory.sensitive_read",
            org=input.org,
            namespace=row.namespace,
            # The reader, from the token; get_by_id names no agent to fall back on.
            actor=writer_actor("-"),
            subject={
                "memory_id": str(row.memory_id),
                "memory_key": row.memory_key,
                **audit_label.subject_field(row),
            },
        )
    from server.memory.app.instructions import instruction_refs_of

    async def names() -> names_replaced.RowMarks:
        if not to_reader or omit_value:  # a mark quotes a name out of the value
            return names_replaced.RowMarks()
        return await names_replaced.row_marks(input.org, row, op="memory.get_by_id")

    refs, upstream_read, replaced, trust = await asyncio.gather(
        instruction_refs_of(
            input.org, row.namespace, str(row.memory_id), sha, op="memory.get_by_id"
        ),
        upstream_changes(input.org, row, scope=request_scope(), op="memory.get_by_id"),
        names(),
        row_trust(
            input.org, row, with_reviews=input.include_reviews, guidance_op="memory.get_by_id"
        ),
    )
    out = _by_id_output(
        row,
        sha=sha,
        omit_value=omit_value,
        instruction_refs=refs,
        upstream_changes=upstream_read.changes,
        upstream_changes_more=upstream_read.more,
        names_replaced=list(replaced.marks),
        names_replaced_more=replaced.more,
        label=await labels.view_of(input.org, row),
    )
    apply_row_trust(out, trust, upstream_state=upstream_read.state)
    if to_reader:
        set_states([out], await read_states("memory.get_by_id", input.org, [row]))
    if input.with_entity_types and omit_value:
        # The row's entity names are its content: the answer serves none, so it types none.
        out.entity_types, out._entity_types_read = {}, True
    elif input.with_entity_types:
        await _read_entity_types(out, input.org, row, op="memory.get_by_id")
    return out


async def handle_memory_get_by_id_op(input: MemoryGetByIdInput) -> MemoryGetByIdOutput:
    """The memory.get_by_id op: `handle_memory_get_by_id` with what only a reader is served:
    on a read of the present, what it covered (`id_read_coverage`). A correction and a
    removal request read the row alone."""
    out = await handle_memory_get_by_id(input, to_reader=True)
    if out.coverage is None:
        out.coverage = id_read_coverage(out.found)
    return out
