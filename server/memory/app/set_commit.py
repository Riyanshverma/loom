"""The commit half of memory.set: embed the row, take the conflict verdict,
then merge, answer a dry run, or insert (plain or with its embedding row),
and run what follows a write. `_SetWrite` carries one call's state through
the phases; `_handle_memory_set` in server/memory/app/write.py orders them."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import math
from collections.abc import Awaitable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from fastapi import HTTPException

from server.core import audit_label, pg, pg_lease
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.error_summary import error_summary
from server.core.errors import BackendUnavailableError, ValidationError
from server.core.hashing import served_content_sha256
from server.core.naming import SENTINEL, is_shadow, named
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import (
    WHOLE_NAMESPACE,
    row_in_read_scope,
)
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry
from server.memory.api.models_common import (
    SET_PEERS_MAX,
    UNLINKED_APART,
    UNLINKED_NOT_YOURS,
    MemorySetPeer,
    set_next_hint,
    set_peer_excerpt,
)
from server.memory.api.models_crud import (
    MemorySetInput,
    MemorySetOutput,
)
from server.memory.app import (
    after_write,
    graph_holders,
    labels,
    pg_admission,
    restates,
    webhooks,
    write_notes,
)
from server.memory.app import provenance as app_provenance
from server.memory.app.auto_resolution import Follow, follow_beside_response
from server.memory.app.drops import record_drop
from server.memory.app.edge_links import drop_undeclared_edges_beside, owes_undeclared_drop
from server.memory.app.graph_holders import states_graph_facts
from server.memory.app.high_fence import fence_high, fenced_once_committed
from server.memory.app.set_entities import declared_entities
from server.memory.app.triple_projections import (
    project_stated_relations,
    project_stated_types,
)
from server.memory.app.write_fence import lift_after_insert, lift_before_insert
from server.memory.domain import fact_scope, memory_stage, protection
from server.memory.domain.conflicts import (
    ConflictPeer,
    ConflictResult,
    conflict_date,
    pinned_peer_text,
)
from server.memory.domain.embed_text import embedding_texts
from server.memory.domain.labels import LabelSet, Pair
from server.memory.domain.provenance import copied_of
from server.memory.domain.record_kinds import carry_state
from server.memory.domain.request_repo import (
    current_request_branch,
    current_request_lineage,
    parse_request_lineage,
    repo_of_save,
)
from server.memory.domain.sensitivity import receipt_hash
from server.memory.domain.webhook_events import EventType
from server.memory.store import early_admission, pg_publish, protection_gate, refusals
from server.memory.store.inserts import insert_memory_versions
from server.memory.store.lifecycle import finish_followups
from server.memory.store.pg_memory import (
    AUDIT_ROW,
    MEMORY_ROW,
    SEARCH_DOC,
    Admission,
    AdmissionMoved,
    PeerErased,
    heads_unchanged,
    write_recheck,
)
from server.memory.store.rows import IdentityKey, MemoryRow, identity_key
from server.observability import degradations, invocation

log = logging.getLogger(__name__)


def _write_scope(input: MemorySetInput) -> tuple[str, ...]:
    """The scope key of the row `input` writes: its peers are rows of that key."""
    return fact_scope.scope_key(input.tags or (), input.session_id)


def as_said[S: (MemorySetInput, _BulkSetEntry)](save: S, session: str) -> S:
    """A direct save with the tags its `stage` and `only_for` say (`fact_scope.said_tags`),
    on the request's branch and repository, else those the save's own tags name, and on its
    session: the request's lineage, else the `session` the save names, else the conversation
    the client declared, which is all a coding agent's MCP connection sends. A reserved tag
    the caller sent goes: it is never stored (`carry_state`), so it names no scope to judge
    the row in."""
    if save.stage == "undecided" and save.pinned:
        raise ValidationError(
            "A pin decides: send stage='undecided' without pinned.",
            field="stage",
            memory_key=save.memory_key,
        )
    branch, repo = current_request_branch(), repo_of_save(save.tags)
    tags = fact_scope.said_tags(
        carry_state(save.tags, ()),
        stage=save.stage,
        only_for=save.only_for,
        session=named(session) or parse_request_lineage(invocation.declared("conversation_id")),
        lineage=current_request_lineage(),
        branch=branch,
        repo=repo,
        memory_key=save.memory_key,
    )
    said = save.model_copy(update={"tags": tags})
    if save.only_for == "branch" and fact_scope.fact_scope_of(tags) == "session":
        said._branch_unknown = fact_scope.branch_advisory(save.tags, branch, repo)
    return said


def count_attribute_tags(tags: list[str]) -> None:
    """Record one attribute-tag tick per `attribute:<class>` label a write added."""
    try:
        from server.observability.metrics import record_attribute_tagged

        for tag in tags:
            record_attribute_tagged(attribute=tag.split(":", 1)[1])
    except Exception:  # noqa: BLE001 — metrics never fail a write
        pass


def count_write(outcome: str) -> None:
    """Record one `loom.memory.writes` tick for a terminal write outcome.

    `memory.set` has four terminal shapes and they are not interchangeable:
    a `merged` write means the caller restated something Loom already knew
    (no row inserted), a `duplicate` means it inserted a near-copy the
    conflict checker could not canonicalize, and `rejected` means a pinned
    row blocked it or its body was refused (422). Counting only requests —
    which is all `loom.requests` does — makes all four look like the same
    successful POST, so a namespace that has stopped learning anything new
    is indistinguishable from one that is ingesting steadily.

    Outcome is a bounded enum:

      served    created / updated / merged / duplicate / conflicted
      refused   rejected / blacklisted / too_large / precondition_failed
      failed    error            (infrastructure; see handle_memory_set)
      bulk-only unchanged        (byte-identical restatement)

    Keep this list in step with `_WRITE_OUTCOME_BY_ERROR_CODE`, the instrument
    description in `observability/metrics`, and the table in
    `deploy/hyperdx_dashboards.md` — a reader building a dashboard filter from
    a stale list silently drops whole series. See the cardinality rule in
    `observability/metrics`. Never raises.
    """
    try:
        from server.observability import metrics as _metrics

        _metrics.record_memory_write(outcome=outcome)
    except Exception:  # noqa: BLE001  — telemetry must never fail a write
        pass


def _peer_in_read_scope(peer: Any) -> bool:
    """Whether the writer may see `peer`: a conflict verdict never names a row
    outside the caller's read scope, and a scope the request cannot resolve
    shows none."""
    from server.core.errors import AuthInsufficientError, IdentityIncompleteError

    try:
        scope = request_scope()
    except (AuthInsufficientError, IdentityIncompleteError):
        return False
    return row_in_read_scope(scope, getattr(peer, "user_id", ""), getattr(peer, "session_id", ""))


def peer_id_in_read_scope(conflict_result: Any, memory_id: str) -> str:
    """`memory_id` when the verdict peer it names is inside the read scope,
    else "". An id that names no peer is shown only to an unbounded read."""
    peer = next(
        (
            p
            for p in [
                *list(getattr(conflict_result, "refined_peers", None) or []),
                *list(getattr(conflict_result, "peers", None) or []),
            ]
            if str(getattr(p, "memory_id", "") or "") == memory_id
        ),
        None,
    )
    return memory_id if memory_id and _peer_in_read_scope(peer) else ""


def set_peers(conflict_result: Any) -> list[Any]:
    """The rows a verdict was reached against, as the wire shape memory.set
    returns: closest first, at most SET_PEERS_MAX, the value
    clipped to an excerpt, only those inside the read scope. `refines` lists
    the refined peers ahead of the rest. Never raises on an odd peer."""
    seen: set[str] = set()
    ordered: list[Any] = []
    for p in [
        *list(getattr(conflict_result, "refined_peers", None) or []),
        *list(getattr(conflict_result, "peers", None) or []),
    ]:
        mid = str(getattr(p, "memory_id", "") or "")
        if mid in seen or not _peer_in_read_scope(p):
            continue
        seen.add(mid)
        ordered.append(p)
    ordered.sort(key=lambda p: -float(getattr(p, "similarity", 0.0) or 0.0))
    out: list[Any] = []
    for p in ordered[:SET_PEERS_MAX]:
        try:
            out.append(
                MemorySetPeer(
                    memory_id=str(getattr(p, "memory_id", "") or ""),
                    memory_key=str(getattr(p, "memory_key", "") or ""),
                    excerpt=set_peer_excerpt(str(getattr(p, "value", "") or "")),
                    valid_at=getattr(p, "valid_at", None),
                    similarity=round(float(getattr(p, "similarity", 0.0) or 0.0), 4),
                    source_class=copied_of(str(getattr(p, "source_class", "") or "")),
                )
            )
        except Exception as exc:  # noqa: BLE001 — a malformed peer must not fail the write
            degradations.partial("memory.set", "peers_dropped", exc)
            continue
    return out


def restore_call(
    input: MemorySetInput | MemoryBulkSetInput,
    memory_key: str,
    holder: ConflictPeer | MemoryBulkSetInput,
) -> str:
    """The memory.restore call for the row of `memory_key` the write of `input` replaced,
    stored under the agent, user and session of `holder`. A restore reads one exact
    identity, so the call is complete as written: it names the namespace and the agent,
    since a private save is stored under others than its caller sent
    (`private_notes.as_note`), and the user and session unless both rows hold the default,
    which is what a restore reads for one left out."""
    held = {f: getattr(holder, f) for f in ("user_id", "session_id")}
    other = "".join(f", {f}={v!r}" for f, v in held.items() if {v, getattr(input, f)} != {SENTINEL})
    return (
        f"memory.restore(namespace={input.namespace!r}, memory_key={memory_key!r}, "
        f"agent={holder.agent!r}{other})"
    )


def restore_calls(
    replaced: Iterable[ConflictPeer], input: MemorySetInput | MemoryBulkSetInput
) -> list[str]:
    """The `restore_call` of each peer the write of `input` `replaced`. A peer outside the
    read scope, or in a label's shadow, which no call reaches, has none."""
    return [
        restore_call(input, p.memory_key, p)
        for p in replaced
        if not is_shadow(p.namespace) and _peer_in_read_scope(p)
    ]


