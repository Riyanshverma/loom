"""stewardship.assign / review / list / get.

A namespace admin names who answers for a shared memory or a document of the namespace
and how often it is reviewed; a person who can write the namespace records a review of
the content they read; every viewer of the namespace reads who maintains what. Each
assignment and each review is one appended row of `loom.stewardship_events`. `state`
and `problem` are derived on every read (`server.memory.domain.stewardship`) from the
newest assignment and review, the target's live head, the steward's direct grant, the
revocation list and the org's groups, so nothing here is updated in place and a revoked
or ungranted steward reads as a problem on the next call.

A review binds the content hash its caller read. A confirm attests the memory through
`handle_memory_verify` and the other results remove a live attestation of that content
through it, so a review that asks for a correction leaves behind no attestation it
found. The review row is written after that write, and a failed one records no review.
A document has no attestation: its review binds the hash its row stores, the one
`knowledge.get` serves, and writes the review row alone.
On a single-user server only this machine reaches, the one user reviews from the HTTP op
transport (`server.auth.single_user.single_user_person`), as `human:you`.
Two reviews that overlap are not ordered against each other: a confirm can attest after
a correction request found nothing to remove, or write its row after a correction
request removed its attestation, until the next review of the item.

Every statement on the table runs under `own_write_reads()`: a list or an assign that
lands on another replica than the last write still reads it.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from server.auth import aliases, authz, revocation, sharing
from server.auth.single_user import acting_subject, single_user_person
from server.core import audit_label, label_scope, naming, pg
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import as_aware_utc, naive_utc_now, to_naive_utc
from server.core.error_summary import error_summary
from server.core.errors import (
    AuthInsufficientError,
    LoomServerError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.principals import GROUP
from server.identity.app import scim_groups
from server.identity.app.direct_roles import direct_roles
from server.identity.app.reviewers import person
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.app import document_reads, drafts, marks_read
from server.memory.api.models_crud import MemoryVerifyInput
from server.memory.api.models_stewardship import (
    StewardshipAssignInput,
    StewardshipAssignOutput,
    StewardshipCounts,
    StewardshipGetInput,
    StewardshipGetOutput,
    StewardshipItem,
    StewardshipListInput,
    StewardshipListOutput,
    StewardshipReview,
    StewardshipReviewInput,
    StewardshipReviewOutput,
    StewardshipReviewRow,
)
from server.memory.app import decision_review
from server.memory.app.provenance import deciding_actor, label_actor
from server.memory.app.search import pg_validation
from server.memory.app.verify import current_content_sha256, handle_memory_verify
from server.memory.domain import stewardship as rules
from server.memory.domain import trust
from server.memory.store import stewardship as store
from server.memory.store.reads import label_heads_by_identity_keys, live_revisions
from server.memory.store.rows import IdentityKey
from server.observability import degradations
from server.operations.base import Role
from server.operations.read_projection import project_rows

# The first build whose erasure has a step for loom.stewardship_events: the number of
# the migration that makes the table (tests/unit/test_stewardship_assign.py ties it to
# the file).
STEWARDSHIP_MIGRATION = 132
# The list statement's bound: a concurrent overshoot of the soft ceiling is listed, and
# a result that reaches the bound fails the call instead of serving a cut list as whole.
_STATE_CAP = 2 * rules.MAX_ITEMS + 1
# A target as the table keys it: (target_kind, target_key, agent). A document's key is
# its `source_uri` and its agent is '-': the address of a document names no agent.
_Target = tuple[rules.TargetKind, str, str]
_NAMESPACE_ROW: _Target = ("namespace", "", "-")
# The kinds that are items. A row of any other kind but the namespace's is one a newer
# build wrote: no item is derived from it.
_ITEM_KINDS = ("memory", "document")
_ALWAYS = frozenset({"target_kind", "target_key", "agent"})

# The memory row a memory target names, as its head is read: (agent, memory_key). Its
# user and session are always '-'.
HeadKey = tuple[str, str]


def _head_key(target: _Target) -> HeadKey:
    _, key, agent = target
    return (agent, key)


async def require_fleet() -> None:
    """Refuse a write while a live replica predates the table: its erasure has no step
    for the rows, and an unread fleet refuses."""
    from server.auth.machines import fleet_at

    if not await fleet_at(get_client(), STEWARDSHIP_MIGRATION):
        raise OverloadedError(
            "not every replica records stewardship; retry after the rollout", retry_after_s=30
        )


async def stewardship_heads(
    org: str, namespace: str, targets: Sequence[HeadKey]
) -> dict[HeadKey, rules.Head]:
    """The live head of each memory target, as every stewardship op reads it, so the
    refusal of an assign and the `missing` of a list cannot disagree. A target whose
    head the caller's label scope hides reads as ABSENT, as `memory.get` answers it."""
    heads, hidden = await _memory_heads(org, namespace, targets)
    return heads | dict.fromkeys(hidden, rules.ABSENT)


