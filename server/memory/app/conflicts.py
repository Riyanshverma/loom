"""Semantic conflict detection on memory.set.

1. Vector-search active peers in the same (org, namespace, memory_type)
   at cosineDistance ≤ (1 - threshold).
2. Canonical-normalize both texts; exact match → no-op restatement,
   return existing memory_id, no insert.
3. Embeddings close, normalized forms differ → real conflict. Caller
   inserts and flags both rows status='conflicted' + conflict_with. A peer
   that reads undecided (`memory_stage`) is in no conflict and owes the
   conflict resolver no judgement; merge, a substitution's refinement and an
   undecided write's duplicate still read it.
4. Pinned short-circuit: a non-pinned write conflicting with a pinned peer is rejected with
   409 PINNED_CONFLICT when it waits for its verdict, and flagged `conflicted` with the
   pinned row when judged after its answer; the pinned row stands either way.

A row past its expiry or its validity, which no search serves, is no peer, pinned or not,
and a write that is past its own is always clear.

A write merges into, or is a duplicate of, only a peer served in every repository the
write would be (`fact_scope.covers_repositories`); a peer that says the same and is not
disputes nothing either, and refuses nothing when it is pinned. A decided write is no
duplicate of an undecided peer, which automatic recall leaves out.

A key-identified row (KEY_IDENTIFIED_TYPES) skips the merge, duplicate and
refines steps and the pinned short-circuit: a row under another key is
another row, so a close peer is only ever a conflict, or nothing when it says the same
in another repository. A row judged alone (JUDGED_ALONE_TYPES: a definition,
requirement, hypothesis or experiment) returns before any of this: it reads no peers and
is always clear. Two of them conflict only through a `memory.link contradicts`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import logging
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import TYPE_CHECKING, Any, NamedTuple

from server.core import label_scope, pg
from server.core.ch import get_client
from server.core.errors import AuthInsufficientError, IdentityIncompleteError
from server.core.hashing import sha256_value_json
from server.core.naming import is_anonymous_user, is_shadow
from server.core.vectors.index import methods
from server.core.vectors.index.classes import Method
from server.identity.app.request_scope import request_narrowed, request_scope
from server.identity.domain.read_scope import (
    WHOLE_NAMESPACE,
    ReadFilters,
    row_in_read_scope,
    scope_and,
)
from server.memory.domain import fact_scope, memory_stage
from server.memory.domain.conflicts import (
    APPEND_ONLY_POLICY,
    ConflictPeer,
    ConflictResult,
    WriteConfig,
    _as_datetime,
    canonical,
    merge_or_run_duplicate,
    pair_exempts,
    query_max_distance,
    same_content_words,
    substitution_result,
    updates_value,
)
from server.memory.domain.memory_types import (
    JUDGED_ALONE_TYPES,
    KEY_IDENTIFIED_TYPES,
    judged_alone,
)
from server.memory.domain.provenance import is_okf_trace
from server.memory.domain.review_policy import holds_fact
from server.memory.domain.temporal_sql import LIVE_STATUSES
from server.memory.domain.vector_index import state_spec
from server.memory.store import conflicts as _conflicts_repo
from server.memory.store import protection_gate, refusals
from server.memory.store import usage as usage_store
from server.memory.store.conflict_candidates import (
    _PEER_ROWS_SQL,
    PEER_LIMIT,
    not_renamed_key,
    peer_candidates,
    pinned_peers_sql,
    written_before,
)
from server.memory.store.rows import build_memory_version_row
from server.settings import settings

if TYPE_CHECKING:
    from server.memory.app.auto_resolution import Follow

log = logging.getLogger(__name__)


DEFAULT_CONFLICT_POLICY = "auto_reinforce"

# The key the running `memory.move` renames, while it writes its destination.
_renamed_key: ContextVar[str] = ContextVar("conflict_renamed_key", default="")


@contextmanager
def renaming(memory_key: str) -> Iterator[None]:
    """A write inside is the destination of a move that renames `memory_key`: it stands
    for the row under that key, so its peers exclude that key as they exclude its own.
    Judged against the row it replaces, a move that keeps the value would merge into
    it, write nothing and leave the caller to retire the source into itself."""
    token = _renamed_key.set(memory_key)
    try:
        yield
    finally:
        _renamed_key.reset(token)


# Where the peer read leaves its nearest candidates, for a caller that lists the notes near a write.
_nearest: ContextVar[list[Any] | None] = ContextVar("conflict_nearest", default=None)


@contextmanager
def nearest_noted(near: list[Any] | None) -> Iterator[None]:
    """A verdict reached inside leaves the identity and similarity of its nearest candidates in
    `near`, nearest first, whatever their distance and type. Each read replaces them: a
    write that starts over reaches its verdict again. None notes nothing."""
    token = _nearest.set(near)
    try:
        yield
    finally:
        _nearest.reset(token)


def _own_keys(memory_key: str) -> dict[str, str]:
    """The key parameters of a write's peer statements: its own key (a re-write is
    last-writer-wins by version, not a conflict) and, inside `renaming`, the key it
    renames. `pg_admission` leaves the same keys out of the rows a commit's gap holds."""
    renamed = _renamed_key.get()
    return {"self_key": memory_key, **({"renamed_key": renamed} if renamed else {})}


async def _threshold_from(
    type_cfg: Any, ns_row: Mapping[str, Any], org: str, namespace: str
) -> float:
    """Conflict threshold precedence: per-type dedup threshold > namespace
    threshold > embedder calibration."""
    threshold = getattr(type_cfg, "dedup_threshold", None)
    if threshold is None:
        threshold = ns_row.get("conflict_threshold")
    if threshold is None:
        from server.memory.app.embedder_calibration import effective_conflict_threshold_for_ns

        return await effective_conflict_threshold_for_ns(
            settings.conflict_threshold, org, namespace
        )
    return float(threshold)


async def duplicate_threshold_from(ns_row: Mapping[str, Any], org: str, namespace: str) -> float:
    """Duplicate-tier threshold precedence: namespace > embedder calibration.
    It sits above the conflict threshold."""
    dup = ns_row.get("duplicate_threshold")
    if dup is None:
        from server.memory.app.embedder_calibration import effective_duplicate_threshold_for_ns

        return await effective_duplicate_threshold_for_ns(
            settings.duplicate_threshold, org, namespace
        )
    return float(dup)


def policy_from(ns_row: Mapping[str, Any]) -> str:
    """The namespace row's conflict policy, or the default when unset."""
    return str(ns_row.get("default_conflict_policy") or DEFAULT_CONFLICT_POLICY)


async def _resolve_threshold(
    org: str,
    namespace: str,
    memory_type: str | None = None,
    *,
    ns_row: Mapping[str, Any] | None = None,
) -> float:
    """The conflict threshold for one type, read on its own (a write that did
    not prefetch its `WriteConfig`). `ns_row`: the namespace row the caller read;
    without it, read here."""
    from server.memory.app.namespace_types import get_type_config

    type_cfg = await get_type_config(org, namespace, memory_type or "")
    if ns_row is None:
        ns_row = await _conflicts_repo.namespace_write_row(org, namespace, ch=get_client())
    return await _threshold_from(type_cfg, ns_row, org, namespace)


async def _resolve_duplicate_threshold(org: str, namespace: str) -> float:
    row = await _conflicts_repo.namespace_write_row(org, namespace, ch=get_client())
    return await duplicate_threshold_from(row, org, namespace)


async def _allowlisted_keys(org: str, namespace: str, my_key: str) -> dict[str, tuple[str, str]]:
    """Keys allow-listed against `my_key`, each with the content hashes its pair holds
    (`my_key`'s first): a pair (a, b) in conflict_allowlist means a write to either
    treats the other as no conflict even though the embeddings are close, for any text
    when the pair holds no hash and else only for the two texts it was allowed for."""
    return await _conflicts_repo.allowlisted_peers(org, namespace, my_key, ch=get_client())


def without_exempt(
    rows: list[dict[str, Any]], allowlisted: Mapping[str, tuple[str, str]], new_value: str
) -> list[dict[str, Any]]:
    """`rows` without the candidates an allowed pair exempts (`pair_exempts`), judged a
    row at a time: another identity's row under an allowed key is exempt only when it
    holds the recorded text. The written value is hashed at most once, and only when a
    candidate's pair holds a hash."""
    judged = []
    written: str | None = None
    for r in rows:
        kept = allowlisted.get(r["memory_key"])
        if kept is None:
            judged.append(r)
            continue
        peer = ""
        if any(kept):
            written = sha256_value_json(new_value) if written is None else written
            peer = sha256_value_json(str(r["value"]))
        if not pair_exempts(kept, written or "", peer):
            judged.append(r)
    return judged