def pinned_blocker(conflict_result: Any) -> tuple[str, str]:
    """The id and the key of the pinned memory that rejected a write, which need not be its
    closest peer: no id for one outside the read scope, no key for one that is no peer."""
    blocker = str(getattr(conflict_result, "pinned_blocker_id", "") or "")
    blocker = peer_id_in_read_scope(conflict_result, blocker)
    named = (str(p.memory_key) for p in conflict_result.peers if str(p.memory_id) == blocker)
    return blocker, next(named, "")


def pinned_peer_refusal(conflict_result: Any, **fields: str) -> HTTPException:
    """The 409 of a write whose text is close to a pinned memory of another key. A pinned
    row outside the read scope still refuses it but is not named."""
    blocker, blocker_key = pinned_blocker(conflict_result)
    return HTTPException(
        status_code=409,
        detail={
            "code": "PINNED_CONFLICT",
            "message": pinned_peer_text(blocker_key),
            "pinned_blocker_id": blocker,
            "peer_ids": [p.memory_id for p in set_peers(conflict_result)],
            **fields,
        },
    )


async def _project_set_entities_fail_open(
    input: MemorySetInput,
    *,
    memory_id: str,
    wait_visible: bool = False,
    ents: list[str] | None = None,
    content_sha256: str,
    high: bool = False,
    answered_at_commit: bool = False,
) -> None:
    """Deterministic LLM-free entity-graph projection for a committed
    `memory.set`. A point write carries no `entities` column, so without
    this it stays invisible to the graph until a bulk path or the
    entity_extractor worker re-extracts it. Fail-open: any error logs a
    warning and the write still succeeds. `wait_visible` (the projection
    beside the response) returns only once its edges are readable. `ents`: the
    entities the caller already extracted. `content_sha256`: the value projected, so
    a projection landing after a revision of the row leaves no edge.
    `answered_at_commit`: the write answered before its publication, so its edges go in
    once the lanes publish it or its lease ends (`pg_publish.own_write_published`), since
    every edge close judges a pair by the rows in `loom.memory`.
    """
    try:
        from server.memory.app.edge_links import project_memory_set_entities

        if answered_at_commit:
            await pg_publish.own_write_published()
        await project_memory_set_entities(
            input,
            memory_key=input.memory_key,
            value=input.value,
            wait_visible=wait_visible,
            memory_id=memory_id,
            ents=ents,
            content_sha256=content_sha256,
            high=high,
        )
    except Exception as e:  # noqa: BLE001 — a projection; the write stands
        log.warning("memory.set entity projection failed (non-fatal): %s", e)


def _set_write_outcome(duplicate_of_id: str, verdict: str, had_existing_row: bool) -> str:
    """The write-outcome label of a memory.set that inserted a row. `duplicate`
    takes precedence over `conflict` because only one of the two verdicts can
    be set on a given result."""
    if duplicate_of_id:
        return "duplicate"
    if verdict == "conflict":
        return "conflicted"
    return "updated" if had_existing_row else "created"


@dataclass(slots=True)
class _SetWrite:
    """One memory.set's request-scoped state, filled by its phases in order.

    Only values that flow between two or more phases live here; everything
    else stays local to the phase that computes it. `input` is rebound (via
    `model_copy`) by the phases that add tags, so later phases read it here.
    """

    input: MemorySetInput
    version: int
    retyped_from: str
    existing: Any
    expires_at: datetime | None
    serialized_value: str = ""
    new_sha: str = ""
    reinforcement_count: int = 1
    last_reinforced_at: datetime | None = None
    mentioned_at: datetime | None = None
    effective_sensitivity: str = ""
    on_expire: str = ""
    memory_id: str = ""
    had_existing_row: bool = False
    restated: bool = False
    # An agent's restatement of a protected row: what the row holds stays as it is.
    held: bool = False
    # Whether the pin sent is a person's (`protection.pin_mark`), which the one the guard sets
    # for a restatement of a pinned row is not, and who a new pin records as its maker.
    persons_pin: bool = False
    hold_mark: str = ""
    # The key's head as read where the row lands, of whichever label set wrote it, a deleted
    # one too: what the version is drawn above and the commit holds the write to
    # (`commit_set_rows`, `store.write_fence.checked_write`). `existing` is the version the
    # request is served, under either name (`labels.split_key`), which the write continues.
    head: Any = None
    writer_actor: str = ""
    source_class: str = ""
    # The evidence class the row stores: the caller's once every live process stores it,
    # else ''.
    evidence_class: str = ""
    memory_row: dict[str, Any] = field(default_factory=dict)
    embedder: Any = None
    excerpt: str = ""
    embedding: list[float] = field(default_factory=list)
    key_embedding: list[float] = field(default_factory=list)
    key_text: str = ""
    # The replaced value's vector, from this write's embed request ([] when it replaced no
    # searchable value): the restate probe's (`restates`).
    retired_embedding: list[float] = field(default_factory=list)
    # The (loser, winner) pairs this write retired, followed once its relations are in.
    follows: list[Follow] = field(default_factory=list)
    # The peers of other keys its `refines` verdict retired: the ones its answer names.
    replaced: list[ConflictPeer] = field(default_factory=list)
    # The ids its follow-ups flagged `conflicted`: its own when a conflict mark, a refused
    # substitution or a refused same-key retirement landed on it.
    flagged: set[str] = field(default_factory=set)
    # Under the Postgres authority: the scope generations the verdict was reached at,
    # the peer rows it was reached against (None: fetch them) and how far they reach.
    generations: dict[tuple[str, str], int] = field(default_factory=dict)
    # ... and the policy generations captured before the write's guards ran: a blacklist
    # or access change after its check sends it back to the check, whatever round it is in.
    policy: dict[tuple[str, str], int] = field(default_factory=dict)
    peer_rows: list[dict[str, Any]] | None = None
    # time.monotonic() past which its verdict rounds stop (LOOM_PG_ADMISSION_DEADLINE_MS
    # from the first): a commit's wait to measure its gap on ClickHouse ends there too.
    admission_deadline: float | None = None
    # A committed write's publication or receipt failure, raised after its follow-ups.
    pending: pg_lease.PublicationPending | BackendUnavailableError | None = None
    max_distance: float = 0.0
    # The primary row was acknowledged, before cancellable follow-ups.
    inserted: bool = False
    # The key's live versions under its target and derived shadow (`labels.key_pair`):
    # those under the other name than the row's are tombstoned once it is stored.
    pair: Pair[MemoryRow] | None = None
    # The label the row stores: the write's computed label (`MemorySetInput._label`) with
    # the served version's added (`labels.stored_label`), which selects the name it lands
    # in; None for an unlabelled row. The audit row records the computed label alone.
    label: LabelSet | None = None
    # The write's ontology notes and the entity types it stores, read once its row is
    # built and before anything is written (`write._set_read_notes`).
    noted: write_notes.Noted = field(default_factory=lambda: write_notes.Noted([], None))

    @property
    def stored_in(self) -> str:
        """The namespace the row lands in: the target, or its derived shadow."""
        return str(self.memory_row.get("namespace", self.input.namespace))

    @property
    def stored_apart(self) -> bool:
        """The row lands in the target's derived shadow (a labelled write): what would
        derive from it in the target's own tables (entity edges, stated relations, the
        retirement or flag of the target's rows it would supersede, refine, contradict or
        restate) is not written, so no reader of the target meets it. Rows of its own label
        set, stored beside it, it retires as any write does, one of higher standing aside,
        and it flags none (`_within_shadow`)."""
        return self.stored_in != self.input.namespace

    @property
    def projects_graph(self) -> bool:
        """The row's entities reach the entity graph: it is stored in the target with no
        removals (`graph_holders.derives_graph`), since no graph read hides what a
        removal hides."""
        return not self.stored_apart and graph_holders.derives_graph(self.memory_row)