async def _memory_heads(
    org: str,
    namespace: str,
    targets: Sequence[HeadKey],
    *,
    held: dict[IdentityKey, dict[str, Any]] | None = None,
) -> tuple[dict[HeadKey, rules.Head], set[HeadKey]]:
    """The live head of each memory target the caller's label scope admits, and apart
    from them the targets whose head it hides, live or deleted (`_unserved`). Only a row
    the namespace shares is a target. Under the Postgres authority the read waits for
    ClickHouse to hold what was committed and fails with that 503 past the wait, never
    with a wrong state. A target is unsettled when its row was revised between the two
    reads of `live_revisions`, or when ClickHouse trails the authority's live head of
    its key (`_unserved`). It is read once more; still unsettled, the call asks for a
    retry. With `held`, for a call that notes its targets' label rows, the rows are read
    into it before the head (under Postgres after the wait for ClickHouse, inside
    `published_reads`), and serve the judgement of a target `live_revisions` serves no row
    for; an unsettled target's are read again before its head is, so a write between the
    two reads is judged as the head read finds it."""
    if not targets:
        return {}, set()
    names = label_scope.read_names(await label_scope.scope(org, [namespace]))
    async with pg_validation.published_reads(org, names):
        if held is not None:
            await _read_labels(org, namespace, targets, held)
        heads, hidden = await _heads_once(org, namespace, targets, held)
        unsettled = [t for t, head in heads.items() if head is None]
        if unsettled:
            if held is not None:
                await _read_labels(org, namespace, unsettled, held)
            again, gone = await _heads_once(org, namespace, unsettled, held)
            heads.update(again)
            for t in gone:
                del heads[t]
            hidden |= gone
    settled = {t: head for t, head in heads.items() if head is not None}
    if len(settled) < len(heads):
        raise OverloadedError("a memory changed while its state was read; retry", retry_after_s=1)
    return settled, hidden


async def _heads(
    org: str, namespace: str, targets: Sequence[_Target], *, noted: bool = False
) -> dict[_Target, rules.Head]:
    """The live head of each item, read by its kind: a memory's through
    `_memory_heads`, a document's from the hash its row stores. A target whose head the
    caller's label scope hides, live or deleted, is left out: every op answers it as a
    target with no item, never as a `missing` one, which would confirm its key to a
    caller who may not read it.

    `noted`, for an assign or a review, whose audit row names its target's key or
    address: the rows each target is judged by that the scope admits are noted for the
    request's audit rows (`audit_label.note`), so that audit row is listed only to the
    readers of their labels (`_note_memories`, `document_reads.document_heads_split`). A
    memory target's label rows are read with its head and serve the head read's judgement
    too (`_memory_heads`). A row the scope hides is not noted: the call answers its target
    as one with no item, and a note would drop the caller's own audit row from its audit
    list."""
    memories = [t for t in targets if t[0] == "memory"]
    documents = [t for t in targets if t[0] == "document"]
    keys = [_head_key(t) for t in memories]
    held: dict[IdentityKey, dict[str, Any]] | None = {} if noted else None
    by_key, _ = await _memory_heads(org, namespace, keys, held=held)
    if held is not None and keys:
        await _note_memories(org, namespace, keys, held)
    by_uri = await _document_heads(org, namespace, [t[1] for t in documents], noted=noted)
    return {t: by_key[_head_key(t)] for t in memories if _head_key(t) in by_key} | {
        t: by_uri[t[1]] for t in documents if t[1] in by_uri
    }


async def _document_heads(
    org: str, namespace: str, uris: Sequence[str], *, noted: bool = False
) -> dict[str, rules.Head]:
    """The live head of each document target the caller's label scope admits: the
    version, the stored hash and the revision of the row `knowledge.get` serves, read
    without its title or text. Only a document the namespace owns is a target, so one
    user's reads as absent. The read is made where the document's last write is, and
    under the Postgres authority the source's committed head answers while ClickHouse
    does not hold it yet, so no head is unsettled. `noted` as in `_heads`."""
    if not uris:
        return {}
    live, hidden = await document_reads.document_heads_split(
        org, namespace, list(uris), noted=noted
    )
    return {uri: rules.document_head_of(live.get(uri)) for uri in uris if uri not in hidden}


async def _note_targets(org: str, namespace: str, targets: Sequence[_Target]) -> None:
    """The note of `_heads` with `noted`, with no head read: each target's label rows,
    for a call whose audit row names the targets and that reads none of their heads."""
    keys = [_head_key(t) for t in targets if t[0] == "memory"]
    uris = [t[1] for t in targets if t[0] == "document"]
    if keys:
        await _note_memories(org, namespace, keys, await _label_rows(org, namespace, keys))
    if uris:
        await document_reads.note_documents(org, namespace, uris)


async def _label_rows(
    org: str, namespace: str, targets: Sequence[HeadKey]
) -> dict[IdentityKey, dict[str, Any]]:
    """Each memory target's newest row under the namespace and under its derived shadow, a
    deleted one included, with its version and label columns alone and no value
    (`label_heads_by_identity_keys`, the authority's heads under Postgres): one statement
    for the targets."""
    names = naming.key_names(namespace)
    return await label_heads_by_identity_keys(
        [_identity(org, name, t) for t in targets for name in names], include_tombstoned=True
    )


async def _read_labels(
    org: str,
    namespace: str,
    targets: Sequence[HeadKey],
    into: dict[IdentityKey, dict[str, Any]],
) -> None:
    """Read each target's label rows (`_label_rows`) into `into`, in place of any read of
    them before."""
    for t in targets:
        for name in naming.key_names(namespace):
            into.pop(_identity(org, name, t), None)
    into.update(await _label_rows(org, namespace, targets))