def _peer_query_distance(threshold: float) -> float:
    """The distance the peer statement reaches: the conflict threshold, or with the
    conflict resolver on its lower floor, so a write with a peer in between is
    marked for the resolver (those peers never flag on cosine alone)."""
    if settings.memory_conflict_resolver_enabled:
        threshold = min(threshold, float(settings.memory_conflict_resolver_min_similarity))
    return query_max_distance(threshold)


def resolver_mark(result: Any) -> datetime | None:
    """The `conflict_checked_at` a write's vector row carries: the conflict resolver's
    owed mark when the check asked for a judgement, else NULL."""
    from server.memory.store.conflict_resolver import OWED_MARK

    if settings.memory_conflict_resolver_enabled and bool(getattr(result, "review", False)):
        return OWED_MARK
    return None


async def same_key_mark(
    result: Any, *, org: str, namespace: str, memory_row: dict[str, Any], policy: str | None
) -> datetime | None:
    """`resolver_mark` for a point write, or the owed mark when another session of the
    same subject holds the row's key live: a shared key is not proof of one attribute,
    so the resolver judges the pair (as bulk writes do). Not under `newest_wins`, which
    retires the older row itself, nor `append_only`, nor for the anonymous user
    (`keys_held_elsewhere`), nor for a row judged alone (a definition, requirement,
    hypothesis or experiment), whose key is its identity, nor for a row that disputes nothing
    (`memory_stage.disputes_nothing`). `namespace`: where the row is stored; a row
    in a derived shadow, whose rows the resolver never reads, is owed nothing. One query;
    fail-open."""
    from server.memory.app.key_supersession import keys_held_elsewhere
    from server.memory.store.conflict_resolver import OWED_MARK

    if is_shadow(namespace):
        return None
    mark = resolver_mark(result)
    if mark is not None or not settings.memory_conflict_resolver_enabled:
        return mark
    if judged_alone(memory_row):
        return None  # its key is its identity: nothing to judge
    if memory_stage.disputes_nothing(memory_row):
        return None
    try:
        ch = get_client()
        policy = policy or await namespace_conflict_policy(org, namespace, ch=ch)
        if policy in ("newest_wins", "append_only"):
            return None
        held = await keys_held_elsewhere(
            org=org, namespace=namespace, memory_rows=[memory_row], ch=ch
        )
    except Exception as e:  # noqa: BLE001 — the row lands unmarked; the write stands
        log.warning("same-key mark skipped (non-fatal): %s", e)
        return None
    return OWED_MARK if str(memory_row.get("memory_key") or "") in held else None


async def resolve_conflict_floor(
    org: str, namespace: str, memory_type: str, *, ns_row: Mapping[str, Any] | None = None
) -> tuple[float, float]:
    """(threshold, max_distance) for one namespace and memory_type, as `check_on_commit`
    resolves them: for a caller that reads them once for many checks, or needs them
    without one. `ns_row`: the namespace row the caller read, read here when None."""
    threshold = await _resolve_threshold(org, namespace, memory_type, ns_row=ns_row)
    return threshold, _peer_query_distance(threshold)


async def _policy_before_gate(resolved_policy: str | None, org: str, namespace: str) -> str | None:
    """The namespace policy the gate consults before its peer
    statement. Under `append_only` the namespace's writes are events, not
    claims — a run's report is not a restatement of last run's because it
    shares the template — so every write is its own row: no merge, duplicate
    or conflict verdict against a peer (a same-key rewrite stays
    last-writer-wins by version) and the peer statement is never issued.
    The prefetched policy when the caller had it, else one point read; an
    unreadable policy keeps the cosine path (None)."""
    if resolved_policy is not None:
        return resolved_policy
    try:
        return await namespace_conflict_policy(org, namespace, ch=get_client())
    except Exception as e:  # noqa: BLE001 — unknown policy keeps the gate
        logging.getLogger(__name__).warning(
            "conflict gate: policy read failed (%s); the gate runs", e
        )
        return None


async def _serving_method(org: str, namespace: str) -> Method:
    """The vector method the namespace's own rows are served by, or the class's scan
    when the state cannot be read."""
    state = await methods.method_for(org, namespace, "memory", "private", spec=state_spec("memory"))
    return state.serving


async def nearest_peer_rows(
    ch: Any,
    params: dict[str, Any],
    scope: ReadFilters = WHOLE_NAMESPACE,
    *,
    write_scope: tuple[str, ...],
    limit: int = PEER_LIMIT,
    from_heads: bool = False,
    pinned: bool = False,
    label_set_id: int = 0,
) -> list[dict[str, Any]]:
    """A fact's nearest live peers of its type and of the write's scope key
    (`fact_scope.scope_key`), excluding its own key (a re-write is LWW by version, not a
    conflict), at most `limit` (default `PEER_LIMIT`), nearest first: the conflict gate's
    peers and the value-update links'. `from_heads`: stage B reads the Postgres heads
    (`_peer_heads`) instead of `loom.memory`. `pinned`: the conflict gate's read, which
    also weighs the scope's pinned rows past the candidates (`_pinned_past`).

    Two statements, each read once. Stage A takes at most
    `memory_conflict_candidates_max` of the namespace's nearest vectors from the scope's
    serving method (`peer_candidates`), in the shape the `Quantized` codec answers
    codes-first (a bare distance ORDER BY + LIMIT and `vector_search_settings()`),
    guarded on `embedding.size0` — `length(embedding)` decodes the full-precision
    column and turns codes-first off. Stage B reads the candidates inside `max_dist` by
    sort key under `FINAL` and applies the row-side filters (type, status, tombstone, end),
    which is where the two tables can disagree (vectors of non-live rows, live rows
    whose vector says otherwise). When every candidate is dead, of another type or of
    another scope key, the write weighs fewer peers than `limit`: the read never widens
    past its candidates and never scans the scope. Only a pinned row past them is still
    read, when every candidate was inside `max_dist` and `pinned` asks for it. Codes
    first, stage A ranks by the quantized codes, so where two candidates' distances tie
    within the codes' error the last peer can differ from an exact read's. Ties sort by
    memory_key.
    Both stages stay inside `scope` and the label scope of the rows the write is judged
    beside (`_peer_label`, of its label set `label_set_id`), so other users' rows, rows the
    request may not read and rows whose readers differ from the write's never take the
    places, and stage B keeps the write's scope key before it counts them."""
    params = {**params, **fact_scope.peer_params(write_scope)}
    in_scope = scope_and(scope, params) + not_renamed_key(params)
    method = await _serving_method(params["org"], params["ns"])
    label = await _peer_label(params, label_set_id)
    k = settings.memory_conflict_candidates_max
    cand = await peer_candidates(ch, params, in_scope, k, label=label, method=method)
    if (near := _nearest.get()) is not None:
        near[:] = [(_ident(c), 1.0 - float(c["dist"])) for c in cand]
    inside = [c for c in cand if float(c["dist"]) <= float(params["max_dist"])]
    rows: list[dict[str, Any]] = []
    if inside and from_heads:
        rows = await _peer_heads(params, inside, label)
    elif inside:
        sql = label_scope.fill(_PEER_ROWS_SQL + written_before(params), label, params)
        rows = await ch.query_all(sql, params={**params, "ids": [_ident(c) for c in inside]})
    live = {_ident(r): r for r in rows}
    out = [{**live[_ident(c)], "dist": float(c["dist"])} for c in inside if _ident(c) in live]
    out = fact_scope.peers_for(out, write_scope)
    if pinned and len(out) < limit and len(inside) == k:
        out += await _pinned_past(ch, params, scope, {_ident(c) for c in inside}, label)
    out.sort(key=lambda r: (r["dist"], str(r.get("memory_key") or "")))
    return out[:limit]


# A peer row's identity, its namespace first: the label condition can admit a readable
# shadow beside the target, which holds the same agent, user, session and key.
_Ident = tuple[str, str, str, str, str]


async def _pinned_past(
    ch: Any,
    params: dict[str, Any],
    scope: ReadFilters,
    seen: set[_Ident],
    label: label_scope.LabelScope,
) -> list[dict[str, Any]]:
    """The scope's pinned peers inside `max_dist` past the candidates (`seen`), for a read
    whose candidates were all inside `max_dist` and left places empty: a live peer may sit
    past them, and a pinned one must still refuse or flag the write. `pinned_peers_sql`
    bounded to the scope, so its rows are disjoint from the foreign pinned arm's
    (`_foreign_pinned_rows`), and under `label`, the label scope the candidates were read
    under."""
    bound = scope_and(scope, params, "m") + not_renamed_key(params, "m")
    rows = await ch.query_all(
        label_scope.fill(pinned_peers_sql(bound), label, params), params=params
    )
    return [dict(r) for r in rows if _ident(r) not in seen]