async def settled[T](w: _SetWrite, step: Awaitable[T]) -> T:
    """`step`'s result, or the committed write's pending error once it ran: a write whose
    publication is pending answers so, and a follow-up that fails after such a commit
    does not hide that it committed."""
    try:
        out = await step
    except VerdictStale:
        raise
    except Exception as e:
        if w.pending is not None:
            raise w.pending from e
        raise
    return out


async def _store_label_state(w: _SetWrite) -> None:
    """Store the label set and removal entries of the label the write's row stores
    (`_SetWrite.label`, `labels.record_write`), right before the row, so a write refused
    before then leaves none: one over a memory only a person may change, under either name,
    is refused here as its commit would refuse it, and so is one that repeats a version its
    request is not served (`early_admission.refuse_hidden_text`). A dry run stores none."""
    input = w.input
    if input.dry_run:
        return
    if w.pair is not None:
        if w.label is not None and labels.carries_label(w.label):
            await protection_gate.refuse_row(w.memory_row, w.pair.live)
        await early_admission.refuse_hidden_text(w.memory_row, w.pair)
    if w.label is not None:
        await labels.record_write(
            input.org, input.namespace, w.label, actor=app_provenance.writer_actor() or ""
        )


async def finished[T](w: _SetWrite, step: Awaitable[T]) -> T:
    """`settled`, then the committed write's deferred error when one is pending."""
    out = await settled(w, step)
    if w.pending is not None:
        raise w.pending
    return out


class VerdictStale(Exception):
    """Commits landed in this write's scope while it was checked: its verdict is
    reached again, against the peer rows those commits left (`w.peer_rows`)."""


async def commit_set_rows(
    w: _SetWrite,
    rows: list[dict[str, Any]],
    targets: int,
    *,
    semantic: bool = False,
    documents: list[dict[str, Any]] | None = None,
) -> Any:
    """Commit a memory.set's rows, with their search `documents`, to the Postgres
    authority, rechecking its head and, for a `semantic` write, the generations its
    verdict was reached at. When they
    moved, the commits in between are added to the verdict's peer rows and
    VerdictStale sends the write back to its verdict. What the head recheck holds the
    write to: `pg_memory.write_recheck`, and the key under the other name than the row's
    too (`_other_name_guard`)."""
    compare = bool(w.input.if_match_sha256)
    held = write_recheck(w.head, rows[0], compare=compare, restates=w.restated)
    guard = _other_name_guard(w)
    beside = {
        key: (
            write_recheck(head, rows[0], compare=compare, restates=w.restated)
            if head is not None
            else functools.partial(heads_unchanged(guard), key)
        )
        for key, head in guard.items()
    }
    admission = Admission(
        generations=dict(w.generations),
        # The memory.set's own key, and the other name's.
        recheck=lambda key, head: beside.get(key, held)(head),
        head_keys=tuple(guard),
        absent_keys=tuple(k for k, head in guard.items() if head is None),
    )
    if semantic and w.peer_rows is not None:
        admission.gap_check = pg_admission.set_gap_check(
            memory_type=w.input.memory_type,
            memory_key=w.input.memory_key,
            embedding=w.embedding,
            reach=w.max_distance,
            peer_ids={str(p.get("memory_id")) for p in w.peer_rows},
            user_id=w.input.user_id,
            write_scope=_write_scope(w.input),
        )
    try:
        return await pg_publish.commit(
            rows,
            targets=targets,
            admission=admission,
            idempotent=True,
            documents=documents or (),
        )
    except AdmissionMoved as moved:
        pg_admission.restart_on_policy(moved.generations)
        absorbed = None
        if semantic and w.peer_rows is not None and not isinstance(moved, PeerErased):
            assert w.admission_deadline is not None  # set where its verdict rounds start
            absorbed = await pg_admission.absorb(
                captured=admission.generations,
                moved=moved.generations,
                org=w.input.org,
                namespace=w.input.namespace,
                memory_type=w.input.memory_type,
                memory_key=w.input.memory_key,
                embedding=w.embedding,
                max_distance=w.max_distance,
                peers=w.peer_rows,
                user_id=w.input.user_id,
                write_scope=_write_scope(w.input),
                deadline=w.admission_deadline,
            )
        if absorbed is None:
            w.generations, w.peer_rows = {}, None
        else:
            w.generations, w.peer_rows = absorbed
        raise VerdictStale() from moved


def _other_name_guard(w: _SetWrite) -> dict[IdentityKey, Any]:
    """The key under the other name than the row's that the commit holds the write to, with
    the head it read there (None: none). The version the request is served there
    (`_SetWrite.existing`, which the guards and the precondition read) is held as the
    write's own head is, so a write under that name since, a conditional one included,
    sends this one back. A conditional write stored apart that is served no version is
    held to the target having no live head, its generation judged too
    (`Admission.absent_keys`), so a row created there since sends it back. Empty for any
    other write."""
    if w.existing is not None and w.existing is not w.head:
        return {identity_key(w.existing): w.existing}
    if w.input.if_match_sha256 and w.stored_apart:
        return {identity_key({**w.memory_row, "namespace": w.input.namespace}): None}
    return {}


def _read(w: _SetWrite) -> dict[str, MemoryRow]:
    """The live row the write read, by its key: a copy of it that committed while the
    write was in flight does not keep the write under it (`write_fence`)."""
    return {} if w.existing is None else {w.input.memory_key: w.existing}


async def _lift_before_insert(w: _SetWrite, ch: Any) -> None:
    """Move the row's version just above a delete of the key, or a copy of the row it
    replaces, that committed while it was in flight (`write_fence`); the embedding row is
    built from it afterwards. A write with `if_match_sha256` checked the row the delete
    removed, so it is refused."""
    await lift_before_insert(
        w.input.org,
        w.stored_in,
        [w.memory_row],
        [],
        conditional=bool(w.input.if_match_sha256),
        read=_read(w),
        ch=ch,
    )
    w.version = int(w.memory_row["version"])


async def _lift_after_insert(
    w: _SetWrite, ch: Any, embedding_rows: list[dict[str, Any]] | None = None
) -> int:
    """The row's version once it is in: written again above a memory.delete_version
    tombstone, or a copy of the row it replaces, that landed after the fence read
    (`write_fence`). A conditional write holds the key lock, which a delete takes too, but
    a copy does not."""
    await lift_after_insert(
        w.input.org,
        w.stored_in,
        [w.memory_row],
        embedding_rows or [],
        read=_read(w),
        ch=ch,
    )
    w.version = int(w.memory_row["version"])
    return w.version


def _whole_seconds(dt: datetime | None) -> datetime | None:
    """`dt` as the DateTime column stores it: naive UTC, whole seconds."""
    dt = to_naive_utc(dt)
    return dt.replace(microsecond=0) if dt else None


def _only_reinforces(w: _SetWrite) -> bool:
    """A restatement of the live row with every column below unchanged, each compared at its
    stored precision (Float32 confidence, whole-second DateTime); a restated rejected,
    superseded or conflicted row is served again, so it is a change."""
    if not w.restated:
        return False
    row, existing = w.memory_row, w.existing
    return (
        str(row.get("status") or "active") == str(existing.status or "active")
        and row.get("memory_type") == existing.memory_type
        and sorted(row.get("tags") or []) == sorted(existing.tags or [])
        and _whole_seconds(row.get("expires_at")) == _whole_seconds(existing.expires_at)
        and math.isclose(float(row.get("confidence") or 0.0), existing.confidence, rel_tol=1e-6)
        and _whole_seconds(row.get("valid_at")) == _whole_seconds(existing.valid_at)
        and _whole_seconds(row.get("valid_to")) == _whole_seconds(existing.valid_to)
        and str(row.get("sensitivity") or "") == str(existing.sensitivity or "")
        and sorted(row.get("files") or []) == sorted(existing.files or [])
        and str(row.get("source_resource_id") or "") == str(existing.source_resource_id or "")
        and str(row.get("source_class") or "") == str(existing.source_class or "")
    )


async def _announce_set(w: _SetWrite) -> None:
    """Announce the inserted row: `memory.written` for a new key, `memory.revised` for
    any change to a live key, nothing for a pure reinforcement or a proposal. Called
    once the row is in, whatever fails after it."""
    if _only_reinforces(w) or w.memory_row.get("status") == "proposed":
        return
    event: EventType = "memory.revised" if w.had_existing_row else "memory.written"
    await webhooks.announce([(event, w.memory_row)])


def _answers_at_commit(w: _SetWrite) -> bool:
    """Under Postgres, whether the write answers at its commit rather than after its
    publication. A write with relations, a 'high' row and a write of or over a profile
    section wait: edge closes, the high fence, profile.render and loom_search's profile leg
    read ClickHouse with no barrier."""
    types = (w.memory_row.get("memory_type"), getattr(w.existing, "memory_type", None))
    return (
        pg.enabled()
        and not w.input.relations
        and w.memory_row.get("sensitivity") != "high"
        and "profile" not in types
    )