async def _note_memories(
    org: str,
    namespace: str,
    targets: Sequence[HeadKey],
    held: Mapping[IdentityKey, dict[str, Any]],
) -> None:
    """Note each memory target's rows that the caller's label scope admits, of those its
    head is judged by (`_judged`), for the request's audit rows that name its key
    (`audit_label.note_admitted`), from its label rows (`held`, `_label_rows`).
    This includes a deleted key's tombstone. The head read notes the exact version
    it served as well, in case publication overtook this snapshot."""
    judged = [row for t in targets for row in _judged(held, org, namespace, t)]
    await audit_label.note_admitted(org, namespace, *judged)


async def _heads_once(
    org: str,
    namespace: str,
    targets: Sequence[HeadKey],
    held: Mapping[IdentityKey, dict[str, Any]] | None,
) -> tuple[dict[HeadKey, rules.Head | None], set[HeadKey]]:
    rows = await live_revisions(
        org,
        namespace,
        scope=WHOLE_NAMESPACE,
        memory_ids=[],
        identities=[(agent, "-", "-", key) for agent, key in targets],
        hash_max_bytes=rules.REVIEWED_VALUE_MAX_BYTES,
        include_expired=False,
        noted=held is not None,
    )
    by_target = {(str(r["agent"]), str(r["memory_key"])): r for r in rows}
    unread = [t for t in targets if t not in by_target]
    trailing, hidden = await _unserved(org, namespace, unread, held)
    heads = {t: rules.head_of(by_target.get(t)) for t in targets if t not in hidden}
    for t in trailing:
        heads[t] = None
    return heads, hidden


async def _unserved(
    org: str,
    namespace: str,
    unread: Sequence[HeadKey],
    held: Mapping[IdentityKey, dict[str, Any]] | None = None,
) -> tuple[list[HeadKey], set[HeadKey]]:
    """Of `unread`, the targets `live_revisions` served no row for, those whose head is
    unsettled and those the caller's label scope hides; any other is absent. Both are
    told from the key's newest row under the namespace and under its derived shadow, a
    deleted one included, with its version and label columns alone and no value
    (`label_heads_by_identity_keys`, the authority's heads under Postgres), each judged
    by the label scope `live_revisions` reads under (`label_scope.admits`). A key is
    hidden when it has a live row and the scope admits none, or, with no live row, when
    the scope does not admit its newest deleted one: a tombstone carries the label of
    the row it replaced, so a memory deleted or renamed stays hidden from a caller who
    could not read it. Under Postgres a committed head can still be waiting for
    publication under either name of the key. An expired head is no longer reviewable.
    If the caller can read a current head,
    read again before asking the caller to retry. The call may already have read the
    label rows into `held`. Otherwise read them here for `unread` alone."""
    if not unread:
        return [], set()
    if held is None:
        held = await _label_rows(org, namespace, unread)
    if not held:
        return [], set()
    scope = await label_scope.scope(org, [namespace])
    trailing: list[HeadKey] = []
    hidden: set[HeadKey] = set()
    for target in unread:
        judged = _judged(held, org, namespace, target)
        if judged and not any(label_scope.admits(r, scope) for r in judged):
            hidden.add(target)
        elif pg.enabled() and any(
            r["tombstoned_at"] is None and not r["expired"] and label_scope.admits(r, scope)
            for r in judged
        ):
            trailing.append(target)
    return trailing, hidden


def _identity(org: str, name: str, target: HeadKey) -> IdentityKey:
    """A memory target's identity under `name`: a shared row's, with no user or session."""
    agent, key = target
    return (org, name, agent, "-", "-", key)


def _judged(
    held: Mapping[IdentityKey, dict[str, Any]], org: str, namespace: str, target: HeadKey
) -> list[dict[str, Any]]:
    """The rows a label scope judges one memory target by, of those
    `label_heads_by_identity_keys` read of it under the namespace and its derived shadow:
    its live rows, else its newest deleted one (`label_scope.judged_rows`)."""
    names = naming.key_names(namespace)
    rows = [held[k] for name in names if (k := _identity(org, name, target)) in held]
    return label_scope.judged_rows(rows, deleted_column="tombstoned_at")


@dataclass(frozen=True)
class _Standing:
    """Whether each named steward of `org` can still act: its direct grant on the
    namespace, the revocation list (the org's own SCIM's too), and the org's groups that
    have a member. The list is this process's, at whatever age it has, and no age is
    judged here: the reminder pass holds before its first read and a request with a token
    was checked against the same list; any other caller reads it at any age."""

    org: str
    roles: dict[str, Role | None]
    live_groups: frozenset[str]

    def problem(self, steward: str) -> rules.Problem | None:
        role = self.roles.get(steward)
        return rules.steward_problem(
            steward,
            revoked=revocation.revoked_outright_any_case(steward, self.org),
            granted=role is not None and role >= Role.WRITER,
            live_groups=self.live_groups,
        )


async def _standing(org: str, namespace: str, stewards: Iterable[str]) -> _Standing:
    """One grant read for every person named; the groups only when one is named."""
    named = {s for s in stewards if s}
    people = sorted(s for s in named if not rules.is_group(s))
    roles = await direct_roles(org, namespace, people)
    groups = await sharing.groups_with_members(org) if len(people) < len(named) else frozenset()
    return _Standing(org, roles, groups)


def _assignment(row: dict[str, Any]) -> rules.Assignment:
    """The newest assignment of a `namespace_state` row."""
    return rules.Assignment(
        steward=str(row["steward"]),
        review_every_days=int(row["review_every_days"]),
        actor=str(row["assigned_by"]),
        at=to_naive_utc(row["assigned_at"]),
    )