async def _peer_label(params: Mapping[str, Any], label_set_id: int) -> label_scope.LabelScope:
    """The label scope a write's peers are read under: the request's over the write's
    namespace, narrowed to the rows a write of `label_set_id` is judged beside
    (`label_scope.beside_write`)."""
    scope = await label_scope.scope(params["org"], [params["ns"]])
    return label_scope.beside_write(scope, label_set_id)


def _ident(r: Mapping[str, Any]) -> _Ident:
    return (
        str(r.get("namespace") or ""),
        str(r.get("agent") or ""),
        str(r.get("user_id") or ""),
        str(r.get("session_id") or ""),
        str(r.get("memory_key") or ""),
    )


async def _peer_heads(
    params: Mapping[str, Any], candidates: list[dict[str, Any]], label: label_scope.LabelScope
) -> list[dict[str, Any]]:
    """Stage B from the Postgres heads: each candidate's head of the write's type that is
    live as a peer (`_live_peer`: what `_PEER_ROWS_SQL` keeps, with a search document) and
    that `label` admits, as `peer_row` shapes it."""
    from server.memory.store import pg_memory

    heads = await pg_memory.heads_by_keys([(params["org"], *_ident(c)) for c in candidates])
    return [
        peer_row(h)
        for h in heads.values()
        if h.get("memory_type") == params["mt"] and _live_peer(h) and label_scope.admits(h, label)
    ]


def peer_row(r: Mapping[str, Any]) -> dict[str, Any]:
    """A head or a committed row in the shape `_PEER_ROWS_SQL` reads a peer in, its stage
    and scope tags read from the row as the statement computes them; no `scope_tags`
    when its tags were not read (`fact_scope.peers_for` then keeps it out)."""
    tags = r.get("tags")
    return {
        "memory_id": str(r["memory_id"]),
        "memory_key": r["memory_key"],
        "value": r["value"],
        "pinned": int(bool(r.get("pinned"))),
        "namespace": r["namespace"],
        "agent": r["agent"],
        "user_id": r["user_id"],
        "session_id": r["session_id"],
        "run_id": r.get("run_id") or "-",
        "valid_at": r.get("valid_at"),
        "source_class": str(r.get("source_class") or ""),
        "undecided": memory_stage.row_stage(r) == "undecided",
        **({} if tags is None else {"scope_tags": fact_scope.scope_tag_subset(tags)}),
    }


def _writer_scope(user_id: str) -> ReadFilters | None:
    """The rows a write is judged against: the request's read scope, narrowed to the
    write's user when the write names one and the token reads the whole namespace (a
    service writes for many users through one token, and folding a user's fact into
    another user's row hides it from the writer's `user_id`-scoped reads). None when
    the scope does not resolve (no peer is inside)."""
    try:
        scope = request_scope()
    except (AuthInsufficientError, IdentityIncompleteError):
        return None
    if scope.narrowed or is_anonymous_user(user_id):
        return scope
    return ReadFilters(scope="own_user", user_id=user_id, session_id=None)


def _foreign_pinned(r: Mapping[str, Any], scope: ReadFilters | None) -> bool:
    """A pinned row outside `scope` (every row is outside a scope that did not resolve).
    The writer's own rows come from its scoped read, with the gate's 10 places."""
    if not r.get("pinned"):
        return False
    return scope is None or not row_in_read_scope(scope, r.get("user_id"), r.get("session_id"))


async def _foreign_pinned_rows(
    ch: Any,
    params: dict[str, Any],
    scope: ReadFilters | None,
    *,
    write_scope: tuple[str, ...],
    label_set_id: int = 0,
) -> list[dict[str, Any]]:
    """The pinned peers the scoped peer query cannot see, for a write whose scope is
    below the namespace: a pinned row outside it (another user's or a shared one)
    still refuses or flags the write. Its own statement (`pinned_peers_sql`), so the writer's
    closer rows never hide a pinned one, and the pinned memory rows decide type, not
    their vectors' metadata. Disjoint from the scoped read (`scope_where` and
    `row_in_read_scope` test the same user and session), so no row appears in both."""
    if scope is not None and not scope.narrowed:
        return []
    params = {**params, **fact_scope.peer_params(write_scope)}
    label = await _peer_label(params, label_set_id)
    sql = label_scope.fill(pinned_peers_sql(not_renamed_key(params, "m")), label, params)
    pinned = await ch.query_all(sql, params=params)
    return [dict(r) for r in pinned if _foreign_pinned(r, scope)]


async def _scoped_and_pinned_peers(
    ch: Any,
    params: dict[str, Any],
    scope: ReadFilters | None,
    *,
    write_scope: tuple[str, ...],
    from_heads: bool = False,
    pinned: bool,
    label_set_id: int = 0,
) -> list[dict[str, Any]]:
    """The writer's nearest peers in `scope`, its pinned rows past the candidates
    included when `pinned` asks for them, and the pinned ones outside it, the two reads
    run together, both of the write's scope key: a write that names its user under a
    namespace-wide token, the common adapter write, needs both. `from_heads` and `pinned`:
    as `nearest_peer_rows` takes them, and so is `label_set_id`; the pinned statements join
    the rows to their vectors, so they read ClickHouse either way."""
    if scope is None:
        return await _foreign_pinned_rows(
            ch, params, scope, write_scope=write_scope, label_set_id=label_set_id
        )
    rows, foreign = await asyncio.gather(
        nearest_peer_rows(
            ch,
            params,
            scope,
            write_scope=write_scope,
            from_heads=from_heads,
            pinned=pinned,
            label_set_id=label_set_id,
        ),
        _foreign_pinned_rows(ch, params, scope, write_scope=write_scope, label_set_id=label_set_id),
    )
    return rows + foreign


def _split_by_writer_scope(
    peers: list[ConflictPeer], scope: ReadFilters | None
) -> tuple[list[ConflictPeer], list[ConflictPeer]]:
    """(inside, outside) the writer's scope (`_writer_scope`). A writer
    bounded to one user, or a write that names its user, never merges into,
    reinforces, supersedes or marks another user's row; only a pinned one still
    blocks it. A scope the request cannot resolve keeps no peer inside."""
    if scope is None:
        return [], peers
    inside: list[ConflictPeer] = []
    outside: list[ConflictPeer] = []
    for p in peers:
        (inside if row_in_read_scope(scope, p.user_id, p.session_id) else outside).append(p)
    return inside, outside


def _peer_of(r: dict[str, Any]) -> ConflictPeer:
    """A candidate row as a ConflictPeer (similarity from its cosine distance)."""
    return ConflictPeer(
        memory_id=str(r["memory_id"]),
        memory_key=r["memory_key"],
        similarity=1.0 - float(r["dist"]),
        pinned=bool(r["pinned"]),
        canonical=canonical(r["value"]),
        agent=str(r.get("agent") or ""),
        user_id=str(r.get("user_id") or ""),
        session_id=str(r.get("session_id") or ""),
        value=str(r.get("value") or ""),
        run_id=str(r.get("run_id") or "-"),
        valid_at=_as_datetime(r.get("valid_at")),
        source_class=str(r.get("source_class") or ""),
        undecided=bool(r.get("undecided")),
        scope_tags=tuple(r.get("scope_tags") or ()),
        namespace=str(r.get("namespace") or ""),
    )


async def _substitution_verdict(
    peers: list[ConflictPeer],
    *,
    near: list[ConflictPeer],
    new_value: str,
    new_key: str,
    new_valid_at: datetime | None,
    resolved_policy: str | None,
    org: str,
    namespace: str,
) -> ConflictResult | None:
    """The verdict for peers whose value the new one updates (`updates_value`)
    under `newest_wins`, or None when there are none or the policy is another. `near`: the
    peers the write would be a `conflict` with. A `conflict` names them all; beside a
    `refines`, one it does not replace stays live, unflagged. Either way the conflict
    resolver is owed the pair of one whose value the write does not update."""
    subst = [
        p for p in peers if updates_value(p.value, new_value, old_key=p.memory_key, new_key=new_key)
    ]
    if not subst:
        return None
    try:
        policy = (
            resolved_policy
            if resolved_policy is not None
            else await namespace_conflict_policy(org, namespace, ch=get_client())
        )
    except Exception:  # noqa: BLE001 — unknown policy keeps the cosine path
        policy = ""
    if policy != "newest_wins":
        return None
    result = substitution_result(subst, peers, new_valid_at=new_valid_at)
    disputed = [p for p in near if p not in subst]
    result = dataclasses.replace(result, disputed=disputed, review=bool(disputed))
    if result.verdict != "conflict":
        return result
    # `near` holds no undecided peer; with no updated one in it, steps 3a and 3b decide.
    if not any(p in subst for p in near):
        return None
    return dataclasses.replace(result, peers=near)