def _graph_beside_answer(w: _SetWrite) -> bool:
    """A revision that answers at its commit: its graph work waits for its publication
    beside the answer (`_revision_graph_beside`), not in the request."""
    return w.had_existing_row and _answers_at_commit(w)


async def _revision_graph_beside(w: _SetWrite, ch: Any) -> None:
    """A revision that answered at its commit: its projection, relations and follow in a
    task beside the answer, recorded in flight first unless it only reinforces its row."""
    from server.memory.app import graph_write_marks

    input = w.input
    moves = not _only_reinforces(w)
    if w.stored_apart:  # no graph of its own: the follow of the rows it retired alone
        await _relations_and_follow(w, ch)
        return

    async def graph() -> None:
        if moves:
            # In flight until ClickHouse has the row: a walk after the record ends memoizes
            # what it reads there, and the lane's insert of the row marks no graph write.
            await pg_publish.own_write_published()
        if w.projects_graph:
            await asyncio.gather(
                *_entity_projection_tail(
                    input,
                    memory_id=w.memory_id,
                    content_sha256=w.new_sha,
                    revised=True,
                    answered_at_commit=True,
                )
            )
        await _relations_and_follow(w, ch)

    org, namespace = input.org, input.namespace
    task = after_write.schedule(graph(), name="loom-set-revision-graph", scope=(org, namespace))
    if moves:
        await graph_write_marks.track(org, namespace, task)


async def _relations_and_follow(w: _SetWrite, ch: Any) -> None:
    """The relations and entity types the write states (a revision's relations also close
    the facts its value dropped), then the follow of the rows it retired, which sees the
    successor they state. A plain insert retires none."""
    input = w.input
    if not w.stored_apart:
        await asyncio.gather(
            project_stated_relations(
                w.memory_row,
                input.value,
                input.relations,
                revised=w.had_existing_row,
                op="memory.set",
                ch=ch,
            ),
            project_stated_types(
                w.memory_row,
                w.noted.types,
                input.relations,
                sent=input.entity_types or (),
                revised=w.had_existing_row,
                also_named=w.existing.entities if w.existing is not None else (),
                keep_from=None,
                op="memory.set",
                ch=ch,
            ),
        )
    follow_beside_response(
        org=input.org,
        namespace=w.stored_in,  # the rows the write retired are stored beside it
        pairs=w.follows,
        op="memory.set",
        agent=input.agent,
        user_id=input.user_id,
    )


async def _audit_set_receipt(
    input: MemorySetInput,
    *,
    ch: Any,
    memory_id: str,
    content_hash: dict[str, str],
    source_class: str,
    verdict: str,
    actor: str,
    memory_row: Mapping[str, Any],
) -> None:
    """A committed point write's receipt, never its value, and of a `high` one no hash
    (`sensitivity.receipt_hash`), under the op that wrote it (`_audited_as`): with the
    write's label fields, and the references it cited, when its wire handler computed
    one, and the label of `memory_row`, the version row it stored, when that row is
    labelled (`audit_label.subject_field`)."""
    from server.observability import audit as _audit_mod

    # Native commits already own a durable revision receipt and its delivery debt.
    native = pg.enabled()
    emit = _audit_mod.emit if native else _audit_mod.emit_strict
    destination = {} if native else {"ch": ch}
    try:
        await emit(
            event_type=input._audited_as,
            org=input.org,
            namespace=input.namespace,
            actor=actor,
            subject={
                "memory_key": input.memory_key,
                "memory_id": memory_id,
                **content_hash,
                "source_class": source_class,
                "verdict": verdict,
                "pinned": bool(input.pinned),
                **labels.audit_fields(input._label),
                **audit_label.subject_field(memory_row),
            },
            **destination,
        )
    except Exception as e:  # Report the receipt failure without implying a rollback.
        # The row is stored and nothing writes this receipt later: the count is its trace.
        _audit_mod.count_dropped("memory.set", 1)
        log.error("memory.set: audit receipt was not acknowledged: %s", error_summary(e))
        raise BackendUnavailableError(
            "memory was written but its audit receipt was not acknowledged; "
            "read the current memory before retrying",
            operation="memory.set.audit",
            outcome_unknown=True,
        ) from e


async def _land_plain_row(w: _SetWrite, ch: Any, *, high: bool) -> int:
    """Write the plain row and announce it, and fence a 'high' one whenever it may be in:
    under Postgres committed for the publication lanes, on ClickHouse inserted and lifted
    above a delete that landed meanwhile. Returns the version it landed at."""
    from server.observability.otel import traced

    memory_row = w.memory_row

    def _fence() -> list[tuple[Any, int]]:
        return [(identity_key(memory_row), int(memory_row["version"]))] if high else []

    if pg.enabled():
        # No verdict to keep: only its head and the policy it was guarded under, so
        # nothing waits on search. The publish retires a head's vectors (`OLD_VECTORS`).
        w.generations = dict(w.policy)
        async with fenced_once_committed(_fence, op="memory.set", ch=ch) as answer:
            with traced("pg.commit.memory"):
                committed = await commit_set_rows(w, [memory_row], MEMORY_ROW | AUDIT_ROW)
            answer.mark_committed()
            w.inserted = True
            try:
                wait = not _answers_at_commit(w)
                with traced("pg.publish", wait=wait):
                    await pg_publish.publish(committed, wait=wait)
            except pg_lease.PublicationPending as e:
                w.pending = e  # committed: what follows still runs
            finally:
                await _announce_set(w)  # committed, whatever failed after it
            return w.version
    return await _land_plain_clickhouse(w, ch, high=high)


async def _receipt_for_set(w: _SetWrite, ch: Any, verdict: str = "") -> None:
    try:
        await _audit_set_receipt(
            w.input,
            ch=ch,
            memory_id=w.memory_id,
            content_hash=receipt_hash({**w.memory_row, "content_sha256": w.new_sha}),
            source_class=w.source_class,
            verdict=verdict,
            actor=w.writer_actor or "-",
            memory_row=w.memory_row,
        )
    except BackendUnavailableError as error:
        w.pending = w.pending or error


def _read_heads(w: _SetWrite) -> dict[IdentityKey, MemoryRow | None]:
    """The head the write read under each name it lands over: a deleted one too, None for
    none. The version it is served can be under a different name from its target."""
    heads = {identity_key(w.memory_row): w.head}
    if w.existing is not None and w.existing is not w.head:
        heads[identity_key(w.existing)] = w.existing
    return heads


async def _land_plain_clickhouse(w: _SetWrite, ch: Any, *, high: bool, verdict: str = "") -> int:
    import server.memory.store as memory_repo
    from server.observability.otel import traced

    memory_row = w.memory_row
    sent = False
    version = int(memory_row["version"])

    def mark_sent() -> None:
        nonlocal sent
        sent = True

    def mark_inserted() -> None:
        w.inserted = True

    async def safety() -> None:
        nonlocal version
        try:
            version = await _lift_after_insert(w, ch)
        finally:
            await _announce_set(w)
        await memory_repo.tombstone_vectors_of(w.existing, version=memory_row["version"], ch=ch)

    try:
        try:
            with traced("ch.insert.memory", table="loom.memory"):
                await insert_memory_versions(
                    [memory_row],
                    ch=ch,
                    read_heads=_read_heads(w),
                    starts_over=True,
                    on_send=mark_sent,
                    on_inserted=mark_inserted,
                )
        finally:
            if w.inserted:
                await finish_followups(
                    after_write.await_followups([_receipt_for_set(w, ch, verdict), safety()]),
                    name="memory.set.followups",
                )
        return version
    finally:
        if high and sent:
            await fence_high([(identity_key(memory_row), int(memory_row["version"]))], ch=ch)


async def _refuse_as_commit(w: _SetWrite, ch: Any) -> None:
    """A dry run of a write that would insert its row: the refusal the commit's
    refused-value check gives the row (`refusals.check_rows`), which nothing before the
    commit reads. The commit runs that check after its admission, so a dry run runs it
    after every other refusal it answers. For an entry of a batch written alone that is the
    admission's too, since a batch answers what a required suite holds. A merge and a
    pinned rejection insert no row, and are answered before it as the write answers them."""
    if w.input._audited_as != "memory.set" and w.pair is not None:
        await early_admission.admit_early(w.memory_row, w.pair, ch=ch)
    await refusals.check_rows(ch, [w.memory_row])