def _newest_review(row: dict[str, Any]) -> rules.Review | None:
    """The newest review of a `namespace_state` row; None when it has none."""
    if not row["result"]:
        return None
    return rules.Review(
        result=str(row["result"]),
        sha256=str(row["sha256"]),
        target_version=int(row["target_version"]),
        actor=str(row["reviewed_by"]),
        at=to_naive_utc(row["reviewed_at"]),
        target_revision=int(row["target_revision"]),
    )


def _event_assignment(row: dict[str, Any]) -> rules.Assignment:
    return rules.Assignment(
        steward=str(row["steward"]),
        review_every_days=int(row["review_every_days"]),
        actor=str(row["actor"]),
        at=to_naive_utc(row["at"]),
    )


def _event_review(row: dict[str, Any]) -> rules.Review:
    return rules.Review(
        result=str(row["result"]),
        sha256=str(row["sha256"]),
        target_version=int(row["target_version"]),
        actor=str(row["actor"]),
        at=to_naive_utc(row["at"]),
        target_revision=int(row["target_revision"]),
    )


def _fallback(rows: Iterable[dict[str, Any]]) -> str:
    """The namespace's fallback steward among the rows `target_events` read; '' when
    none is named."""
    return next(
        (
            str(r["steward"])
            for r in rows
            if r["target_kind"] == "namespace" and r["event"] == "assign"
        ),
        "",
    )


def _wire_review(review: rules.Review) -> dict[str, Any]:
    return {
        "reviewed_by": review.actor,
        "reviewed_at": as_aware_utc(review.at),
        "result": review.result,
        "target_version": review.target_version,
        "target_version_text": str(review.target_version),
        "target_revision": review.target_revision if review.target_revision >= 0 else None,
    }


def _item(
    target: _Target,
    assignment: rules.Assignment,
    review: rules.Review | None,
    head: rules.Head | None,
    standing: _Standing,
    fallback: str,
    now: datetime,
    open_marks: Mapping[str, int] | None,
) -> StewardshipItem:
    """The target as every op serves it. An item not under stewardship and the
    namespace row have no state. The namespace row's steward is the fallback itself; an
    item not under stewardship names nobody responsible, because its steward's standing
    is not read. `open_marks` counts the open marks of document targets by address; None
    when they could not be read."""
    kind, key, agent = target
    steward, days = assignment.steward, assignment.review_every_days
    under = head is not None and days > 0
    problem = standing.problem(steward) if under or (kind == "namespace" and steward) else None
    due = rules.next_review_at(head, review, days) if head is not None and under else None
    if under:
        fallback_problem = standing.problem(fallback) if fallback else None
        responsible = rules.responsible(steward, problem, fallback, fallback_problem)
    elif kind == "namespace":
        responsible = rules.responsible(steward, problem, "", None)
    else:
        responsible = ""
    return StewardshipItem(
        target_kind=kind,
        target_key=key,
        agent=agent,
        steward=steward,
        responsible=responsible,
        review_every_days=days,
        assigned_by=assignment.actor,
        assigned_at=as_aware_utc(assignment.at),
        state=rules.state_of(head, review, days, now) if head is not None and under else None,
        problem=problem,
        next_review_at=as_aware_utc(due),
        last_review=StewardshipReview(**_wire_review(review)) if review is not None else None,
        rewritten_since_review=(
            head is not None and under and rules.rewritten_since(kind, head, review)
        ),
        open_marks=open_marks.get(key, 0)
        if kind == "document" and open_marks is not None
        else None,
    )


async def _open_marks(
    org: str, namespace: str, targets: Sequence[_Target]
) -> dict[str, int] | None:
    """The open marks of each document target by address; None, with a note, when they
    could not be read."""
    documents = [key for kind, key, _ in targets if kind == "document"]
    if not documents:
        return {}
    try:
        return await marks_read.open_counts(org, namespace, documents)
    except Exception as e:  # noqa: BLE001 — a count must not sink the stewardship list or the reminder
        degradations.partial("stewardship", "open_marks_unread", error_summary(e))
        return None


@dataclass(frozen=True)
class Attention:
    """What a namespace's items under stewardship ask of its people at one moment."""

    items: tuple[StewardshipItem, ...] = ()
    # The namespace's fallback steward, '' for none, and what keeps it from acting.
    fallback: str = ""
    fallback_problem: rules.Problem | None = None
    # Items per state and per problem; a value with no item is left out.
    by_state: dict[str, int] = field(default_factory=dict)
    by_problem: dict[str, int] = field(default_factory=dict)
    # Items that have a state and name nobody who can act.
    nobody_to_act: int = 0
    # Each account that should act, with how many of its items are not `current`.
    should_act: dict[str, int] = field(default_factory=dict)
    # The namespace holds more rows than one read derives; nothing else is filled.
    too_large: bool = False