async def _read_peers(
    org: str,
    namespace: str,
    *,
    memory_type: str,
    memory_key: str,
    embedding: list[float],
    threshold: float,
    scope: ReadFilters | None,
    write_scope: tuple[str, ...],
    label_set_id: int = 0,
    inserted: tuple[int, int] | None = None,
) -> list[dict[str, Any]]:
    """The peers `check_on_commit` reads for a write when its caller passed none: its
    nearest rows inside the writer's `scope`, and for a type not identified by its key
    the pinned rows outside it too, beside the write's label set `label_set_id`. Under the
    Postgres authority the scoped rows are their heads, as `peer_rows` reads them for
    memory.set: ClickHouse's copy of a key revised since can still hold the bytes the key
    no longer does. `inserted`: as `check_on_commit` takes it."""
    from server.core import pg

    # Excludes our own memory_key (`_own_keys`) and filters peers by embedding_dim so
    # cosineDistance gets equal-length arrays — mixed-embedder rows in a namespace else
    # raise SIZES_OF_ARRAYS.
    ch = get_client()
    from_heads = pg.enabled()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "mt": memory_type,
        **_own_keys(memory_key),
        "emb": embedding,
        "max_dist": _peer_query_distance(threshold),
        "dim": len(embedding),
    }
    if inserted is not None:
        params["before_s"], params["before_version"] = inserted
    if memory_type not in KEY_IDENTIFIED_TYPES:
        return await _scoped_and_pinned_peers(
            ch,
            params,
            scope,
            write_scope=write_scope,
            from_heads=from_heads,
            pinned=True,
            label_set_id=label_set_id,
        )
    if scope is None:
        return []
    return await nearest_peer_rows(
        ch,
        params,
        scope,
        write_scope=write_scope,
        from_heads=from_heads,
        label_set_id=label_set_id,
    )


async def check_on_commit(
    *,
    org: str,
    namespace: str,
    agent: str,
    memory_type: str,
    memory_key: str,
    new_value: str,
    new_embedding: list[float],
    new_user_id: str,
    new_run_id: str = "-",
    new_valid_at: datetime | None = None,
    candidate_rows: list[dict[str, Any]] | None = None,
    resolved_threshold: float | None = None,
    resolved_duplicate_threshold: float | None = None,
    resolved_policy: str | None = None,
    allowlisted_keys: dict[str, tuple[str, str]] | None = None,
    write_scope: tuple[str, ...],
    write_tags: Sequence[str] = (),
    undecided: bool = False,
    ended: bool = False,
    label_set_id: int = 0,
    inserted: tuple[int, int] | None = None,
) -> ConflictResult:
    """Run the 4-step algorithm. A caller that waits raises 409 on verdict=='rejected' and
    applies merge/conflict flags on insert; one judging after its answer flags the row
    `conflicted` with the pinned peer instead.

    `write_scope`: the new row's `fact_scope.scope_key`. Only rows of that key are peers:
    an everywhere fact is never absorbed by a session row, and a one-time override never
    disputes, replaces or is refused by the standing rule (a close pinned everywhere row
    does not refuse a scoped write, which cannot change it).

    `write_tags`, `undecided`: the new row's tags and whether it reads undecided
    (`memory_stage`): which peers may stand for it.
    `ended`: the new row is past its end as it is written (`memory_stage.row_ended`: a fact
    stored as over, or a save that only ends one). No search serves it, so it is clear and
    reads no peer.
    `label_set_id`: the label set the new row is stored with (0: unlabelled). Only rows
    whose readers are the write's are peers: the namespace's own rows, and for a labelled
    write the shadow rows of its own set (`label_scope.beside_write`).

    `resolved_duplicate_threshold` / `resolved_policy` / `allowlisted_keys`: the
    namespace reads a caller already made (a point write's `prefetch_write_config`, a
    bulk call's one policy read); None reads them here.

    `new_run_id`: a write made under a run keeps its own row.
    A canonical-form match with a peer from another run, or from no run,
    is returned as `duplicate` (insert, status='duplicate', `duplicate_of`
    the peer) rather than `merge` (no insert), so the run's `run_id`-scoped
    reads find what the run wrote. Same-run restatements still merge.

    `new_user_id`: a write that names its user is judged against that user's
    rows only, so a restatement never folds into a row the writer's
    `user_id`-scoped reads cannot see. Another user's close pinned row still
    blocks it, and so does a shared one (`user_id` '-'), unless, under a namespace-wide
    token, the write restates its value or says the same fact as one in another repository.

    `new_valid_at`: the new row's date (`conflict_date`: its `valid_at`, else a second
    before the `valid_to` of a fact with a `valid_to` and no start); it decides which
    side of a templated substitution `newest_wins` retires.

    `candidate_rows`: the peers a caller already read (`peer_rows` under the Postgres
    authority), pinned arm included; the peer and pinned statements are skipped.
    `resolved_threshold`: the type's conflict threshold, when the caller read it; the
    lookups are skipped.

    `inserted`: the write's own row and search document are in already, under ClickHouse
    alone: the `created_at` second and `version` it was stored at. Only rows written before
    it are scoped peers (`written_before`), so of two close writes that both answer before
    their verdict, the later judges the earlier and not the reverse. A write that waits
    checks before its own insert and reads every stored row. A pinned row is weighed
    whenever it was written.

    The result's `read_ids` hold the memory id of every row of the write's scope the
    verdict was reached on."""
    # Non-searchable types (episodic) carry no embedding → skip cleanly.
    if not new_embedding:
        return ConflictResult(verdict="clear", peers=[])

    if ended or memory_type in JUDGED_ALONE_TYPES:  # judged against no row under another key
        return ConflictResult(verdict="clear", peers=[])
    resolved_policy = await _policy_before_gate(resolved_policy, org, namespace)
    if resolved_policy == APPEND_ONLY_POLICY:  # no verdict against a peer
        return ConflictResult(verdict="clear", peers=[])

    threshold = (
        float(resolved_threshold)
        if resolved_threshold is not None
        else await _resolve_threshold(org, namespace, memory_type=memory_type)
    )
    scope = _writer_scope(new_user_id)
    # Rows passed in (`peer_rows`) carry their pinned arm already; a decision needs none.
    if candidate_rows is not None:
        rows = [dict(r) for r in candidate_rows]
    else:
        rows = await _read_peers(
            org,
            namespace,
            memory_type=memory_type,
            memory_key=memory_key,
            embedding=new_embedding,
            threshold=threshold,
            scope=scope,
            write_scope=write_scope,
            label_set_id=label_set_id,
            inserted=inserted,
        )
    rows = await without_erased(org, namespace, rows)
    rows = fact_scope.peers_for(rows, write_scope)
    result = await _verdict_on(
        rows,
        org=org,
        namespace=namespace,
        memory_type=memory_type,
        memory_key=memory_key,
        new_value=new_value,
        new_run_id=new_run_id,
        new_valid_at=new_valid_at,
        threshold=threshold,
        scope=scope,
        resolved_policy=resolved_policy,
        resolved_duplicate_threshold=resolved_duplicate_threshold,
        allowlisted_keys=allowlisted_keys,
        write_tags=write_tags,
        undecided=undecided,
    )
    return dataclasses.replace(result, read_ids=frozenset(str(r["memory_id"]) for r in rows))