async def _set_plain_insert(w: _SetWrite, ch: Any) -> MemorySetOutput:
    """Phase 7 of memory.set: the non-embedded write — one loom.memory row, no peers.

    Taken for a non-searchable type or a 'high' sensitivity row. A dry run
    answers without writing; otherwise insert, project entities, count.
    """
    from server.observability import degradations as _degradations

    input, retyped_from, version = w.input, w.retyped_from, w.version
    memory_id, new_sha, memory_row = w.memory_id, w.new_sha, w.memory_row
    had_existing_row = w.had_existing_row

    if input.dry_run:
        # No embedding and no peers to check, and nothing written: the answer is "this
        # would be a plain insert", unless its commit would refuse the value.
        await _refuse_as_commit(w, ch)
        return MemorySetOutput(
            retyped_from=retyped_from,
            version=0,
            pinned=input.pinned,
            memory_id=memory_id,
            content_sha256=new_sha,
            namespace=input.namespace,
            memory_key=input.memory_key,
            degraded=_degradations.current(),
            noop=True,
            dry_run=True,
        )
    if not pg.enabled():  # under Postgres the commit orders the write after a delete
        await _lift_before_insert(w, ch)
    high = memory_row.get("sensitivity") == "high"
    try:
        version = await _land_plain_row(w, ch, high=high)
    finally:
        if w.inserted:
            await finish_followups(_plain_graph_followups(w, ch), name="memory.set.graph")
    # Non-searchable types skip the conflict check entirely, so there is no
    # verdict to map: the insert always happened.
    count_write("updated" if had_existing_row else "created")
    return MemorySetOutput(
        retyped_from=retyped_from,
        version=version,
        pinned=input.pinned,
        memory_id=memory_id,
        content_sha256=new_sha,
        namespace=input.namespace,
        memory_key=input.memory_key,
        degraded=_degradations.current(),
        # No verdict to report; the row's status still says it is stored, or waits for review.
        status=str(memory_row.get("status") or "active"),
    )


async def _plain_graph_followups(w: _SetWrite, ch: Any) -> None:
    """A receipt failure must not leave the previous value's graph live."""
    input, memory_id, new_sha = w.input, w.memory_id, w.new_sha
    memory_row, had_existing_row = w.memory_row, w.had_existing_row
    high = memory_row.get("sensitivity") == "high"
    # A high row's value is never mined into the graph; the entities its writer declared
    # still project. Fenced on its value as `_set_post_insert` projects it: a revision
    # awaits it, unless it answered at its commit, and a first write leaves it running
    # beside the response.
    declared = declared_entities(input.entities) if high else None
    _note_revised_value(w)
    if _graph_beside_answer(w):
        await _revision_graph_beside(w, ch)
        return
    if (not high or declared) and w.projects_graph:
        await asyncio.gather(
            *_entity_projection_tail(
                input,
                memory_id=memory_id,
                content_sha256=new_sha,
                revised=had_existing_row,
                ents=declared,
                high=high,
                answered_at_commit=_answers_at_commit(w),
            )
        )
    if high and had_existing_row and owes_undeclared_drop(w.existing, declared or []):
        # Made high over a value it held: what its text gave the graph goes.
        await drop_undeclared_edges_beside(
            input, {memory_id: int(memory_row["version"])}, op="memory.set"
        )
    await _relations_and_follow(w, ch)


async def _set_embed(w: _SetWrite, embedder: Any) -> None:
    """Phase 8 of memory.set: the excerpt and both vectors (value axis, key axis).

    Sets embedder, excerpt, embedding, key_embedding and key_text ("" when the
    key has no axis text, in which case key_embedding is all zeros), and with a live
    value replaced, its vector from the same request (retired_embedding).
    """
    from server.observability.otel import traced

    input, serialized_value = w.input, w.serialized_value

    # Procedural rows carry their graph, counters and trace log in the value; embedding that
    # JSON would let statistics churn drift the situation vector on every evolve. Embed and
    # excerpt the procedure's text only (situation, name, steps); the verbatim value column
    # is untouched.
    excerpt, embed_text, key_text = embedding_texts(
        input.memory_type, input.value, serialized_value, input.memory_key
    )
    retired = restates.set_retired_text(w)
    texts = [embed_text, key_text] if key_text else [embed_text]
    with traced("embed.compute", model=embedder.model_name, excerpt_len=len(excerpt)):
        vectors, w.retired_embedding = await restates.embed_with_retired(embedder, texts, retired)
    w.embedder = embedder
    w.excerpt = excerpt
    w.embedding = vectors[0]
    w.key_embedding = vectors[1] if key_text else [0.0] * embedder.dim
    w.key_text = key_text


async def _set_conflict_verdict(
    w: _SetWrite, _cfg_task: Any
) -> tuple[Any, Any, list[Any], MemorySetOutput | None]:
    """Phase 9 of memory.set: the semantic conflict verdict against the peers.

    Returns (the awaited write config, the conflict result, the peers for the
    response, a dry run's "rejected" answer or None). A real write that hits
    a pinned peer raises 409 PINNED_CONFLICT here.
    """
    from server.observability import degradations as _degradations

    input, retyped_from, memory_id, new_sha = w.input, w.retyped_from, w.memory_id, w.new_sha
    _cfg, conflict_result = await conflict_check(w, _cfg_task)
    # The rows the verdict was reached against ride the response so the caller can act on
    # the verdict without a second read.
    peers_out = set_peers(conflict_result)
    if conflict_result.verdict == "rejected" and input.dry_run:
        # A dry run answers the question it was asked — "what would happen?" — as a verdict,
        # not as the 409 the real write would raise, which it keeps for an in-process
        # caller. Nothing is written or counted.
        out = MemorySetOutput(
            retyped_from=retyped_from,
            version=0,
            pinned=input.pinned,
            memory_id=memory_id,
            content_sha256=new_sha,
            namespace=input.namespace,
            memory_key=input.memory_key,
            degraded=_degradations.current(),
            conflict_verdict="rejected",
            peers=peers_out,
            next=set_next_hint(
                "rejected", peers_out, blocker_key=pinned_blocker(conflict_result)[1]
            ),
            noop=True,
            dry_run=True,
        )
        out._refusal = labels.refused_detail(pinned_peer_refusal(conflict_result))
        return _cfg, conflict_result, peers_out, out
    if conflict_result.verdict == "rejected":
        # Counted at the handler boundary via _WRITE_OUTCOME_BY_ERROR_CODE.
        raise pinned_peer_refusal(conflict_result)
    return _cfg, conflict_result, peers_out, None


async def conflict_check(
    w: _SetWrite, cfg_task: Any, *, inserted: tuple[int, int] | None = None
) -> tuple[Any, Any]:
    """The write config and the conflict check's result for the row `w` holds and its
    vectors: an undecided row or a distilled event disputes nothing, and a held row is not
    demoted. A pinned peer raises nothing here: its verdict is `rejected`. `inserted`: the
    row is in already, as `check_on_commit` takes it."""
    from server.observability.otel import traced

    input, serialized_value, embedding = w.input, w.serialized_value, w.embedding

    # The semantic conflict check, in the row's scope: clear, merge (a canonical-form
    # match), duplicate, refines, conflict (close but different peers) or rejected (a close
    # pinned row of another key). What each does is its caller's.
    from server.memory.app.conflicts import check_on_commit, nearest_noted

    with (
        traced("conflicts.check_on_commit", memory_type=input.memory_type),
        nearest_noted(input._near),
    ):
        _cfg = await cfg_task
        check_kwargs = _cfg.check_kwargs()
        if pg.enabled():
            check_kwargs["resolved_policy"] = await _pg_peer_rows(w, _cfg)
        conflict_result = await check_on_commit(
            candidate_rows=w.peer_rows if pg.enabled() else None,
            org=input.org,
            namespace=input.namespace,
            agent=input.agent,
            memory_type=input.memory_type,
            memory_key=input.memory_key,
            new_value=serialized_value,
            new_embedding=embedding,
            new_run_id=input.run_id,
            new_user_id=input.user_id,
            new_valid_at=conflict_date(input.valid_at, input.valid_to),
            write_scope=_write_scope(input),
            write_tags=input.tags or (),
            undecided=memory_stage.row_stage(w.memory_row) == "undecided",
            ended=memory_stage.row_ended(w.memory_row),
            label_set_id=_label_set_id(input),
            inserted=inserted,
            **check_kwargs,
        )
    # An undecided write, or a distilled event, disputes nothing: its conflict lands clear,
    # owing no judgement.
    conflict_result = memory_stage.undisputed(
        conflict_result,
        input.memory_type,
        input.tags or (),
        pinned=input.pinned,
        person_attested=_attested(w),
        source_trace=str(w.memory_row.get("source_trace") or ""),
    )
    if w.held and conflict_result.verdict != "merge":  # a merge leaves the row as it is
        conflict_result = protection.undemoted(conflict_result, w.existing)
    if w.stored_apart:
        conflict_result = _within_shadow(conflict_result, w.stored_in)
    return _cfg, conflict_result