async def attention(org: str, namespace: str, now: datetime) -> Attention:
    """Every item of the namespace as of `now` whose target the caller's label scope
    admits, with the counts over all of them: the one derivation the list and the
    reminder share. An item whose target the scope hides is left out of the items and of
    every count, and nothing more is read of it. The reminder pass has no caller and
    reads the plain filter, so it counts what a reader of no label who holds every
    removal would: it leaves out an item stored in the namespace's derived shadow, which
    a reader of its label is listed, and counts one whose row carries a removal, which a
    caller who lacks it is not."""
    with own_write_reads():
        rows = await store.namespace_state(org, namespace, _STATE_CAP)
    if len(rows) >= _STATE_CAP:
        return Attention(too_large=True)
    fallback = next((str(r["steward"]) for r in rows if r["target_kind"] == "namespace"), "")
    listed = [r for r in rows if r["target_kind"] in _ITEM_KINDS]
    targets: list[_Target] = [
        (r["target_kind"], str(r["target_key"]), str(r["agent"])) for r in listed
    ]
    heads = await _heads(org, namespace, targets)
    shown = [(r, t) for r, t in zip(listed, targets, strict=True) if t in heads]
    counts, standing = await asyncio.gather(
        _open_marks(org, namespace, [t for _, t in shown]),
        _standing(org, namespace, [fallback, *(str(r["steward"]) for r, _ in shown)]),
    )
    items = tuple(
        _item(
            target,
            _assignment(r),
            _newest_review(r),
            heads[target],
            standing,
            fallback,
            now,
            counts,
        )
        for r, target in shown
    )
    return Attention(
        items=items,
        fallback=fallback,
        fallback_problem=standing.problem(fallback) if fallback else None,
        by_state=dict(Counter(i.state for i in items if i.state)),
        by_problem=dict(Counter(i.problem for i in items if i.problem)),
        nobody_to_act=sum(1 for i in items if i.state and not i.responsible),
        should_act=dict(
            Counter(i.responsible for i in items if i.responsible and i.state != "current")
        ),
    )


async def listed_attention(org: str, namespace: str, now: datetime) -> Attention:
    """`attention` for a read that lists items: a namespace that holds more rows than
    one read derives fails the read instead of serving a cut list as whole."""
    derived = await attention(org, namespace, now)
    if derived.too_large:
        raise LoomServerError(f"{namespace} holds more items under stewardship than one list reads")
    return derived


def listing_key(item: StewardshipItem) -> tuple[int, int, datetime, str, str, str]:
    """An item's place in a list (`rules.listing_order`)."""
    return rules.listing_order(
        item.state or "current",
        item.problem,
        to_naive_utc(item.next_review_at),
        item.target_key,
        item.agent,
        item.target_kind,
    )


async def handle_stewardship_list(input: StewardshipListInput) -> StewardshipListOutput:
    """Every item of the namespace is derived, whatever the filters: the counts are
    over all of them, and the filters, the order and the cut apply afterwards."""
    org, ns = input.org, input.namespace
    derived = await listed_attention(org, ns, naive_utc_now())
    items = derived.items
    mine = await caller_spellings(org) if input.mine else frozenset()
    matched = sorted((i for i in items if _matches(i, input, mine)), key=listing_key)
    page = await _with_open_drafts(org, ns, matched[: input.limit])
    return StewardshipListOutput(
        items=project_rows(page, StewardshipItem, input.fields, always=_ALWAYS),
        truncated=len(matched) > input.limit,
        counts=StewardshipCounts(
            total=len(items),
            by_state=derived.by_state,
            by_problem=derived.by_problem,
            nobody_to_act=derived.nobody_to_act,
        ),
        fallback_steward=derived.fallback,
        fallback_problem=derived.fallback_problem,
    )


async def _with_open_drafts(
    org: str, namespace: str, page: list[StewardshipItem]
) -> list[StewardshipItem]:
    """`page` with the open drafts of each document item counted, for a caller who
    writes the namespace (`page` unchanged for another); a failed read leaves them out,
    noted."""
    docs = [(namespace, i.target_key) for i in page if i.target_kind == "document"]
    if not docs or not await authz.row_reach(org, namespace, authz.Role.WRITER):
        return page
    try:
        rows = await drafts.open_rows_for(org, docs, writer_namespaces={namespace})
    except Exception as e:  # noqa: BLE001 — a count must not sink the stewardship list
        degradations.partial("stewardship", "open_drafts_unread", error_summary(e))
        return page
    counts = Counter(r.source_uri for r in rows)
    return [
        i.model_copy(update={"open_drafts": counts[i.target_key]})
        if i.target_kind == "document"
        else i
        for i in page
    ]


def _matches(item: StewardshipItem, input: StewardshipListInput, mine: frozenset[str]) -> bool:
    if input.state and item.state not in input.state:
        return False
    if input.problems_only and item.problem is None:
        return False
    return not input.mine or is_mine(item, mine)


def is_mine(item: StewardshipItem, spellings: frozenset[str]) -> bool:
    """Whether the item is the caller's to act on: the account that should act is one of
    the caller's `spellings` (`caller_spellings`). The one meaning of `mine`, for
    stewardship.list and knowledge.list."""
    return item.responsible in spellings


async def caller_spellings(org: str) -> frozenset[str]:
    """The caller's subject (`acting_subject`) and its other spellings, lower-cased;
    empty for a caller with none."""
    subject = acting_subject()
    if not subject:
        return frozenset()
    return frozenset(aliases.lowered(await aliases.subject_aliases(org, subject)))


async def handle_stewardship_get(input: StewardshipGetInput) -> StewardshipGetOutput:
    return await _read_target(input.org, input.namespace, _target(input))