async def _verdict_on(
    rows: list[dict[str, Any]],
    *,
    org: str,
    namespace: str,
    memory_type: str,
    memory_key: str,
    new_value: str,
    new_run_id: str,
    new_valid_at: datetime | None,
    threshold: float,
    scope: ReadFilters | None,
    resolved_policy: str | None,
    resolved_duplicate_threshold: float | None,
    allowlisted_keys: dict[str, tuple[str, str]] | None,
    write_tags: Sequence[str],
    undecided: bool,
) -> ConflictResult:
    """`check_on_commit`'s verdict on the peers it read (`rows`, of the write's scope)."""
    if not rows:
        return ConflictResult(verdict="clear", peers=[])

    # Allowlisted pairs (decision='allow') coexist by operator decision: drop them
    # before the canonical and pinned checks, each while it holds the text it was
    # allowed for, so an allowed text is never re-flagged and an edit is judged again.
    allowlisted = (
        allowlisted_keys
        if allowlisted_keys is not None
        else await _allowlisted_keys(org, namespace, memory_key)
    )
    rows = without_exempt(rows, allowlisted, new_value)
    if not rows:
        return ConflictResult(verdict="clear", peers=[])

    all_peers, foreign = _split_by_writer_scope([_peer_of(r) for r in rows], scope)
    peers = [p for p in all_peers if p.similarity >= threshold]
    new_canonical = canonical(new_value)

    def covers(p: ConflictPeer) -> bool:
        return fact_scope.covers_repositories(p.scope_tags, write_tags)

    # Merge, the pinned fence, substitution and duplicate read `peers`; a conflict and the
    # resolver's mark read only the peers a write can dispute: no idea, nor the same words
    # in another repository.
    disputed = [
        p for p in all_peers if not p.undecided and (p.canonical != new_canonical or covers(p))
    ]
    foreign_pins = [p for p in foreign if p.pinned and p.similarity >= threshold]
    if not peers and not foreign_pins:
        # Peers below the threshold only ask the conflict resolver to look.
        return ConflictResult(verdict="clear", peers=[], review=bool(disputed))

    # Step 2 — canonical-form match → merge (return existing id, skip insert), unless
    # the write is run-scoped and the peer is not this run's: then the row is inserted
    # as the run's duplicate of the peer. A write folded into a peer its own repository is
    # not served would be served in no session there.
    key_identified = memory_type in KEY_IDENTIFIED_TYPES
    for p in peers:
        if not key_identified and p.canonical == new_canonical and covers(p):
            return merge_or_run_duplicate(p, peers, new_run_id=new_run_id)

    # "Same fact" has to mean the same content words: "works in the field of
    # politician" and "works in the field of soldier" sit above the duplicate
    # gate (one token apart in a templated sentence); filing the second as a
    # duplicate of the first would lose the update. A pair whose content words differ
    # falls through to the conflict flag.
    dup_threshold = (
        float(resolved_duplicate_threshold)
        if resolved_duplicate_threshold is not None
        else await _resolve_duplicate_threshold(org, namespace)
    )

    def same_fact(p: ConflictPeer) -> bool:
        return p.similarity >= dup_threshold and same_content_words(new_value, p.value)

    def said_elsewhere(p: ConflictPeer) -> bool:
        """The same fact in another repository, which the write does not contradict."""
        return not covers(p) and (p.canonical == new_canonical or same_fact(p))

    disputed = [p for p in disputed if not said_elsewhere(p)]
    if key_identified:
        return _disputed_verdict(disputed, threshold)

    # Step 4 (checked before 3 — pinned short-circuit takes priority). A pinned row outside
    # the writer's scope blocks it too. A restatement of that one contradicts nothing and is
    # written, except under a token bounded to one user, whose answer must not tell which
    # value another user pinned.
    restates_ok = not request_narrowed()
    pinned_blocker = next((p for p in peers if p.pinned and not said_elsewhere(p)), None) or next(
        (
            p
            for p in foreign_pins
            if not (restates_ok and (p.canonical == new_canonical or said_elsewhere(p)))
        ),
        None,
    )
    if pinned_blocker is not None:
        return ConflictResult(
            verdict="rejected",
            peers=peers,
            pinned_blocker_id=pinned_blocker.memory_id,
        )

    # Step 3 (before 3a) — a templated substitution under `newest_wins`: the
    # same statement shape with a different fill is an update to a
    # single-valued attribute, and the policy says the newer statement wins.
    # Deterministic.
    substituted = await _substitution_verdict(
        peers,
        near=[p for p in disputed if p.similarity >= threshold and not same_fact(p)],
        new_value=new_value,
        new_key=memory_key,
        new_valid_at=new_valid_at,
        resolved_policy=resolved_policy,
        org=org,
        namespace=namespace,
    )
    if substituted is not None:
        return substituted

    # Step 3a — similarity ≥ duplicate_threshold, canonical differs: same
    # fact, different words. No contradiction, so 'duplicate' not 'conflict'.
    dup_peer = next(
        (p for p in peers if covers(p) and (undecided or not p.undecided) and same_fact(p)), None
    )
    if dup_peer is not None:
        return ConflictResult(
            verdict="duplicate",
            peers=peers,
            duplicate_of_id=dup_peer.memory_id,
        )

    # Step 3b — close-but-different (below duplicate_threshold but
    # above conflict threshold) → conflict, for the conflict resolver to judge.
    return _disputed_verdict(disputed, threshold)


def _disputed_verdict(disputed: list[ConflictPeer], threshold: float) -> ConflictResult:
    """`conflict` with the disputed peers at or above the threshold, else `clear`. Any
    disputed peer in reach owes the conflict resolver a judgement. An undecided peer is
    never disputed: an idea nobody decided is no rule to contradict, whoever wrote it."""
    near = [p for p in disputed if p.similarity >= threshold]
    return ConflictResult(
        verdict="conflict" if near else "clear", peers=near, review=bool(disputed)
    )


async def namespace_conflict_policy(org: str, namespace: str, *, ch: Any) -> str:
    """The namespace's `default_conflict_policy`, or the default when unset."""
    return policy_from(await _conflicts_repo.namespace_write_row(org, namespace, ch=ch))


async def _prefetched_type(org: str, namespace: str, memory_type: str) -> Any:
    """The type row for the prefetch. Under Postgres a failed read is None, unread, not
    the empty row: the expiry path then reads it again strictly (`type_config_for`)."""
    from server.memory.app.namespace_types import get_type_config

    if not pg.enabled():
        return await get_type_config(org, namespace, memory_type)
    try:
        return await get_type_config(org, namespace, memory_type, strict=True)
    except Exception as e:  # noqa: BLE001 — the thresholds take the namespace's defaults
        log.warning("namespace_types prefetch failed (read again for the expiry): %s", e)
        return None


async def prefetch_write_config(
    org: str, namespace: str, memory_type: str, memory_key: str
) -> WriteConfig:
    """The type row, the namespace row and the allowlist for this key in one
    concurrent round trip, resolved by the same `_threshold_from` /
    `duplicate_threshold_from` / `policy_from` the per-read helpers use. Never
    raises: a failed prefetch returns an empty `WriteConfig` and the write
    reads each value it needs on its own."""
    import asyncio

    try:
        type_cfg, ns_row, allow = await asyncio.gather(
            _prefetched_type(org, namespace, memory_type),
            _conflicts_repo.namespace_write_row(org, namespace, ch=get_client()),
            _allowlisted_keys(org, namespace, memory_key),
        )
        threshold = await _threshold_from(type_cfg, ns_row, org, namespace)
        dup = await duplicate_threshold_from(ns_row, org, namespace)
    except Exception as e:  # noqa: BLE001 — the write reads per statement instead
        log.warning("write config prefetch failed (per-read fallback): %s", e)
        return WriteConfig()
    return WriteConfig(threshold, dup, policy_from(ns_row), dict(allow), type_cfg, memory_type)


def start_write_config(org: str, namespace: str, memory_type: str, memory_key: str) -> Any:
    """Schedule `prefetch_write_config` so it overlaps the write's other
    reads; the caller awaits the task where it needs the values."""
    import asyncio

    return asyncio.ensure_future(prefetch_write_config(org, namespace, memory_type, memory_key))


async def type_config_for(cfg_task: Any, ident: Any, memory_type: str) -> Any:
    """The type row the prefetch already read when it is this type's; else
    one read (the retention lookup may use the pre-retype type). Under Postgres that read
    is strict: its retention_days sets the new row's expiry, so a failure refuses the write
    (503 for a busy or unreachable Postgres) rather than commit a row that outlives the
    type's retention."""
    cfg = await cfg_task
    if cfg.type_config is not None and cfg.memory_type == memory_type:
        return cfg.type_config
    from server.memory.app.namespace_types import get_type_config

    return await get_type_config(ident.org, ident.namespace, memory_type, strict=pg.enabled())


async def auto_reinforce_peer(ident: Any, peer_id: str, *, ch: Any, cfg: Any = None) -> None:
    """The `merge` verdict's evidence bump on the restated row: under the
    type's conflict policy, else the namespace's (`auto_reinforce` default),
    one `evidence` usage event on the peer. An OKF import's write (`is_okf_trace`)
    records it only while its agent has none on the peer: the import sends a merged
    concept again on every run. Fail-open; never raises. `ident` carries org /
    namespace / memory_type / agent / source_trace; `cfg` a `WriteConfig` whose type
    row and policy are reused when present."""
    try:
        import server.memory.store as memory_repo

        type_cfg = getattr(cfg, "type_config", None)
        if type_cfg is None or getattr(cfg, "memory_type", "") != ident.memory_type:
            from server.memory.app.namespace_types import get_type_config

            type_cfg = await get_type_config(ident.org, ident.namespace, ident.memory_type)
        policy = type_cfg.conflict_policy or getattr(cfg, "policy", None)
        if not policy:
            policy = await namespace_conflict_policy(ident.org, ident.namespace, ch=ch)
        if policy != DEFAULT_CONFLICT_POLICY or not peer_id:
            return
        if is_okf_trace(ident.source_trace) and await usage_store.evidence_recorded_by(
            ident.org, ident.namespace, [peer_id], ident.agent, ch=ch
        ):
            return
        await memory_repo.record_usage_event(
            memory_id=peer_id,
            org=ident.org,
            namespace=ident.namespace,
            event_type="evidence",
            event_count=1,
            agent=ident.agent,
        )
    except Exception as e:  # noqa: BLE001 — the evidence bump is best effort; the write stands
        # An import whose earlier event could not be read records none: recording it
        # unread would add one on every run.
        logging.getLogger(__name__).warning("auto_reinforce bump failed (non-fatal): %s", e)