async def _pg_peer_rows(w: _SetWrite, cfg: Any) -> str:
    """The peer rows a Postgres-authority verdict is reached against, fetched here and
    passed in so a commit landing during the check can be added to them
    (`pg_admission.absorb`) instead of reading them all again; returns the namespace's
    conflict policy, resolved first (an `append_only` namespace, and a row
    `memory_stage.reads_no_peer` names, read no peer). The vectors are scanned with sequential
    consistency: every row the captured watermark counts as published is visible to the
    check, on any replica. The scoped peers' rows are then read from their heads, which no
    projection trails; a head that moved since the capture is in the gap the commit reads."""
    from server.core.ch import get_client, sequential_reads
    from server.memory.app.conflicts import namespace_conflict_policy, peer_distance, peer_rows
    from server.memory.domain.conflicts import APPEND_ONLY_POLICY

    input = w.input
    policy = cfg.policy or await namespace_conflict_policy(
        input.org, input.namespace, ch=get_client()
    )
    if w.peer_rows is None:
        if memory_stage.reads_no_peer(w.memory_row):
            w.peer_rows = []  # its verdict reads no peer, and has no reach
        else:
            w.max_distance = await peer_distance(input.org, input.namespace, input.memory_type, cfg)
            if policy == APPEND_ONLY_POLICY:
                w.peer_rows = []  # no verdict reads them
            else:
                with sequential_reads():
                    w.peer_rows = await peer_rows(
                        org=input.org,
                        namespace=input.namespace,
                        memory_type=input.memory_type,
                        memory_key=input.memory_key,
                        embedding=w.embedding,
                        max_distance=w.max_distance,
                        user_id=input.user_id,
                        write_scope=_write_scope(input),
                        from_heads=True,
                        label_set_id=_label_set_id(input),
                    )
    return str(policy)


def _within_shadow(result: ConflictResult, shadow: str) -> ConflictResult:
    """`result` for a write stored in `shadow`: a `refines` verdict over the peers stored
    there alone, the rows of the write's own label set, which have its readers, and clear
    with no such peer left: a retirement of a row of the target would show a reader of the
    target alone a change made from what it may not read. A `conflict` is clear and flags
    no row, since no operation settles a pair stored in a shadow and the conflict resolver
    judges none, and so is the `conflict` a `refines` verdict lands as when a peer of
    higher standing stays live (`apply_refines`, `refused_refines`)."""
    if result.verdict not in ("conflict", "refines"):
        return result
    refined = [p for p in result.refined_peers if p.namespace == shadow]
    if result.verdict == "refines" and refined:
        peers = [p for p in result.peers if p.namespace == shadow]
        return replace(result, peers=peers, refined_peers=refined)
    return replace(result, verdict="clear", peers=[], refined_peers=[])


def _label_set_id(input: MemorySetInput) -> int:
    """The label set the write's row is stored with, 0 for an unlabelled one: its peers are
    the rows of the same readers (`conflicts.check_on_commit`)."""
    return input._label.label_set_id if input._label is not None else 0


def _writers_own(row: Any, input: MemorySetInput) -> bool:
    """The same agent and user: another session of theirs is still theirs."""
    return (row.agent, row.user_id) == (input.agent, input.user_id)


def restates_open_idea(w: _SetWrite, merged_into: Any) -> bool:
    """Whether `w`, a decided save, says again what `merged_into` holds as an idea nobody
    decided."""
    return (
        merged_into is not None
        and memory_stage.row_stage(merged_into) == "undecided"
        and memory_stage.row_stage(w.memory_row) != "undecided"
    )


def _still_undecided(w: _SetWrite, merged_into: Any) -> list[str]:
    """What a decided save that merged into an open idea is told: no row was written, so
    the idea still reads undecided. memory.update finds the key whoever wrote it, where a
    second memory.set from another agent, user or session would merge again."""
    if not restates_open_idea(w, merged_into):
        return []
    return [
        f"still_undecided: {merged_into.memory_key!r} holds this text as an idea nobody "
        "decided, and nothing was written. Until it is decided, automatic recall serves "
        "neither. To decide it, send memory.update for that key "
        "with its current `tags` except `decision:proposed`. When the user decided it, send "
        "the `kept_tags` memory.get answers instead, which mark the text as said by the user; "
        "an idea only the assistant said stays undecided without them."
    ]


async def _set_merge(
    w: _SetWrite, ch: Any, _cfg: Any, conflict_result: Any, peers_out: list[Any]
) -> MemorySetOutput:
    """Phase 10 of memory.set: the `merge` verdict — the store already held the fact.

    No row is inserted: count the drop, read the row merged into, answer
    (dry run: without side effects) or reinforce the peer and count the merge.
    """
    from server.memory.app import conflicts as _cf
    from server.observability import degradations as _degradations

    input, retyped_from, version, new_sha = w.input, w.retyped_from, w.version, w.new_sha

    # Caller is restating an existing memory: return the existing id, no INSERT.
    # content_sha256 reflects the live row. A merge is a write that left no row: count it by
    # scope so a cross-run merge is visible the hour it happens. Fail-open.
    if not input.dry_run:
        record_drop(
            input.org,
            input.namespace,
            "conflict.merge",
            conflict_result.merge_scope or "unscoped",
            item=input.memory_key,
        )
    import server.memory.store as memory_repo

    existing = await memory_repo.get_by_id(
        conflict_result.existing_memory_id or "",
        org=input.org,
        namespace=input.namespace,
        fresh=True,
        strong=True,  # the conflict check just saw it; read the latest head
        scope=WHOLE_NAMESPACE,
        include_usage_totals=True,  # earlier merges' evidence events count
    )
    # A row outside the caller's read scope (or one a bounded read could not
    # check) still absorbs the write, but the answer names no id, hash or key of it.
    merged_into_id = conflict_result.existing_memory_id or ""
    if not _peer_in_read_scope(existing):
        existing, merged_into_id = None, ""
    existing_sha = (
        served_content_sha256(existing.value)
        if existing is not None and existing.value is not None
        else new_sha
    )
    # A merge the store has seen before: the row was already reinforced, by a same-key
    # restatement or by an earlier merge's evidence event.
    repeated_merge = bool(
        existing is not None
        and (
            int(getattr(existing, "evidence_count", 1) or 1) > 1
            or int(getattr(existing, "reinforcement_count", 1) or 1) > 1
        )
    )
    merge_peers = peers_out
    if not merge_peers and existing is not None:
        # The canonical match may not be among the cosine peers list (a same-content match
        # under another identity); name the row the write merged into.
        from server.memory.api.models_common import MemorySetPeer, set_peer_excerpt

        merge_peers = [
            MemorySetPeer(
                memory_id=str(getattr(existing, "memory_id", "") or ""),
                memory_key=str(getattr(existing, "memory_key", "") or ""),
                excerpt=set_peer_excerpt(json.dumps(existing.value, default=str)),
                valid_at=getattr(existing, "valid_at", None),
                similarity=1.0,
                source_class=copied_of(str(getattr(existing, "source_class", "") or "")),
            )
        ]
    # The facts named are the merged row's only when it is the writer's own: another's
    # row would hold them open for as long as it lives. A write stored apart (a labelled
    # one) adds no evidence and no fact to the row it merged into: the target's readers
    # may not read what the write was derived from.
    own_row = existing if existing is not None and _writers_own(existing, input) else None
    merged_into_key = _merged_into_key(existing, input)
    apart = w.stored_apart
    unlinked = ""
    if input.relations and apart:
        unlinked = UNLINKED_APART
    elif input.relations and own_row is None:
        unlinked = UNLINKED_NOT_YOURS
    hint = set_next_hint(
        "merge",
        merge_peers,
        repeated_merge=repeated_merge,
        relations_unlinked=unlinked,
        merged_into_key=merged_into_key,
        merged_into_user=_merged_into_user(existing, input) if merged_into_key else "",
    )
    advisories = _still_undecided(w, existing)
    if input.dry_run:
        # The verdict without the side effects: no evidence event, no
        # drop counter, no write tick.
        return MemorySetOutput(
            advisories=advisories,
            retyped_from=retyped_from,
            version=0,
            pinned=input.pinned,
            memory_id=merged_into_id,
            content_sha256=existing_sha,
            namespace=input.namespace,
            memory_key=input.memory_key,
            merged_into_key=merged_into_key,
            degraded=_degradations.current(),
            conflict_verdict="merge",
            peers=merge_peers,
            next=hint,
            noop=True,
            dry_run=True,
        )
    # Auto-reinforce: bump evidence_count on the existing row when the
    # namespace policy is "auto_reinforce", unless the caller asked for none. Fire-and-forget.
    if merged_into_id and not apart and input._reinforce:  # never a row outside the read scope
        await _cf.auto_reinforce_peer(input, merged_into_id, ch=ch, cfg=_cfg)
    stated: list[Awaitable[None]] = []
    if input.relations and own_row is not None and not apart:
        # The row keeps its value, so it dropped no fact: nothing to reconcile.
        stated.append(
            project_stated_relations(
                own_row.model_dump(),
                own_row.value,
                input.relations,
                revised=False,
                op="memory.set",
                ch=ch,
            )
        )
    if w.noted.types is not None and own_row is not None and not apart:
        # Over the value the row holds, which its type rows already type.
        stated.append(
            project_stated_types(
                own_row.model_dump(),
                w.noted.types,
                input.relations,
                sent=input.entity_types or (),
                revised=True,
                also_named=w.memory_row.get("entities", ()),  # the write's, beside the row's
                keep_from=None,
                typed_at=naive_utc_now(),
                op="memory.set",
                ch=ch,
            )
        )
    await asyncio.gather(*stated)
    # Canonical-form match: the caller restated a memory Loom already had.
    # No row was inserted, so this is the outcome that separates "still
    # ingesting" from "only ever hearing the same things again".
    count_write("merged")
    out = MemorySetOutput(
        advisories=advisories,
        retyped_from=retyped_from,
        version=version,
        pinned=input.pinned,
        memory_id=merged_into_id,
        content_sha256=existing_sha,
        namespace=input.namespace,
        memory_key=input.memory_key,
        merged_into_key=merged_into_key,
        degraded=_degradations.current(),
        conflict_verdict="merge",
        peers=merge_peers,
        next=hint,
        # The first-class noop: the store already held the fact; the row above was reinforced
        # and nothing was written.
        noop=True,
    )
    # Its relations and types are stated on the writer's own row it merged into, unless the
    # write is stored apart.
    out._states_facts = (
        (bool(input.relations) or w.noted.types is not None)
        and own_row is not None
        and not apart
        and states_graph_facts(own_row.model_dump())
    )
    return out