async def _read_target(
    org: str,
    namespace: str,
    target: _Target,
    *,
    assumed: rules.Assignment | None = None,
    heads: dict[_Target, rules.Head] | None = None,
) -> StewardshipGetOutput:
    """One target's item and newest reviews, from the target's own rows and the
    namespace row, read by their key prefixes. `assumed` stands as the target's newest
    assignment: the row an assign appends after this read, and its dry run does not.
    `heads` is the target's head as the call already read it (`_heads`). A target whose
    head the caller's label scope hides answers as one with no item, before anything
    more is read of it."""
    with own_write_reads():
        rows = await store.target_events(org, namespace, *target, rules.REVIEWS_SHOWN)
    own = [r for r in rows if r["target_kind"] == target[0]]
    assigned = assumed or next((_event_assignment(r) for r in own if r["event"] == "assign"), None)
    if assigned is None:
        return StewardshipGetOutput(found=False)
    fallback = _fallback(rows)
    reviews = [_event_review(r) for r in own if r["event"] == "review"]
    # A namespace target has no head and no marks: each read answers {} without a query.
    if heads is None:
        heads = await _heads(org, namespace, [target])
    if target[0] != "namespace" and target not in heads:
        return StewardshipGetOutput(found=False)
    head = heads.get(target)
    counts, standing = await asyncio.gather(
        _open_marks(org, namespace, [target]),
        _standing(org, namespace, [assigned.steward, fallback]),
    )
    item = _item(
        target,
        assigned,
        reviews[0] if reviews else None,
        head,
        standing,
        fallback,
        naive_utc_now(),
        counts,
    )
    live = head.content_sha256 if head is not None and head.unavailable is None else ""
    return StewardshipGetOutput(
        found=True,
        item=item,
        reviews=[
            StewardshipReviewRow(
                **_wire_review(r), of_current_content=bool(live) and r.sha256 == live
            )
            for r in reviews
        ],
    )


def _target(
    input: StewardshipGetInput | StewardshipAssignInput | StewardshipReviewInput,
) -> _Target:
    """The target a call addresses. The namespace is one row with no key, and a
    document is addressed by its `source_uri` alone, whatever `agent` the call carries:
    the SDK, the CLI and MCP put the caller's agent on a call that leaves it out."""
    if input.target_kind == "namespace":
        if input.target_key:
            raise ValidationError("target_key: leave it out for the namespace")
        return _NAMESPACE_ROW
    if input.target_kind == "document":
        if not input.target_key:
            raise ValidationError("target_key: a document target names its source_uri")
        return ("document", input.target_key, "-")
    if not input.target_key:
        raise ValidationError("target_key: a memory target names its key")
    return ("memory", input.target_key, input.agent)


async def handle_stewardship_assign(input: StewardshipAssignInput) -> StewardshipAssignOutput:
    """Append the assignment when it differs from the stored one. Only a steward that
    differs from the stored one is checked, so an admin can change the interval of an
    item whose steward has a problem; only an item put under stewardship needs a live
    target, so an item whose memory is gone can be ended. The item answered is built
    before the insert, from what the call read and the row it writes. A dry run passes
    the same checks and appends nothing, so it answers the refusal the write would get,
    or that item. An item's head is read once for the call when an assignment is stored
    or the call changes it, and its rows are noted for the call's audit row (`_heads`);
    an answer that finds nothing stored and changes nothing reads no head and notes the
    target's label rows alone (`_note_targets`)."""
    target = _target(input)
    _refuse_malformed(input)
    await require_fleet()
    org, ns = input.org, input.namespace
    with own_write_reads():
        rows = await store.target_events(org, ns, *target, 1)
    stored = next(
        (
            _event_assignment(r)
            for r in rows
            if r["target_kind"] == target[0] and r["event"] == "assign"
        ),
        None,
    )
    # A stored item's head, read once for the call and noted for its audit row, which
    # names the target: a target whose head the caller's label scope hides answers as one
    # nobody assigned, so the call ignores the stored assignment and writes nothing.
    item = target[0] != "namespace"
    heads = await _heads(org, ns, [target], noted=True) if item and stored is not None else None
    if heads is not None and target not in heads:
        stored = None
    was = stored or rules.Assignment(steward="", review_every_days=0, actor="", at=datetime.min)
    steward = was.steward if input.steward is None else await _checked_steward(input, was.steward)
    days = was.review_every_days if input.review_every_days is None else input.review_every_days
    if (steward, days) == (was.steward, was.review_every_days):
        if item and heads is None:
            await _note_targets(org, ns, [target])
        return _assigned(input, await _read_target(org, ns, target, heads=heads), changed=False)
    if item:
        if days == 0 and was.review_every_days == 0:
            raise ValidationError(
                "review_every_days: an item not under stewardship needs an interval of "
                f"{rules.MIN_INTERVAL_DAYS} days or more"
            )
        if heads is None:
            heads = await _heads(org, ns, [target], noted=True)
        if days > 0 and was.review_every_days == 0:
            await _admit_item(org, ns, target, heads)
    assignment = rules.Assignment(
        steward=steward,
        review_every_days=days,
        actor=label_actor(),
        at=rules.next_at(_now_ms(), stored.at if stored else None),
    )
    # The item is derived once, with the row as the target's newest assignment, so a dry
    # run and the write answer alike. The insert is the call's last statement: a read
    # that fails leaves no row behind an answer that says the call failed.
    read = await _read_target(org, ns, target, assumed=assignment, heads=heads)
    if not input.dry_run:
        await store.insert_event(
            store.assign_row(
                org,
                ns,
                target,
                at=assignment.at,
                steward=steward,
                review_every_days=days,
                actor=assignment.actor,
            )
        )
    return _assigned(input, read, changed=True)