async def apply_refines(
    *,
    org: str,
    namespace: str,
    new_memory_id: str,
    new_memory_key: str,
    refined_peers: list[ConflictPeer],
    ch: Any = None,
    record_into: dict[str, list[dict[str, Any]]] | None = None,
    expected_sha256: str = "",
    skip_peer: Callable[[Any], bool] | None = None,
    reason: str = "",
    follows: list[Follow] | None = None,
    refused: list[str] | None = None,
    replaced: list[ConflictPeer] | None = None,
    flagged: set[str] | None = None,
    decided: Collection[str] = (),
) -> int:
    """The `refines` verdict, after the new row is in: every non-pinned peer
    the new row replaces is superseded (status, superseded_by = the new row,
    invalid_at now — never deleted; recall drops it, the audit trail and `as_of`
    keep it). Best effort; returns the number of peers superseded. The new row, read
    sequentially, decides: a proposal retires nothing, nor with `expected_sha256` (a verdict
    reached after the write) a row that no longer holds the content judged or was redacted
    (`takes_verdict`), and no row retires the peer that retired it since its check.
    `skip_peer` leaves a peer whose head row it answers True for (the resolver's: revised
    since it was judged).

    The peers that did retire are recorded as `memory.auto_supersede`
    (`auto_resolution`): into `record_into` (reason -> entries) when the caller
    writes one record for many verdicts (a bulk write), else beside the response,
    under `reason` (default `newest_wins_contradiction`), the retired pairs added to
    `follows` for the caller to follow once its relations are in. Those peers are added to
    `replaced`: a locked one, or one only a person may retire, stays live and is in no list.

    A peer whose standing is above the new row's (`server.memory.domain.standing`) is
    not retired: the pair is flagged for review, unless stored in a derived shadow, and
    recorded (`auto_resolution.refuse_outranked`), its id is added to `refused`, and the
    new row's id to `flagged` when the flag landed on it. The standing of a peer
    `decided` names (a writer's keep in review of the rows it was shown it replaces) is
    not read: no row outranks a writer's decision. A pin, a lock or a row judged alone (a
    definition, requirement, hypothesis or experiment) still refuses."""
    from server.core.ch import sequential_reads
    from server.memory.store import get_by_id, supersede_duplicates

    # A proposal (a fact on trial) retires nothing, whichever path reached this verdict.
    # Sequential: the row was just written, and a replica behind it would answer an earlier
    # version of its key.
    try:
        with sequential_reads():
            new_row = await get_by_id(
                new_memory_id, org=org, namespace=namespace, ch=ch, scope=WHOLE_NAMESPACE
            )
    except Exception:  # unreadable: an inline verdict applies, a late one fails its step
        if expected_sha256:
            raise
        new_row = None
    if new_row is not None and str(getattr(new_row, "status", "") or "") == "proposed":
        return 0
    # The verdict takes effect at this read: a revision committed after it is the serial
    # order "A refined its peers, then B replaced A", which leaves the same rows. Fencing B
    # itself would put a lock on every memory.set. One difference: B's own inline check saw
    # a peer active that this then retires, so B's conflict_with can name a superseded row
    # (review queue only).
    if expected_sha256 and (new_row is None or not takes_verdict(new_row, expected_sha256)):
        return 0
    # A peer that retired this row since its check stays: two close writes that each refine
    # the other would otherwise leave neither served.
    retired_by = str(getattr(new_row, "superseded_by", "") or "")
    victims = [
        {
            "memory_id": p.memory_id,
            "namespace": namespace,
            "agent": p.agent,
            "user_id": p.user_id,
            "session_id": p.session_id,
            "memory_key": p.memory_key,
            "superseded_by": new_memory_id,
        }
        for p in refined_peers
        if not p.pinned and p.memory_id and p.memory_id not in (new_memory_id, retired_by)
    ]
    n = 0
    if victims:
        from server.memory.app.auto_resolution import (
            NEWEST_WINS_CONTRADICTION,
            RetirementTracker,
            kept_entries,
            owe_retirements,
            refuse_outranked,
            settle_retirements,
        )
        from server.memory.domain.lock import refuses_cross_key_retirement

        # A peer whose standing is above the new row's is left live and sent to review,
        # unless its writer decided the retirement itself.
        behind = await _victims_behind(org, namespace, victims, decided, new_row, ch)
        tracker = RetirementTracker(
            lambda row: (
                refuses_cross_key_retirement(row) or (skip_peer is not None and skip_peer(row))
            ),
            behind=behind,
        )
        reason = reason or NEWEST_WINS_CONTRADICTION
        agent = str(getattr(new_row, "agent", "") or "")
        intent = ""
        if record_into is None:  # a caller recording into its own list owes its own intent
            planned = [{**v, "superseded_by_key": new_memory_key} for v in victims]
            intent = await owe_retirements(
                org=org, namespace=namespace, victims=planned, reason=reason, agent=agent
            )
        try:
            # A later verdict lands at the read + 1, below a write that started meanwhile.
            supersede = functools.partial(
                supersede_duplicates, org, victims, judged=bool(expected_sha256)
            )
            n = await tracker.retire(supersede, org=org, namespace=namespace, ch=ch or get_client())
        except Exception as e:  # noqa: BLE001 — the row is in; retirement is best effort
            logging.getLogger(__name__).warning("refines: supersede failed (non-fatal): %s", e)
        # What reached loom.memory, even when the embeddings mirror then failed.
        retired = [{**v, "superseded_by_key": new_memory_key} for v in tracker.retired(victims)]
        kept = kept_entries(
            tracker.outranked, [{**v, "superseded_by_key": new_memory_key} for v in victims]
        )
        landed = await refuse_outranked(org=org, namespace=namespace, kept=kept, path=reason)
        if flagged is not None:
            flagged |= landed
        if refused is not None:
            refused.extend(str(r.memory_id) for r in tracker.outranked)
        if replaced is not None:
            gone = {v["memory_id"] for v in retired}
            replaced.extend(p for p in refined_peers if p.memory_id in gone)
        if record_into is not None:
            record_into.setdefault(reason, []).extend(retired)
        else:
            await settle_retirements(
                org=org,
                namespace=namespace,
                retired=retired,
                reason=reason,
                follows=[] if follows is None else follows,
                agent=agent,
                intent=intent,
            )
    return n


async def _victims_behind(
    org: str,
    namespace: str,
    victims: list[dict[str, Any]],
    decided: Collection[str],
    new_row: Any,
    ch: Any,
) -> dict[str, float]:
    """The standing of each of `victims` against `new_row` (`standing.behind`): a peer
    `decided` names stands at `standing.DECIDED` unread, every other is read. Each victim
    is named: the tracker judges an unnamed one against the lowest standing, which any row
    outranks."""
    from server.memory.app import standing as row_standing
    from server.memory.domain import standing

    chosen = {str(i) for i in decided}
    judged = [v for v in victims if str(v["memory_id"]) not in chosen]
    behind: dict[str, float] = dict.fromkeys(
        (str(v["memory_id"]) for v in victims if str(v["memory_id"]) in chosen),
        standing.DECIDED,
    )
    if judged:
        behind |= await row_standing.behind(
            org, namespace, judged, ch=ch, known=[] if new_row is None else [new_row]
        )
    return behind