def _set_dry_run_answer(
    w: _SetWrite, conflict_result: Any, peers_out: list[Any], duplicate_of_id: str
) -> MemorySetOutput:
    """Phase 11 of memory.set: a dry run's answer for an insertable verdict (nothing written)."""
    from server.observability import degradations as _degradations

    input, retyped_from, memory_id, new_sha = w.input, w.retyped_from, w.memory_id, w.new_sha
    # A proposal replaces nothing (`apply_refines`).
    replaced = [] if input.proposed else conflict_result.refined_peers

    return MemorySetOutput(
        retyped_from=retyped_from,
        version=0,
        pinned=input.pinned,
        memory_id=memory_id,
        content_sha256=new_sha,
        duplicate_of=peer_id_in_read_scope(conflict_result, duplicate_of_id),
        namespace=input.namespace,
        memory_key=input.memory_key,
        degraded=_degradations.current(),
        conflict_verdict=conflict_result.verdict,
        peers=peers_out,
        next=set_next_hint(
            conflict_result.verdict,
            peers_out,
            restore=restore_calls(replaced, input),
        ),
        noop=True,
        dry_run=True,
    )


async def _insert_row_and_vector(w: _SetWrite, ch: Any, embedding_row: dict[str, Any]) -> None:
    """The version row, then its embedding row; under the Postgres authority, committed
    there with the embedding row's vectors staged for the publication lanes, the write
    answering at its commit or once they publish it (`_answers_at_commit`)."""
    from server.observability.otel import traced

    memory_row = w.memory_row
    if pg.enabled():
        with traced("pg.commit.memory"):
            committed = await commit_set_rows(
                w,
                [memory_row],
                MEMORY_ROW | SEARCH_DOC | AUDIT_ROW,
                semantic=True,
                documents=[embedding_row],
            )
        w.inserted = True
        pg_admission.remember(identity_key(memory_row), int(memory_row["version"]), w.embedding)
        try:
            wait = not _answers_at_commit(w)
            with traced("pg.publish", wait=wait):
                await pg_publish.publish(committed, wait=wait)
        finally:
            await _announce_set(w)  # committed, whatever failed after it
        return

    w.inserted = False

    def mark_inserted() -> None:
        w.inserted = True

    async def _insert_memory() -> None:
        with traced("ch.insert.memory", table="loom.memory"):
            await insert_memory_versions(
                [memory_row],
                ch=ch,
                read_heads=_read_heads(w),
                starts_over=True,
                on_inserted=mark_inserted,
            )

    async def _insert_embedding() -> None:
        with traced(
            "ch.insert.memory_embeddings",
            table="loom.memory_embeddings",
            embedding_dim=w.embedder.dim,
        ):
            import server.memory.store as memory_repo

            await memory_repo.insert_embedding_rows([embedding_row], ch=ch)

    try:
        await _insert_memory()
        await _insert_embedding()
        await _lift_after_insert(w, ch, [embedding_row])
    finally:
        if w.inserted:
            await finish_followups(_announce_set(w), name="memory.set.announce")


async def _set_dual_write(w: _SetWrite, ch: Any, _cfg: Any, conflict_result: Any) -> Any:
    """Phase 12 of memory.set: the version row and its embedding row, then the peer links.

    Builds the full-column embedding row, inserts it after the memory row,
    then flags `conflict` peers or applies a `refines` supersession — after the
    insert, so the new id exists. Returns the verdict that landed: `clear` when no
    peer was left live to flag.
    """
    from server.memory.app.conflicts import mark_peers_conflicted, same_key_mark
    from server.observability.otel import traced

    input, memory_id, memory_row = w.input, w.memory_id, w.memory_row
    embedder, excerpt, embedding = w.embedder, w.excerpt, w.embedding
    key_embedding, key_text = w.key_embedding, w.key_text
    # Owed a judgement when the check asks the conflict resolver to look, or another
    # session holds this key where the row lands.
    mark = await same_key_mark(
        conflict_result,
        org=input.org,
        namespace=w.stored_in,
        memory_row=memory_row,
        policy=_cfg.policy,
    )

    import server.memory.store as memory_repo

    if not pg.enabled():  # under Postgres the commit orders the write after a delete
        await _lift_before_insert(w, ch)
    # build_embedding_row fills every persisted column so a later RMT version
    # can't resurrect a default over a real value. Denormalized columns let
    # memory.search read them without a join back to loom.memory.
    embedding_row = memory_repo.search_document_row(
        memory_row,
        embedding_model=embedder.model_name,
        embedding=embedding,
        key_embedding=key_embedding,
        key_text=key_text,
        excerpt=excerpt,
        conflict_checked_at=mark,
    )

    try:
        await _insert_row_and_vector(w, ch, embedding_row)
    except pg_lease.PublicationPending as e:
        # Committed: the write's own follow-ups still run, and the caller is told
        # afterwards (`settled`).
        w.pending = e
    except BaseException:  # acknowledged rows still owe their receipt when publication is cancelled
        # Under Postgres the commit holds the receipt.
        if w.inserted and not pg.enabled():
            verdict = "duplicate" if w.memory_row.get("duplicate_of") else conflict_result.verdict
            await finish_followups(_receipt_for_set(w, ch, verdict), name="memory.set.receipt")
        raise
    # Its version was drawn when the write began: a slow write indexes its own BM25 stats
    # (under Postgres the lane that sends it does).
    if not pg.enabled():
        after_write.index_late_rows([embedding_row], ch=ch)

    # Post-insert (so the new row's UUID exists for the cross-link): flag
    # both the new row and every close-but-different peer as conflicted. A write stored
    # apart flags none (`_within_shadow`, `mark_peers_conflicted`).
    if conflict_result.verdict == "conflict":
        with traced("conflicts.mark_peers", peers=len(conflict_result.peers)):
            landed = await mark_peers_conflicted(
                org=input.org,
                new_memory_id=memory_id,
                peer_ids=[p.memory_id for p in conflict_result.peers],
                namespace=input.namespace,
            )
        if landed == "conflict":
            w.flagged.add(memory_id)
        else:
            # Every peer, or the new row itself, retired before the mark:
            # nothing was flagged.
            conflict_result = replace(conflict_result, verdict="clear", peers=[])
    elif conflict_result.verdict == "refines" and conflict_result.refined_peers:
        # A templated substitution supersedes the rows it replaces; nothing is
        # flagged, nothing is deleted.
        from server.memory.app.conflicts import apply_refines
        from server.memory.domain.conflicts import refused_refines

        refused: list[str] = []
        with traced("conflicts.apply_refines", peers=len(conflict_result.refined_peers)):
            await apply_refines(
                org=input.org,
                namespace=w.stored_in,
                new_memory_id=memory_id,
                new_memory_key=input.memory_key,
                refined_peers=conflict_result.refined_peers,
                ch=ch,
                follows=w.follows,
                refused=refused,
                replaced=w.replaced,
                flagged=w.flagged,
            )
        conflict_result = refused_refines(conflict_result, refused)
        if w.stored_apart:
            conflict_result = _within_shadow(conflict_result, w.stored_in)
    return conflict_result


