"""What a decision's review records say: the confirmation every read serves, the
attestation projection `loom.memory.verified_by` holds, and the review actions a caller
may take. Pure: no I/O. The records are
`loom.decision_reviews` rows of one decision (docs/architecture/memory-architecture.md,
"Decision reviews").

Every fold dedups by `review_id` and reads the records in `(at, review_id)` order. A
caller folds `adopted(records, row)`, never the stored records alone, so an attestation
no record explains (made before the table existed, restored, or written by a build
without it) counts as the confirmation it is."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, NamedTuple

from pydantic import BaseModel, Field

from server.erasure.domain.scopes import ERASED
from server.knowledge.domain.removals import PRIVACY_CAUSES
from server.memory.domain import trust
from server.memory.domain.lineage import DISCUSSION_ORIGINS, EXTRACTOR_ACTORS, LineageEdge
from server.memory.domain.protection import AGENT

# Tied to the migration file by
# tests/unit/test_decision_review.py::test_the_gate_names_the_migration_that_creates_the_table.
DECISION_REVIEW_MIGRATION = 251
REVIEW_ACTIONS = ("confirm", "correct", "reject", "withdraw")
# The actions taken only over the content the caller read (`if_match_sha256`).
HASHED_ACTIONS = ("confirm", "correct", "reject")
RECORD_ACTIONS = (*REVIEW_ACTIONS, "cleared", "process_checked", "needs_evidence")
VIAS = ("decision.review", "memory.verify", "stewardship.review", "upgrade")
# The `detail.reason` values decision.review answers; their sentences are
# review_copy.REFUSAL_COPY (by action and reason) and review_copy.ERROR_COPY.
NOT_PARTICIPANT = "not_participant"
NO_PARTICIPANT_EMAILS = "no_participant_emails"
WRITER_REQUIRED = "writer_required"
PERSON_REQUIRED = "person_required"
MARKED_WRONG = "marked_wrong"
NOTHING_TO_WITHDRAW = "nothing_to_withdraw"
ADMIN_REQUIRED = "admin_required"
NOT_A_DECISION = "not_a_decision"
HASH = "hash"
NO_CHANGE = "no_change"
KEY_CHANGE = "key_change"
FIELDS = "fields"
REASON = "reason"
# What memory.reject answers for a decision the extractor mined.
USE_DECISION_REVIEW = "use_decision_review"
# Also what memory.verify and stewardship.review answer for a decision past the record
# limit.
REVIEW_HISTORY_FULL = "review_history_full"
# Not a decision.review answer: the refusal decision.review_queue serves for each action in
# HASHED_ACTIONS on a decision whose sensitivity is high, since the list leaves its content
# hash out. The decision's audited read by id serves the hash and the actions.
SENSITIVE = "sensitive"
# not a setting: the wire contract of decision.review's note
MAX_NOTE_CHARS = 500
# not a setting: the wire contract of a reject's reason
MAX_REASON_CHARS = 500
# The fields a correction may change, the values `ReviewRecord.fields` holds for `correct`.
CORRECTABLE_FIELDS = ("outcome", "reasoning", "alternatives")
# The two `fields` values that are not field names. On a `withdraw`: a namespace admin
# undid another person's reject, or a rejection no record explains.
AS_ADMIN = "as_admin"
# On a `confirm` or a `correct`: an agent made it with a person's token, so it projects an
# attestation marked `verified_via` `agent`. A build that does not know it reads a
# person's own record.
AS_AGENT = "as_agent"
# A mark's `rejection_reason`: the review that made it, never the reason given.
MARKED_WRONG_REASON = "marked wrong in review "
# A person's records, and a process's, by the kind of confirmation they are.
PERSON_ACTIONS = ("confirm", "correct")
# The action of a caller's own standing review as reads serve it (`caller_review`): their
# mark on a rejected decision, else their confirm or correct; '' when none stands.
CallerReview = Literal["", "confirm", "correct", "reject"]
# A decision's standing review by a person, whoever made it: confirmed or corrected at its
# current content, marked wrong, or neither yet.
ReviewOutcome = Literal["correct", "wrong", "pending"]
CALLER_REVIEWS: tuple[CallerReview, ...] = ("confirm", "correct", "reject")
_STANDING_ACTIONS = (*PERSON_ACTIONS, "process_checked")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MS = timedelta(milliseconds=1)


@dataclass(frozen=True, slots=True)
class ReviewRecord:
    review_id: str
    memory_id: str
    action: str
    via: str
    actor: str  # folded, or ERASED
    at: datetime  # aware UTC
    participant: bool
    sha256_before: str
    sha256_after: str
    # correct: the changed fields' names; withdraw: (AS_ADMIN,) or (); a confirm's or a
    # correct's also AS_AGENT
    fields: tuple[str, ...]
    reason: str = ""
    note: str = ""
    withdraws: str = ""


@dataclass(frozen=True, slots=True)
class RowFacts:
    """A decision head as the folds read it; `decision_trust.row_facts` builds it."""

    memory_id: str
    memory_type: str
    status: str
    pinned: bool
    head_actor: str  # folded `actor` of the current version
    current_sha256: str
    extractor_row: bool
    verified_by: str = ""  # the attestation columns as stored (unfolded)
    verified_sha256: str = ""
    verified_at: datetime | None = None
    verified_via: str = ""
    # The head's `updated_at`, aware UTC: every status write stamps it, which
    # `expected_status` compares with the record that asked for the status.
    updated_at: datetime | None = None
    rejection_reason: str = ""  # a mark's names its review (`reject_reason_text`)


# Whether a person stands behind a decision at its current content.
ConfirmationState = Literal["unconfirmed", "confirmed", "corrected"]


class ConfirmedBy(BaseModel):
    actor: str = Field(
        description="Who confirmed: human:<subject> or process:<subject>, case-folded; "
        "<erased> once a user erasure reached them."
    )
    at: datetime = Field(description="When they confirmed, UTC.")
    participant: bool = Field(
        description="True when their verified email was on the item's participant list."
    )


class MarkedWrong(BaseModel):
    actor: str = Field(description="Who marked the decision wrong, case-folded, or <erased>.")
    at: datetime = Field(description="When, UTC.")


class Confirmation(BaseModel):
    state: ConfirmationState = Field(
        default="unconfirmed",
        description="unconfirmed: no person stands behind the decision at its current "
        "content; confirmed: one or more people do; corrected: the current content is a "
        "reviewer's correction they confirmed in the same review.",
    )
    by: list[ConfirmedBy] = Field(
        default_factory=list,
        description="The people who confirmed the current content and have not withdrawn, "
        "newest first, one entry each.",
    )
    process_checked: bool = Field(
        default=False,
        description="A service account checked the current content; not a confirmation.",
    )
    stale_review: bool = Field(
        default=False,
        description="A person confirmed an earlier content of this decision: read it again "
        "and confirm.",
    )
    needs_evidence: bool = Field(
        default=False,
        description="A steward asked for evidence after the newest confirmation.",
    )
    marked_wrong: MarkedWrong | None = Field(
        default=None,
        description="The standing mark that keeps this decision out: who marked it wrong "
        "and when; null when no mark stands.",
    )


class Projection(NamedTuple):
    actor: str  # '' = no attestation
    at: datetime | None
    via: str = ""  # `agent` for a person's that only an agent gave; `verified_via`

    @property
    def persons_own(self) -> bool:
        """A person stands behind it by their own call."""
        return self.actor.startswith(trust.HUMAN_PREFIX) and not self.via


def _order(r: ReviewRecord) -> tuple[datetime, str]:
    return (r.at, r.review_id)


def _ordered(records: Iterable[ReviewRecord]) -> list[ReviewRecord]:
    """`records` once per review_id, in (at, review_id) order."""
    return sorted({r.review_id: r for r in records}.values(), key=_order)


def _second(at: datetime) -> datetime:
    """`at` truncated to the whole second `loom.memory.verified_at` stores."""
    return at.replace(microsecond=0)


def _aware(at: datetime | None) -> datetime | None:
    return None if at is None else at if at.tzinfo else at.replace(tzinfo=UTC)


def next_second(now: datetime, newest: datetime) -> datetime:
    """The whole second a repeat's `verified_at` takes: `now`'s, or the first whole second
    after `newest` when `now`'s does not pass it, so the attestation is newer than every
    record (what clears an out-of-date mark) at the precision the column stores."""
    at = _second(_aware(now) or now)
    newest = _aware(newest) or newest
    return at if at > newest else _second(newest) + timedelta(seconds=1)


def next_at(now: datetime, newest: datetime | None) -> datetime:
    """`now` to the millisecond, or `newest` + 1 ms when the clock has not passed it: a
    decision's records are strictly ordered by time."""
    at = _aware(now) or now
    at = at.replace(microsecond=at.microsecond // 1000 * 1000)
    newest = _aware(newest)
    return newest + _MS if newest is not None and at <= newest else at


def _undoes(w: ReviewRecord, target: ReviewRecord) -> bool:
    """The withdraw `w` undoes `target`: its own actor's record, or any reject when a
    namespace admin withdrew it (`AS_ADMIN`; roles are not judged again at read)."""
    return target.actor == w.actor or (target.action == "reject" and AS_ADMIN in w.fields)


def _withdrawn(records: Sequence[ReviewRecord]) -> set[str]:
    """The review_ids a withdraw undid (`_undoes`): the record it names and, for a person's
    confirmation, the earlier ones agents made for them of the same content, so that one
    withdraw leaves nothing of theirs standing there. Another person's withdraw of a record
    undoes nothing."""
    by_id = {r.review_id: r for r in records}
    out: set[str] = set()
    for w in records:
        target = by_id.get(w.withdraws) if w.action == "withdraw" else None
        if target is None or not _undoes(w, target):
            continue
        out.add(target.review_id)
        if target.action in PERSON_ACTIONS:
            out.update(
                r.review_id
                for r in records
                if AS_AGENT in r.fields
                and r.actor == target.actor
                and r.sha256_after == target.sha256_after
                and r.at < w.at
            )
    return out


def live_reviews(records: Sequence[ReviewRecord]) -> list[ReviewRecord]:
    """The standing confirm, correct and process_checked records, oldest first: not
    withdrawn, and not cleared by a later `cleared` of the content they confirmed."""
    ordered = _ordered(records)
    withdrawn = _withdrawn(ordered)
    clears = [c for c in ordered if c.action == "cleared"]
    return [
        r
        for r in ordered
        if r.action in _STANDING_ACTIONS
        and r.review_id not in withdrawn
        and not any(c.at > r.at and c.sha256_before == r.sha256_after for c in clears)
    ]


def kind_of(actor: str) -> tuple[str, ...]:
    """The standing actions that confirm for `actor`: a process's check, a person's
    confirm or correct."""
    return ("process_checked",) if actor.startswith(trust.PROCESS_PREFIX) else PERSON_ACTIONS


def upgrade_review_id(
    memory_id: str, verified_sha256: str, actor: str, verified_at: datetime | None
) -> str:
    """The id of the upgrade record of an attestation: stable for its stored columns,
    distinct for a second attestation by one actor at one content after the first's
    record was withdrawn. `actor` is the attestation's folded actor."""
    at = _aware(verified_at)
    seconds = int(at.timestamp()) if at is not None else 0
    name = f"loom-review-upgrade:{memory_id}:{verified_sha256}:{actor}:{seconds}"
    return uuid.uuid5(uuid.NAMESPACE_URL, name).hex


def adopted(records: Sequence[ReviewRecord], row: RowFacts) -> list[ReviewRecord]:
    """`records`, in order, plus one unstored upgrade record for an attestation no record
    explains: the row's attestation binds its current content, and (a) there are no
    records, or (b) it is strictly newer than every record's second and its actor has no
    standing record of its kind at the current content. Only a build without decision
    reviews writes (b); this build's attestations carry a projection's time or a standing
    actor's repeat. A projected `<erased>` actor (`human:<erased>`) is the records'
    `<erased>`, as a user erasure writes it in `verified_by`. An erasure completed by a
    build that did not rewrite `verified_by` scrubbed the records but left the person's
    name there until `loom erasure-re-verify --completed-since` with `--resume`
    rewrites it, so a repeat of theirs from before the erasure is adopted beside their
    `<erased>` record: it reads as a rollback build's attestation does, which must be
    folded. Callers find the upgrade record as the one not in `records`."""
    ordered = _ordered(records)
    if not trust.attests(row.verified_by, row.verified_sha256, row.current_sha256):
        return ordered
    actor = trust.fold_principal(row.verified_by)
    recorded = _recorded(actor)
    verified_at = _aware(row.verified_at)
    if ordered:
        newest = max(_second(r.at) for r in ordered)
        if verified_at is None or verified_at <= newest:
            return ordered
        if _standing(ordered, recorded, kind_of(actor), row.current_sha256):
            return ordered
    process = actor.startswith(trust.PROCESS_PREFIX)
    record = ReviewRecord(
        review_id=upgrade_review_id(row.memory_id, row.verified_sha256, actor, verified_at),
        memory_id=row.memory_id,
        action="process_checked" if process else "confirm",
        via="upgrade",
        actor=recorded,
        at=verified_at or _EPOCH,
        participant=False,
        sha256_before=row.current_sha256,
        sha256_after=row.current_sha256,
        fields=(AS_AGENT,) if row.verified_via == AGENT and not process else (),
    )
    return _ordered([*ordered, record])


def newest_per_actor(records: Sequence[ReviewRecord]) -> list[ReviewRecord]:
    """One record per actor, its newest, newest first."""
    newest: dict[str, ReviewRecord] = {}
    for r in sorted(records, key=_order):
        newest[r.actor] = r
    return sorted(newest.values(), key=_order, reverse=True)


def standing_reject(records: Sequence[ReviewRecord]) -> ReviewRecord | None:
    """The newest `reject` not withdrawn by its actor or by an admin, any actor's."""
    ordered = _ordered(records)
    withdrawn = _withdrawn(ordered)
    rejects = [r for r in ordered if r.action == "reject" and r.review_id not in withdrawn]
    return rejects[-1] if rejects else None


def own_reject(records: Sequence[ReviewRecord], caller: str) -> ReviewRecord | None:
    """`standing_reject(records)` when `caller` made it, else None."""
    standing = standing_reject(records)
    return standing if standing is not None and standing.actor == caller else None


def _reopens(w: ReviewRecord, by_id: Mapping[str, ReviewRecord]) -> bool:
    if w.action != "withdraw":
        return False
    target = by_id.get(w.withdraws)
    if target is None:
        return not w.withdraws and AS_ADMIN in w.fields
    return target.action == "reject" and _undoes(w, target)


def reopens(w: ReviewRecord, records: Sequence[ReviewRecord]) -> bool:
    """The withdraw `w` undoes a reject among `records`, or is a namespace admin's reopen
    of a rejection no record explains."""
    return _reopens(w, {r.review_id: r for r in records})


def deciding_record(records: Sequence[ReviewRecord]) -> ReviewRecord | None:
    """The record that decides the decision's status: the newest `reject`, or withdraw that
    undoes one or reopens as admin; None without one."""
    ordered = _ordered(records)
    by_id = {r.review_id: r for r in ordered}
    return next((r for r in reversed(ordered) if r.action == "reject" or _reopens(r, by_id)), None)


def reject_reason_text(review_id: str) -> str:
    """The `rejection_reason` a mark writes: the review that made it, never its reason,
    which only the record keeps (writers alone read it, and an erasure scrubs it)."""
    return MARKED_WRONG_REASON + review_id


_EXTRACTOR_HEADS = frozenset(trust.fold_principal(a) for a in EXTRACTOR_ACTORS)


def expected_status(records: Sequence[ReviewRecord], row: RowFacts) -> str | None:
    """The status the records ask of the row, decided by `deciding_record`:
    - a standing reject asks `rejected` when the head was written before its second and
      holds the content it marked; or, on an extractor row whose head the extractor wrote,
      whatever the head's time or content: a person's mark beats a later re-mine;
    - a withdraw asks `active` when the head was written before its second, or in that
      second by the status write of the mark it undid (the head's `rejection_reason`
      names that mark): `updated_at` keeps whole seconds, and a reopen whose own write
      failed in the mark's second is still finished by its retry or the leg;
    - else None: a write after the record, or in its second, wins (a person's Revise,
      another path's Contract)."""
    deciding = deciding_record(records)
    if deciding is None:
        return None
    updated = _aware(row.updated_at)
    written = _second(updated) if updated is not None else None
    at = _second(deciding.at)
    older = written is not None and written < at
    standing = standing_reject(records)
    if deciding.action == "reject":
        if standing is None:
            return None
        if row.extractor_row and row.head_actor in _EXTRACTOR_HEADS:
            return "rejected"
        return "rejected" if older and standing.sha256_before == row.current_sha256 else None
    if standing is not None:
        return None
    undone = (
        written == at
        and bool(deciding.withdraws)
        and row.rejection_reason == reject_reason_text(deciding.withdraws)
    )
    return "active" if older or undone else None


def kept_by_another(row: RowFacts, records: Sequence[ReviewRecord], caller: str) -> bool:
    """Another person stands behind the decision: they confirmed its current content, wrote
    its current version, or it is pinned (`pinned_by` names no person, so any pin counts)."""
    if row.pinned:
        return True
    if row.head_actor.startswith(trust.HUMAN_PREFIX) and row.head_actor != caller:
        return True
    return any(
        r.actor != caller and r.action in PERSON_ACTIONS and r.sha256_after == row.current_sha256
        for r in live_reviews(records)
    )


def edge_moves(
    row: RowFacts, standing: ReviewRecord | None, edges: Sequence[LineageEdge]
) -> tuple[str, list[LineageEdge]]:
    """The edge writes the records ask for, as (target state, edges to rewrite): a rejected
    row with a standing reject moves its live and kept edges to refused; an active row
    with no standing reject moves its refused edges to live; ("", []) otherwise. Only the
    row's own edges move, never an earlier incarnation's, and retired and deleted edges
    never do. Nor does an edge whose cause is in PRIVACY_CAUSES: that cause is the
    cascade's only handoff for an erasure and for a kept edge whose removal record aged
    out, an edge write sets exactly the cause it is given, and the cascade purges such a
    decision whatever its review says."""
    sources: tuple[str, ...]
    if row.status == "rejected" and standing is not None:
        target, sources = "refused", ("live", "kept")
    elif row.status == "active" and standing is None:
        target, sources = "live", ("refused",)
    else:
        return "", []
    moved = [
        e
        for e in edges
        if e.memory_id == row.memory_id and e.state in sources and e.cause not in PRIVACY_CAUSES
    ]
    return (target, moved) if moved else ("", [])


def derive_confirmation(
    records: Sequence[ReviewRecord], *, current_sha256: str, head_actor: str
) -> Confirmation:
    """What the records say of the decision at `current_sha256`, whose current version
    `head_actor` wrote."""
    live = live_reviews(records)
    people = [r for r in live if r.action in PERSON_ACTIONS]
    current = [r for r in people if r.sha256_after == current_sha256]
    by = newest_per_actor(current)
    corrected = any(r.action == "correct" and r.actor == head_actor for r in current)
    state: ConfirmationState = "corrected" if corrected else "confirmed" if by else "unconfirmed"
    # A steward's request stands until a person confirms or corrects after it.
    marks = [r for r in _ordered(records) if r.action == "needs_evidence"] + people
    newest_mark = max(marks, key=_order, default=None)
    mark = standing_reject(records)
    return Confirmation(
        state=state,
        by=[ConfirmedBy(actor=r.actor, at=r.at, participant=r.participant) for r in by],
        process_checked=any(
            r.action == "process_checked" and r.sha256_after == current_sha256 for r in live
        ),
        stale_review=state == "unconfirmed"
        and any(r.sha256_after != current_sha256 for r in people),
        needs_evidence=newest_mark is not None and newest_mark.action == "needs_evidence",
        marked_wrong=MarkedWrong(actor=mark.actor, at=mark.at) if mark else None,
    )


def unconfirmed_kind(origin: str, state: str) -> str:
    """The origin of a decision mined from a discussion that no person stands behind at its
    current content (`state` unconfirmed): what an agent reads as a lead to check. ''
    for any other decision."""
    return origin if origin in DISCUSSION_ORIGINS and state == "unconfirmed" else ""


def _named(actor: str, process: bool) -> str:
    """An actor as `verified_by` holds it: an erased one keeps its kind."""
    if actor != ERASED:
        return actor
    return (trust.PROCESS_PREFIX if process else trust.HUMAN_PREFIX) + ERASED


_ERASED_NAMES = frozenset(_named(ERASED, process) for process in (False, True))


def _recorded(actor: str) -> str:
    """A folded `verified_by` as records hold its actor: `_named` undone."""
    return ERASED if actor in _ERASED_NAMES else actor


def projection(
    records: Sequence[ReviewRecord], *, current_sha256: str, head_actor: str
) -> Projection:
    """The attestation the records project onto `loom.memory.verified_by`: the earliest
    standing person confirmation by someone other than `head_actor`, else the head
    actor's own, else the earliest standing process check; `at` is the newest standing
    record of the projected kind. Every reader of `verified_by` asks whether another
    person stands behind the row, so the writer comes last. Confirmations people made
    themselves come before the ones agents made for them (`AS_AGENT`), which project
    `via` `agent`."""
    live = [r for r in live_reviews(records) if r.sha256_after == current_sha256]
    people = [r for r in live if r.action in PERSON_ACTIONS]
    if people:
        own = _own_calls(people)
        kind = own or people
        chosen = next((r for r in kind if r.actor != head_actor), kind[0])
        return Projection(
            _named(chosen.actor, False), max(r.at for r in kind), "" if own else AGENT
        )
    checks = [r for r in live if r.action == "process_checked"]
    if not checks:
        return Projection("", None)
    return Projection(_named(checks[0].actor, True), max(r.at for r in checks))


def _own_calls(records: Sequence[ReviewRecord]) -> list[ReviewRecord]:
    """The records their actors made themselves, and no agent for them."""
    return [r for r in records if AS_AGENT not in r.fields]


def repeat_of(
    records: Sequence[ReviewRecord], *, actor: str, current_sha256: str, mark: str
) -> ReviewRecord | None:
    """`actor`'s newest standing record of its kind at the current content: its confirm
    or correct for a person, its process check for a process; None when it has none. A
    new confirmation by that actor writes no record, but for a person's own call (`mark`
    '', `provenance.hold_mark`) over records agents alone made for them."""
    standing = _standing(records, actor, kind_of(actor), current_sha256)
    if not mark:
        standing = _own_calls(standing)
    return standing[-1] if standing else None


def _standing(
    records: Sequence[ReviewRecord], actor: str, kinds: Sequence[str], current_sha256: str
) -> list[ReviewRecord]:
    """`actor`'s standing records of `kinds` at the current content, oldest first."""
    return [
        r
        for r in live_reviews(records)
        if r.actor == actor and r.action in kinds and r.sha256_after == current_sha256
    ]


def stands_at(records: Sequence[ReviewRecord], current_sha256: str) -> bool:
    """A confirmation or a process check stands at the current content: what a revoke,
    or a steward's correction request, clears."""
    return any(r.sha256_after == current_sha256 for r in live_reviews(records))


def attestation_agrees(row: RowFacts, records: Sequence[ReviewRecord], proj: Projection) -> bool:
    """The stored attestation says what `proj` says: both attest or neither, and when both,
    the same folded actor, by the same `via`, with `verified_at` at the projection's
    second or newer than every record (a standing actor's repeat). A person's own
    attestation is compared with people's own confirmations of the current content and the
    withdraws of them: no record an agent or a service account adds later takes back the
    time of a person's repeat, nor does the withdraw of a confirmation of other content,
    whose actor had nothing to repeat here. The withdraw of one of the current content
    does, since the columns do not say whose repeat it was."""
    stored = trust.attests(row.verified_by, row.verified_sha256, row.current_sha256)
    if stored != bool(proj.actor):
        return False
    if not stored:
        return True
    if (trust.fold_principal(row.verified_by), row.verified_via) != (proj.actor, proj.via):
        return False
    at = _aware(row.verified_at)
    if at is None or proj.at is None:
        return False
    if at == _second(proj.at):
        return True
    kind = _ordered(records)
    if proj.persons_own:
        own = {
            r.review_id
            for r in _own_calls(kind)
            if r.action in PERSON_ACTIONS and r.sha256_after == row.current_sha256
        }
        kind = [r for r in kind if r.review_id in own or r.withdraws in own]
    return bool(kind) and at > max(_second(r.at) for r in kind)


def own_standing(records: Sequence[ReviewRecord], caller: str) -> ReviewRecord | None:
    """`caller`'s newest standing confirm or correct, at any content."""
    mine = [r for r in live_reviews(records) if r.actor == caller and r.action in PERSON_ACTIONS]
    return mine[-1] if mine else None


def allowed_actions(
    *,
    can_write: bool,
    is_admin: bool,
    caller: str,
    caller_participant: bool,
    item_has_emails: bool,
    origin: str,
    row: RowFacts,
    records: Sequence[ReviewRecord],
) -> tuple[list[str], dict[str, str]]:
    """The review actions `caller` (the folded deciding actor, '' for none) may take on
    the decision, in REVIEW_ACTIONS order, and the reason each action shown refused is
    refused. An action in neither is not offered: a person whose own confirmation stands at
    the current content withdraws it instead. `records` are the adopted records. A writer
    of the namespace confirms, edits and marks wrong any decision; a person whose verified
    email is on a meeting's or chat's recorded participant list confirms with read access;
    marking wrong a decision another person stands behind needs a namespace admin. Only a
    person withdraws, their own confirmation or mark; a namespace admin also reopens a
    decision another person marked wrong, or one no record says who rejected."""
    if row.memory_type != "decision":
        return [], {}
    if not caller:
        return [], dict.fromkeys(REVIEW_ACTIONS, PERSON_REQUIRED)
    person = caller.startswith(trust.HUMAN_PREFIX)
    actions: list[str] = []
    refused: dict[str, str] = {}
    if row.status == "rejected":
        standing = standing_reject(records)
        if not person:
            refused["withdraw"] = PERSON_REQUIRED
        elif (standing is not None and standing.actor == caller) or is_admin:
            actions.append("withdraw")  # reopen: their own mark, or as a namespace admin
        return actions, refused  # nothing else on a rejected decision
    mine = own_standing(records, caller)
    discussion = person and origin in DISCUSSION_ORIGINS
    if _own_calls(_standing(records, caller, PERSON_ACTIONS, row.current_sha256)):
        pass  # already confirmed at this content, by the caller themselves
    elif can_write or (discussion and caller_participant):
        actions.append("confirm")
    elif not discussion:
        refused["confirm"] = WRITER_REQUIRED
    else:
        refused["confirm"] = NOT_PARTICIPANT if item_has_emails else NO_PARTICIPANT_EMAILS
    for action in ("correct", "reject"):
        if not person:
            refused[action] = PERSON_REQUIRED
        elif not can_write:
            refused[action] = WRITER_REQUIRED
        elif action == "reject" and not is_admin and kept_by_another(row, records, caller):
            refused[action] = ADMIN_REQUIRED
        else:
            actions.append(action)
    if not person:
        refused["withdraw"] = PERSON_REQUIRED
    elif mine is not None:
        actions.append("withdraw")
    return actions, refused


__all__ = [
    "ADMIN_REQUIRED",
    "AS_ADMIN",
    "AS_AGENT",
    "CALLER_REVIEWS",
    "CORRECTABLE_FIELDS",
    "DECISION_REVIEW_MIGRATION",
    "FIELDS",
    "HASH",
    "HASHED_ACTIONS",
    "KEY_CHANGE",
    "MARKED_WRONG",
    "MARKED_WRONG_REASON",
    "MAX_NOTE_CHARS",
    "MAX_REASON_CHARS",
    "NOTHING_TO_WITHDRAW",
    "NO_CHANGE",
    "NOT_A_DECISION",
    "NOT_PARTICIPANT",
    "NO_PARTICIPANT_EMAILS",
    "PERSON_REQUIRED",
    "REASON",
    "RECORD_ACTIONS",
    "REVIEW_ACTIONS",
    "REVIEW_HISTORY_FULL",
    "SENSITIVE",
    "USE_DECISION_REVIEW",
    "WRITER_REQUIRED",
    "CallerReview",
    "Confirmation",
    "ConfirmedBy",
    "MarkedWrong",
    "Projection",
    "ReviewOutcome",
    "ReviewRecord",
    "RowFacts",
    "adopted",
    "allowed_actions",
    "attestation_agrees",
    "deciding_record",
    "derive_confirmation",
    "edge_moves",
    "expected_status",
    "kept_by_another",
    "kind_of",
    "live_reviews",
    "newest_per_actor",
    "next_at",
    "own_reject",
    "own_standing",
    "projection",
    "reject_reason_text",
    "reopens",
    "repeat_of",
    "standing_reject",
    "stands_at",
    "unconfirmed_kind",
    "upgrade_review_id",
]