async def check_against_shared(
    *,
    org: str,
    namespace: str,
    target_key: str,
    memory_type: str,
    embedding: list[float],
) -> list[dict[str, Any]]:
    """Find scope='shared' rows in the same (org, namespace) that are
    semantically close to the value being promoted, but under a
    DIFFERENT memory_key. Returns peer rows (memory_key, value,
    distance) when cosine distance ≤ (1 - threshold); empty list when
    nothing conflicts.

    Same memory_key on re-promote is legitimate (supersedes via
    higher version) and is excluded — `WHERE memory_key != target_key`.

    Caller raises SHARED_CONFLICT when the list is non-empty.
    """
    if not embedding:
        # Embedding stub → skip rather than block promotion; worker reconciles.
        return []

    threshold = await _resolve_threshold(org, namespace, memory_type=memory_type)
    max_distance = 1.0 - threshold

    dim = len(embedding)  # equal-length filter; see check_on_commit

    ch = get_client()
    params: dict[str, Any] = {
        "org": org,
        "mt": memory_type,
        "self_key": target_key,
        "dim": dim,
        "emb": embedding,
        "max_dist": max_distance,
    }
    # `loom.shared` holds no label column: its rows are pruned by the namespace names, and
    # the whole condition goes on the joined vector rows.
    label = await label_scope.scope(org, [namespace])
    in_label = label_scope.namespaces_sql(label, params, alias="e")
    rows = await ch.query_all(
        """
        SELECT
            s.memory_key,
            s.value,
            """
        + "cosineDistance(e.embedding, {emb:Array(Float32)})"
        + """ AS dist
        FROM loom.shared s FINAL
        JOIN loom.memory_embeddings e FINAL
          ON  e.org = s.org AND e.namespace = s.namespace
          AND e.memory_key = s.memory_key
          AND e.scope = 'shared'
        WHERE s.org = {org:String}
          AND """
        + label_scope.key_sql(label, params, alias="s")
        + """
          AND """
        + in_label
        + """
          AND s.memory_type = {mt:String}
          AND s.memory_key != {self_key:String}
          AND s.tombstoned_at IS NULL
          AND e.tombstoned_at IS NULL
          AND e.embedding_dim = {dim:UInt16}
          AND length(e.embedding) > 0
        HAVING dist <= {max_dist:Float32}
        ORDER BY dist ASC
        LIMIT 5
        """,
        params=params,
    )
    return rows


# The rows a conflict mark may touch: the live ones, and a proposal on trial.
_MARKABLE = (*LIVE_STATUSES, "proposed")


async def mark_peers_conflicted(
    *,
    org: str,
    new_memory_id: str,
    peer_ids: list[str],
    expected_sha256: str = "",
    peer_sha256: dict[str, str] | None = None,
    namespace: str,
) -> str:
    """Cross-link the new row with its live peers in `namespace` and flag both
    `conflicted` (a proposal keeps its status). A row given a hash judged, the new row
    by `expected_sha256` or a peer by `peer_sha256`, is flagged only while it holds it,
    at its read version + 1. Returns
    `conflict` when flagged; `moved` when the new row was not (replaced, retired, or
    under `expected_sha256` no longer the judged write), and no peer is touched;
    `clear` when no peer was live, and for a derived shadow's rows, which are never
    flagged: no operation settles a pair stored there and the conflict resolver reads
    none. A served row whose key holds a protected memory under its other name is left as
    one retired is, never refused (`protection_gate.rejudged_apart`): the new row's write
    stands. A proposal is marked, since it takes no memory's place."""
    import server.memory.store as memory_repo

    if is_shadow(namespace):
        return "clear"

    def _merged(existing: list[str], additions: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for item in [*existing, *additions]:
            val = str(item)
            if val and val not in seen:
                seen.add(val)
                out.append(val)
        return out

    # A strong read, so a retirement this write just made is seen: a peer retired
    # since the verdict stays retired. One retiring between this read and the new
    # row's write is still listed in the new row's `conflict_with` (the peer write
    # below skips it); closing that would need the new row's write confirmed, and
    # a mark is best effort.
    heads = await memory_repo.heads_by_ids(org, namespace, peer_ids, strong=True)

    def _peer_moved(row: Any) -> bool:
        """A peer the judgement no longer covers: retired, or revised or pinned since."""
        if row.status not in _MARKABLE:
            return True
        if peer_sha256 is None:
            return False
        judged = peer_sha256.get(str(row.memory_id), "")
        return bool(row.pinned) or str(row.content_sha256 or "") != judged

    live = [p for p in peer_ids if (row := heads.get(p)) is not None and not _peer_moved(row)]
    # Strong: the row was just written (or revised under its own id), and a stale
    # read would rebuild the version before it at a higher one. A row retired since
    # (by a verdict reached since, or the resolver's) is left retired, and so are its
    # peers.
    judged_skip, version = judged_write(expected_sha256)

    def _skip_new(row: Any) -> bool:
        return row.status not in _MARKABLE or (judged_skip is not None and judged_skip(row))

    if not live:
        if judged_skip is None:
            return "clear"  # an inline verdict: nothing left to flag
        # A verdict reached after the write says whether it would have flagged the row,
        # by the write's own rule: a revision since owes its own judgement, so this one
        # is moved.
        row = await memory_repo.get_by_id(
            new_memory_id,
            org=org,
            namespace=namespace,
            scope=WHOLE_NAMESPACE,
            fresh=True,
            strong=True,
        )
        return "clear" if row is not None and not _skip_new(row) else "moved"

    # A proposal (a fact on trial) keeps its status and only
    # records the contradiction; it is surfaced when the proposal is accepted
    # (memory.proposal_decide re-runs this for it). Until then an established
    # peer is not flagged over an untested row.
    new_is_proposal = False

    def _new(row: Any) -> dict[str, Any]:
        nonlocal new_is_proposal
        new_is_proposal = row.status == "proposed"
        return {
            "status": "proposed" if new_is_proposal else "conflicted",
            "conflict_with": _merged(row.conflict_with, live),
        }

    marked = await protection_gate.rejudged_apart(
        lambda held: memory_repo.write_versions_by_ids(
            org,
            [new_memory_id],
            lambda row: _new(row) | version(row),
            namespace=namespace,
            skip=lambda row: _skip_new(row) or held(row),
            strong=True,
            judged=judged_skip is not None,
        )
    )
    if not marked:
        return "moved"
    if new_is_proposal:
        return "conflict"
    # The peers are read again here, not built from `heads` above. Those rows carry
    # every column, but they were read before the new row was marked: a peer revised
    # or retired in the meantime would be written back over at a higher version,
    # undoing that change. Reading just before the write keeps that window small.
    await protection_gate.rejudged_apart(
        lambda held: memory_repo.write_versions_by_ids(
            org,
            live,
            lambda row: {
                "status": "proposed" if row.status == "proposed" else "conflicted",
                "conflict_with": _merged(row.conflict_with, [new_memory_id]),
                # A judged peer lands above the row read, never above a later revision.
                **({"version": int(row.version) + 1} if peer_sha256 is not None else {}),
            },
            # Retired (or, judged, revised or pinned) between the read above and this
            # write: left as it is.
            namespace=namespace,
            skip=lambda row: _peer_moved(row) or (holds_fact(row) and held(row)),
            strong=True,
            judged=peer_sha256 is not None,
        )
    )
    return "conflict"


async def mark_judged_write(
    *,
    org: str,
    namespace: str,
    memory_id: str,
    expected_sha256: str,
    update: Callable[[Any], dict[str, Any]],
) -> bool:
    """Land a verdict reached after a write on that row alone, no peer touched:
    `update(row)`'s columns, at its read version + 1, while it is live and still holds
    the content `expected_sha256` hashes (`judged_write`). Where the namespace's
    protection is on, a row a person stands behind by now takes a flag and is made no
    duplicate, which only they may do, and one whose key holds such a memory under its
    other name is left (`protection_gate.rejudged_apart`). Whether it landed."""
    import server.memory.store as memory_repo

    judged_skip, version = judged_write(expected_sha256)
    if judged_skip is None:
        return False  # a row stored without a hash is no write a later verdict can name

    def _moved(row: Any) -> bool:
        return row.status not in _MARKABLE or judged_skip(row)

    refused = False

    async def land(held: Callable[[Any], bool]) -> int:
        nonlocal refused
        # The first pass leaves the read of the rule to its commit.
        persons = await protection_gate.skipper(org, namespace, "retire") if refused else None
        refused = True  # another pass runs only when this one is

        def _left(row: Any) -> bool:
            if _moved(row) or held(row):
                return True
            if persons is None:
                return False
            return update(row).get("status") == "duplicate" and persons(row)

        return await memory_repo.write_versions_by_ids(
            org,
            [memory_id],
            lambda row: update(row) | version(row),
            namespace=namespace,
            skip=_left,
            strong=True,
            judged=True,
        )

    return bool(await protection_gate.rejudged_apart(land))


def judged_write(
    sha: str,
) -> tuple[Callable[[Any], bool] | None, Callable[[Any], dict[str, Any]]]:
    """(skip, version) for `write_versions_by_ids` landing a later verdict on the
    write it judged: a row `takes_verdict` refuses is left alone, and the new version is
    the read's + 1, so a revision committed after the read stays the newest row.
    No-ops without `sha` (an inline verdict, or a row stored without one)."""
    if not sha:
        return None, lambda _row: {}
    return (
        lambda row: not takes_verdict(row, sha),
        lambda row: {"version": int(row.version) + 1},
    )


def takes_verdict(row: Any, sha: str) -> bool:
    """Whether a verdict on the content `sha` hashes may land on `row`: it holds that
    content still. A redaction replaces the content and keeps the stored hash."""
    return row.redacted_at is None and holds_content(row, sha)


def holds_content(row: Any, sha: str) -> bool:
    """Whether `sha` is the row's stored hash, or the hash of its value in its other form:
    `memory.verify` stores the hash of the value as a read serves it, which differs from
    the hash of the text where the JSON column renders the object otherwise."""
    return str(row.content_sha256 or "") == sha or refusals.holds(
        build_memory_version_row(row), sha
    )


class FlaggedRestater(NamedTuple):
    """A restater `mark_restaters` wrote: the hash `conflicts.list` serves for its value,
    whether it already awaited a decision against another row, and the version and
    `conflict_with` written."""

    value_sha256: str
    was_conflicted: bool
    version: int
    conflict_with: tuple[str, ...]


class MarkedRestaters(NamedTuple):
    # Restater id -> what its new version records.
    flagged: dict[str, FlaggedRestater]
    # Restaters flagged against the successor before: not written again.
    already: list[str]
    # The successor no longer held the judged hash when the mark read it: nothing written.
    successor_moved: bool


async def mark_restaters(
    *,
    org: str,
    namespace: str,
    successor_id: str,
    successor_sha: str,
    peer_values: Mapping[str, str],
) -> MarkedRestaters:
    """Flag each restater in `peer_values` (id -> the value it was judged by) `conflicted`
    against the row that replaced the value it restates, one-sided: the restater names the
    successor, and the successor is never written, so a resolve of the restater decides it
    alone (`conflicts_ops._sides`). A restater that is retired, pinned, a distilled event,
    holds another value by now, or is already flagged against the successor is left as it
    is; nothing is written once the successor no longer holds `successor_sha`
    (`successor_moved`). The caller holds each restater's key write lock (`restates`), so
    the restater is read and written with no other locking writer between, and lands at
    its read version + 1."""
    import server.memory.store as memory_repo

    flagged: dict[str, FlaggedRestater] = {}
    already: dict[str, None] = {}
    held = False  # the successor's guard: `skip` sees the successor only once it held

    def skip(row: Any) -> bool:
        nonlocal held
        mid = str(row.memory_id)
        if mid == successor_id:
            held = True
            return True  # read with the restaters to learn whether its guard held
        if row.status not in ("active", "conflicted") or row.pinned:
            return True
        if memory_stage.is_distilled_event(row.source_trace):
            # The conflict resolver releases an event's pairs once and reads it no more, so
            # a one-sided flag on it would stay (an undecided row `candidates` leaves out).
            return True
        if memory_repo.stored_value_text(row) != peer_values.get(mid):
            return True  # revised since it was judged
        if row.status == "conflicted" and successor_id in map(str, row.conflict_with):
            already[mid] = None
            return True
        return False

    def change(row: Any) -> dict[str, Any]:
        version = int(row.version) + 1
        named = tuple(dict.fromkeys([*map(str, row.conflict_with), successor_id]))
        flagged[str(row.memory_id)] = FlaggedRestater(
            sha256_value_json(memory_repo.stored_value_text(row)),
            row.status == "conflicted",
            version,
            named,
        )
        return {"status": "conflicted", "conflict_with": list(named), "version": version}

    async def write(apart: Callable[[Any], bool]) -> int:
        nonlocal held
        held = False
        flagged.clear()  # what a refused write would have flagged
        return await memory_repo.write_versions_by_ids(
            org,
            [*peer_values, successor_id],
            change,
            namespace=namespace,
            skip=lambda row: skip(row) or apart(row),
            strong=True,
            judged=True,
            guard_sha256={successor_id: successor_sha},
        )

    written = await protection_gate.rejudged_apart(write)
    return MarkedRestaters(flagged if written else {}, list(already), not held)


async def peer_rows(
    *,
    org: str,
    namespace: str,
    memory_type: str,
    memory_key: str,
    embedding: list[float],
    max_distance: float,
    user_id: str,
    write_scope: tuple[str, ...],
    from_heads: bool = False,
    label_set_id: int = 0,
) -> list[dict[str, Any]]:
    """The rows `check_on_commit` would read for this write, fetched by the caller so it
    can pass them back (`candidate_rows`) and add what commits next: the writer's peers
    in its scope (`_writer_scope`) and every pinned peer (a scope that does not resolve
    sees only pinned ones), of the write's scope key and beside its label set
    `label_set_id`, with their distances. A key-identified type, which no pinned row
    refuses, reads no pinned row past its candidates (`_pinned_past`), as `_read_peers`
    reads it. `from_heads`: the scoped peers' rows come from the Postgres heads
    (`nearest_peer_rows`)."""
    ch = get_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "mt": memory_type,
        **_own_keys(memory_key),
        "emb": embedding,
        "max_dist": max_distance,
        "dim": len(embedding),
    }
    return await _scoped_and_pinned_peers(
        ch,
        params,
        _writer_scope(user_id),
        write_scope=write_scope,
        from_heads=from_heads,
        pinned=memory_type not in KEY_IDENTIFIED_TYPES,
        label_set_id=label_set_id,
    )