async def _set_after_write(
    w: _SetWrite,
    ch: Any,
    _cfg: Any,
    conflict_result: Any,
    duplicate_of_id: str,
    peers_out: list[Any],
) -> MemorySetOutput:
    """Phase 13 of memory.set: after-write work on the inserted row, then the answer.

    Post-insert projections (audit, supersession, entities — _set_post_insert), then the
    stated relations and the follow, with a long value's verbatim chunks and the restate
    probe of the value it replaced (`restates.after_set`) run beside them; then the write
    tick and the response.
    """
    from server.memory.app import set_chunks as _set_chunks
    from server.observability import degradations as _degradations

    input, retyped_from, version, memory_id = w.input, w.retyped_from, w.version, w.memory_id
    new_sha = w.new_sha
    embedder, had_existing_row = w.embedder, w.had_existing_row

    async def _projections() -> None:
        beside = _graph_beside_answer(w)
        await _set_post_insert(
            w,
            ch=ch,
            cfg=_cfg,
            verdict="duplicate" if duplicate_of_id else conflict_result.verdict,
            project=not beside,
        )
        if beside:
            await _revision_graph_beside(w, ch)
        else:
            await _relations_and_follow(w, ch)

    async def _chunks() -> int:
        # Written after the row is in and never as a condition of it. A duplicate writes
        # none: its canonical answers for it.
        if duplicate_of_id:
            return 0
        stored = input
        if w.stored_apart:  # the chunks of a row in a shadow are the shadow's
            stored = input.model_copy(update={"namespace": w.stored_in})
        return await _set_chunks.write_set_chunks_fail_open(
            stored, ch=ch, embedder=embedder, head=w.memory_row
        )

    # The restate probe reads beside them: it reads rows of other keys only, and flags
    # them after the response.
    _, chunks_written, _ = await after_write.await_followups(
        [_projections(), _chunks(), restates.after_set(w, conflict_result, _cfg)]
    )
    # The insert happened either way; the verdict says what kind of row it is.
    count_write(_set_write_outcome(duplicate_of_id, conflict_result.verdict, had_existing_row))
    return MemorySetOutput(
        retyped_from=retyped_from,
        version=version,
        pinned=input.pinned,
        memory_id=memory_id,
        content_sha256=new_sha,
        duplicate_of=peer_id_in_read_scope(conflict_result, duplicate_of_id),
        namespace=input.namespace,
        memory_key=input.memory_key,
        degraded=_degradations.current(),
        conflict_verdict=conflict_result.verdict,
        peers=peers_out,
        next=set_next_hint(
            conflict_result.verdict,
            peers_out,
            restore=restore_calls(w.replaced, input),
        ),
        chunks_written=chunks_written,
        status=_stored_status(w),
    )


def _stored_status(w: _SetWrite) -> str:
    """The status the inserted row holds once its follow-ups ran: `conflicted` when one of
    them flagged it (`w.flagged`: a conflict's mark, or `refuse_outranked` for a refused
    substitution or same-key retirement), except a proposal, which keeps its status."""
    status = str(w.memory_row.get("status") or "active")
    return "conflicted" if w.memory_id in w.flagged and status != "proposed" else status


def _attested(w: _SetWrite) -> bool:
    """Whether a person's attestation binds the text the row stores: the live row's, which a
    revision carries, or the one a person's own edit writes (`protection.vouched`)."""
    row = w.memory_row
    return memory_stage.person_attested(
        row.get("verified_by"), row.get("verified_sha256"), w.new_sha
    )


def _same_key_batch(
    input: MemorySetInput,
    memory_id: str,
    *,
    expires_at: datetime | None,
    person_attested: bool = False,
) -> list[dict[str, Any]]:
    """The one-row batch same-key supersession takes, with the serialized value (the form
    the row stores), the write's user, so the peer read stays in that user's scope, and
    what its stage is read from (an undecided row retires nothing): `person_attested`,
    the carried attestation binds the new text. `expires_at`: the stored one, which with
    its `valid_to` says whether it is past its end (such a row retires nothing either). Its
    session and tags give its scope key: a live row retires only behind a new row of its
    own."""
    stored = json.dumps(input.value, default=str) if input.value is not None else ""
    return [
        {
            "memory_id": memory_id,
            "memory_key": input.memory_key,
            "value": stored,
            "user_id": input.user_id,
            "session_id": input.session_id,
            "memory_type": input.memory_type,
            "tags": list(input.tags or ()),
            "pinned": input.pinned,
            "verification": "human" if person_attested else "",
            "expires_at": expires_at,
            "valid_to": input.valid_to,
        }
    ]


async def _set_post_insert(
    w: _SetWrite,
    *,
    ch: Any,
    cfg: Any,
    verdict: str,
    project: bool,
) -> None:
    """What a committed point write does after its row is in.

    Same-key supersession changes which rows a read serves (its record awaited, its
    graph follow left in `follows` for after the write's relations), and the hash-only
    audit row is the write's receipt: both stay awaited, in ONE round trip, not two.
    The entity-graph projection is a fail-open side effect nothing on this path reads: it
    is written beside the response instead of in it, because its canonical read + insert +
    edge inserts would be the serial tail of every set (5–6 s when inserts are slow). A
    revision (`revised`) awaits it with the tail: the close of what it dropped runs next,
    and keeps an edge open only for a value whose edge links are in. `project` False: the
    caller projects it (`_revision_graph_beside`)."""
    from server.observability.otel import traced

    input, memory_id = w.input, w.memory_id
    _note_revised_value(w)
    tail: list[Awaitable[Any]] = [_receipt_for_set(w, ch, verdict)]
    if not w.stored_apart:
        tail.append(supersede_same_key(w, ch, cfg))
    if project and w.projects_graph:
        tail += _entity_projection_tail(
            input,
            memory_id=memory_id,
            content_sha256=w.new_sha,
            revised=w.had_existing_row,
            answered_at_commit=_answers_at_commit(w),
        )
    with traced("memory.set.post_insert", concurrent=len(tail)):
        await finish_followups(after_write.await_followups(tail), name="memory.set.post_insert")


async def supersede_same_key(w: _SetWrite, ch: Any, cfg: Any) -> None:
    """Same-key supersession of the row `w` inserted: rows of the key under the namespace's
    policy that it retires or flags (`w.flagged`), their graph follow left in
    `w.follows`."""
    from server.memory.app.key_supersession import supersede_same_key_rows

    input = w.input
    await supersede_same_key_rows(
        org=input.org,
        namespace=input.namespace,
        new_rows=_same_key_batch(
            input, w.memory_id, person_attested=_attested(w), expires_at=w.expires_at
        ),
        ch=ch,
        follows=w.follows,
        policy=cfg.policy,
        agent=input.agent,
        flagged=w.flagged,
    )


def _note_revised_value(w: _SetWrite) -> None:
    """A write over a row that held another value, or held no edge, retires the walks
    remembered before it."""
    from server.memory.app import graph_write_marks

    if w.had_existing_row:
        graph_write_marks.note_revision(w.existing, w.memory_row, w.new_sha)


def _entity_projection_tail(
    input: MemorySetInput,
    *,
    memory_id: str,
    content_sha256: str,
    revised: bool,
    ents: list[str] | None = None,
    high: bool = False,
    answered_at_commit: bool = False,
) -> list[Awaitable[Any]]:
    """The entity-graph projection of a committed point write, as what its tail awaits.

    Every one is fenced on the value it projects (`content_sha256`): it writes only
    while the row still holds that value, and ends its edges if a revision overtook
    them. A write with fewer than two entities projects no edge: no task, no mark."""
    from server.memory.app import graph_write_marks
    from server.memory.app.set_entities import set_entities_for_projection

    if ents is None:
        ents = set_entities_for_projection(input, input.value)
    if len(ents) < 2:
        return []
    projection = _project_set_entities_fail_open(
        input,
        memory_id=memory_id,
        wait_visible=True,
        ents=ents,
        content_sha256=content_sha256,
        high=high,
        answered_at_commit=answered_at_commit,
    )
    if revised:
        # Its edges flushed before the close runs and before the write answers, or before
        # the task of `_revision_graph_beside` ends, so a walk on any replica reads them and
        # a failed flush is reported, not dropped.
        return [projection]
    # A first write does not wait. Nothing waits on this task but a read of the same
    # namespace (`after_write.settle`), so its edges wait for their flush: once it is
    # done, they are readable and the fence can see them.
    task = after_write.schedule(
        projection, name="loom-set-entities", scope=(input.org, input.namespace)
    )
    # In flight for every process before this write answers: a walk on another
    # process waits for these edges.
    return [graph_write_marks.track(input.org, input.namespace, task)]


def _merged_into_key(existing: Any, input: Any) -> str:
    """The key a `merge` folded this write into, "" if it is
    the caller's own key (or unknown)."""
    key = str(getattr(existing, "memory_key", "") or "")
    return key if key and key != input.memory_key else ""


def _merged_into_user(existing: Any, input: Any) -> str:
    """The user that holds the row a `merge` folded this write into, "" when it is the
    caller's own: a read of the key under the caller's user would miss another's row."""
    user = str(getattr(existing, "user_id", "") or "")
    return user if user and user != input.user_id else ""