def _assigned(
    input: StewardshipAssignInput, read: StewardshipGetOutput, *, changed: bool
) -> StewardshipAssignOutput:
    return StewardshipAssignOutput(changed=changed, item=read.item, dry_run=input.dry_run)


def _now_ms() -> datetime:
    """The clock at the precision the table stores, so a comparison with a stored `at`
    is the comparison ClickHouse makes."""
    now = naive_utc_now()
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


def _refuse_malformed(input: StewardshipAssignInput) -> None:
    """The rules a request breaks whatever is stored. In the handler, not a model
    validator: the transport validates a body before it authorizes the caller."""
    days = input.review_every_days
    if input.steward is None and days is None:
        raise ValidationError("steward, review_every_days: send at least one of them")
    if input.target_kind == "namespace" and days is not None:
        raise ValidationError(
            "review_every_days: the namespace takes a fallback steward and no interval"
        )
    if days is not None and 0 < days < rules.MIN_INTERVAL_DAYS:
        raise ValidationError(
            f"review_every_days: {rules.MIN_INTERVAL_DAYS} to {rules.MAX_INTERVAL_DAYS} days, "
            "or 0 to end stewardship"
        )
    if days == 0 and input.steward:
        raise ValidationError("steward: an item whose stewardship ends takes no steward")


async def _checked_steward(input: StewardshipAssignInput, stored: str) -> str:
    """The steward a call names, as it is stored: an account's canonical subject in
    lower case, `group:<id>`, or '' for nobody. A steward that differs from the stored
    one must be able to act: a person holds a live direct grant of writer or above and
    can sign in; a group is live and has a member."""
    named = (input.steward or "").strip().lower()
    if not named:
        return ""
    if rules.is_group(named):
        return await _checked_group(input, named, stored)
    if not rules.names_an_account(named):
        raise ValidationError(f"a steward is a Loom account or a group; {named} is neither")
    subject = (await aliases.canonical_subject(input.org, named)).lower()
    if subject == stored:
        return subject
    if revocation.revoked_outright_any_case(subject, input.org):
        raise ValidationError(f"{subject} cannot sign in; name another steward")
    role = (await direct_roles(input.org, input.namespace, [subject])).get(subject)
    if role is None or role < Role.WRITER:
        raise ValidationError(
            f"{subject} holds no writer or admin grant on {input.namespace}; "
            "grant one with grants.create, or name a group"
        )
    return subject


async def _checked_group(input: StewardshipAssignInput, named: str, stored: str) -> str:
    if input.target_kind == "namespace":
        raise ValidationError("steward: the fallback steward is a person, not a group")
    if named == stored:
        return named
    group_id = named.removeprefix(GROUP)
    group = await scim_groups.fetch_group(input.org, group_id)
    if group is None or not group["members"]:
        raise ValidationError(f"group {group_id} is not a live group with a member")
    return named


async def _admit_item(
    org: str, namespace: str, target: _Target, heads: Mapping[_Target, rules.Head]
) -> None:
    """An item put under stewardship fits under the ceiling and has a reviewable head,
    as the call read it (`heads`). The ceiling is read and then written with no claim,
    so concurrent calls can pass it by a few: it bounds what one list derives, and the
    list reads past it. It counts every item, those whose target the caller's label scope
    hides too: a bound that skipped them would no longer bound the list."""
    with own_write_reads():
        rows = await store.namespace_state(org, namespace, _STATE_CAP)
    if sum(r["target_kind"] in _ITEM_KINDS for r in rows) >= rules.MAX_ITEMS:
        raise ValidationError(
            f"{namespace} has {rules.MAX_ITEMS} items under stewardship; end one first"
        )
    # A head the caller's label scope hides answers as none.
    head = heads.get(target, rules.ABSENT)
    if head.unavailable == "absent":
        raise NotFoundError(f"no live {target[0]} {target[1]} in {namespace}")
    if head.unavailable == "unhashed":
        raise ValidationError(
            "a document stored without a content hash takes no steward; write it again"
        )
    if head.unavailable == "high":
        raise ValidationError("a sensitive memory takes no steward")
    if head.unavailable == "size":
        raise ValidationError(
            f"a memory over {rules.REVIEWED_VALUE_MAX_BYTES} bytes takes no steward; "
            "store it as a document"
        )


_UNAVAILABLE = "{key} is unavailable for review"