async def without_erased(
    org: str, namespace: str, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The peers an erasure has not removed from the Postgres authority. ClickHouse still
    holds a peer until the erasure's ClickHouse steps run, and a verdict linking it is
    refused at commit (`pg_memory.PeerErased`)."""
    from server.memory.store import pg_memory

    if not rows or not pg.enabled():
        return rows
    gone = await pg_memory.erased_ids(org, namespace, [str(r["memory_id"]) for r in rows])
    return [r for r in rows if str(r["memory_id"]) not in gone]


def trim_peers(
    rows: list[dict[str, Any]], user_id: str, write_scope: tuple[str, ...]
) -> list[dict[str, Any]]:
    """Nearest first, the shape `peer_rows` returns: of the write's scope key, at most
    `PEER_LIMIT` rows inside the writer's scope, and the pinned rows outside it among
    the `PEER_LIMIT` nearest pinned ones (`pinned_peers_sql`)."""
    rows = fact_scope.peers_for(rows, write_scope)
    scope = _writer_scope(user_id)

    def inside(r: Mapping[str, Any]) -> bool:
        return scope is not None and row_in_read_scope(scope, r.get("user_id"), r.get("session_id"))

    rows = sorted(rows, key=lambda r: (float(r["dist"]), str(r.get("memory_key") or "")))
    near = [r for r in rows if inside(r)][:PEER_LIMIT]
    pinned = [r for r in rows if r.get("pinned")][:PEER_LIMIT]
    return near + [r for r in pinned if not inside(r)]


def _live_peer(row: Mapping[str, Any]) -> bool:
    """Whether a stored row is live as a peer: not deleted, with a search document (a 'high'
    row is never a peer, so its value never reaches the LLM, and a redacted one holds no
    value), active or conflicted, and not past its end (`memory_stage.row_ended`)."""
    from server.memory.store import pg_memory

    return (
        row.get("tombstoned_at") is None
        and pg_memory.embedded(row)
        and str(row.get("status") or "active") in ("active", "conflicted")
        and not memory_stage.row_ended(row)
    )


def could_be_peer(row: Mapping[str, Any], user_id: str, write_scope: tuple[str, ...]) -> bool:
    """Whether a committed row can be a peer of this writer's check, its type, key and
    distance aside: live (`_live_peer`), of the write's scope key (a row whose tags were not
    read may be one), and inside the writer's scope or pinned. The scoped arm of
    `peer_rows(from_heads=True)` keeps only live heads; the pinned rows both arms read and
    the row reads without `from_heads` can still return a 'high' or redacted row until the
    retirement of the key's older vector is published."""
    if not _live_peer(row):
        return False
    tags = row.get("tags")
    if tags is not None and fact_scope.scope_id(tags, str(row.get("session_id") or "")) != "|".join(
        write_scope
    ):
        return False
    if row.get("pinned"):
        return True
    scope = _writer_scope(user_id)
    return scope is not None and row_in_read_scope(scope, row.get("user_id"), row.get("session_id"))


async def peer_distance(org: str, namespace: str, memory_type: str, cfg: Any) -> float:
    """How far `check_on_commit`'s peer statements reach for this write: a commit
    in that radius can change the verdict (`pg_admission.absorb`)."""
    threshold = cfg.threshold
    if threshold is None:
        threshold = await _resolve_threshold(org, namespace, memory_type=memory_type)
    return _peer_query_distance(float(threshold))