async def handle_stewardship_review(input: StewardshipReviewInput) -> StewardshipReviewOutput:
    """Record the caller's review of the content `if_match_sha256` names. The caller is
    a person: a review says somebody read the text. The item is under stewardship and
    its head is reviewable by the rule the list reads `missing` from; then the head is
    read strongly, and other content than the caller read answers 409 with the live
    hash. A confirm attests through the verify handler, the other results remove a live
    attestation of that content through it, and only then is the review row appended:
    a failed attestation records no review, and a failed insert after it leaves the
    item due, where a retry finds the attestation in place and appends. A document has
    no attestation, so its review appends the row and writes nothing else. The insert is
    the call's last statement: the item it answers is built before the insert, from
    what the call read and the row it writes, so a review that was recorded never
    answers a failure that a retry would turn into a second row."""
    target = _target(input)
    if target[0] == "namespace":
        raise ValidationError(
            "target_kind: a review is of a memory or a document; the namespace takes none"
        )
    actor = _reviewer_actor()
    await require_fleet()
    org, ns, key = input.org, input.namespace, target[1]
    with own_write_reads():
        rows = await store.target_events(org, ns, *target, 1)
    own = [r for r in rows if r["target_kind"] == target[0]]
    assigned = next((_event_assignment(r) for r in own if r["event"] == "assign"), None)
    unassigned = (
        f"{key} is not under stewardship; a namespace admin assigns a review interval first"
    )
    if assigned is None or assigned.review_every_days == 0:
        raise ValidationError(unassigned)
    live = (await _heads(org, ns, [target], noted=True)).get(target)
    if live is None:
        # A head the caller's label scope hides answers as a target nobody assigned.
        raise ValidationError(unassigned)
    if live.unavailable is not None:
        raise ValidationError(_UNAVAILABLE.format(key=key))
    fallback = _fallback(rows)
    # Read before the writes: the answer needs them, and no read follows the insert.
    standing, counts = await asyncio.gather(
        _standing(org, ns, [assigned.steward, fallback]), _open_marks(org, ns, [target])
    )
    # A document's review stores the revision it read; a memory has none.
    revision = -1
    if target[0] == "document":
        version = _document_version(input, live)
        revision = live.revision
    else:
        version = await _attest_or_revoke(input, target)
    newest = next((to_naive_utc(r["at"]) for r in own if r["event"] == "review"), None)
    review = rules.Review(
        result=input.result,
        sha256=input.if_match_sha256,
        target_version=version,
        actor=actor,
        at=rules.next_at(_now_ms(), newest),
        target_revision=revision,
    )
    # The head the review binds: the content read strongly (`_attest_or_revoke`, or the
    # document's head), at the version that holds it and, for a document, the revision
    # the row stores, so the item answered never reads as rewritten since this review.
    head = rules.Head(content_sha256=review.sha256, version=version, revision=live.revision)
    item = _item(target, assigned, review, head, standing, fallback, naive_utc_now(), counts)
    await store.insert_event(
        store.review_row(
            org,
            ns,
            target,
            at=review.at,
            result=review.result,
            sha256=review.sha256,
            target_version=review.target_version,
            target_revision=review.target_revision,
            actor=review.actor,
        )
    )
    return StewardshipReviewOutput(item=item)


def _reviewer_actor() -> str:
    """The name a review is recorded under, case-folded as a usage label is: a person's
    token, else the single user deciding from the HTTP op transport. Anyone else is
    refused: a review says a person read the text."""
    if person() is not None:
        return label_actor()
    if you := single_user_person():
        return trust.fold_principal(trust.actor_for(you, is_service_account=False))
    raise AuthInsufficientError("A review needs an authenticated person.")


def _document_version(input: StewardshipReviewInput, live: rules.Head) -> int:
    """Check the content the caller read against the document's live head and answer
    the row version that holds it. The head was read where the document's last write
    is, and it is the hash `knowledge.get` served the caller: a document has no
    attestation, so the review writes nothing to it."""
    if live.content_sha256 != input.if_match_sha256:
        raise PreconditionFailedError(
            "the content changed since it was read; read it again and review what it says",
            current_sha256=live.content_sha256,
        )
    return live.version


async def _attest_or_revoke(input: StewardshipReviewInput, target: _Target) -> int:
    """Check the content the caller read against the live head, write the attestation a
    confirm makes or remove the one another result contradicts, and answer the memory
    version that holds the reviewed content. The verify handler checks the hash again
    under its own head fence, so an edit between this read and its write is refused
    there and no review is recorded."""
    import server.memory.store as memory_repo

    _, key, agent = target
    identity = memory_repo.Identity(
        org=input.org, namespace=input.namespace, agent=agent, user_id="-", session_id="-"
    )
    row = await memory_repo.get_by_key(
        identity, key, fresh=True, strong=True, scope=WHOLE_NAMESPACE, include_expired=False
    )
    if row is None:
        raise ValidationError(_UNAVAILABLE.format(key=key))
    sha = current_content_sha256(row)
    if sha != input.if_match_sha256:
        raise PreconditionFailedError(
            "the content changed since it was read; read it again and review what it says",
            # A refusal leaves no audit row, so it carries no hash of a `high` row.
            current_sha256="" if row.sensitivity == "high" else sha,
        )
    repeat = False
    if row.memory_type == "decision" and await decision_review.review_fleet_ready():
        # The review's records, under the decision's review lease; the verify below writes
        # the attestation they project.
        repeat = await decision_review.on_stewardship(
            row, result=input.result, actor=trust.fold_principal(deciding_actor() or "-")
        )
    attested = trust.verification_state(row.verified_by, row.verified_sha256, sha)
    confirm = input.result == "confirmed"
    if not confirm and attested not in ("human", "process"):
        return int(row.version)
    with decision_review.via(repeat=repeat):
        verified = await handle_memory_verify(
            MemoryVerifyInput(
                org=input.org,
                namespace=input.namespace,
                agent=agent,
                memory_key=key,
                revoke=not confirm,
                if_match_sha256=input.if_match_sha256,
            )
        )
    if not verified.found:
        raise ValidationError(_UNAVAILABLE.format(key=key))
    return int(verified.version)
