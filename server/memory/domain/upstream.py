"""The upstream rule: whether the claims a row rests on changed after the row last stood
behind them.

An edge `from_key → to_key` whose relation is `depends_on` or `derived_from`, other than a
run reflection's (`counted`), makes every live row at `from_key` a dependent of the rows
at `to_key`. A dependent's note on an edge compares the upstream key's claims at the
reference time `T` with its claims now, row by row (`changes`). `T` is the latest of the
edge's write, the first write of the dependent's current claim and the dependent's
current attestation (`reference_time`), so re-writing the edge, revising the row or
verifying it settles the note.

A note also says when an upstream row is refuted or set aside (`state_changes`): its newest
run of versions holding that state started after the dependent's state reference time
(`state_reference`). The order of edge and state does not matter, so another person's edge
to a row refuted before it was declared raises the note; an edge the dependent's own writer
declared does not, nor do a row's state changes before the dependent's claim, attestation
or own state run began, each counted only from the edge's declaration on. Setting the
dependent aside, or its refutation, starts its own state run, which settles its notes of
both kinds. A dependent set aside for its premise, the upstream's key as its note, hears
when that upstream's refuted or set-aside run ends after `T` (`reinstated_changes`), which
its set-aside moved; re-affirming the edge settles it, and the row stays set aside.

Every claim time is an event time (`event_times`): the running maximum, over a row's
versions in version order, of the version stamp's time, `invalid_at`, `tombstoned_at` and
`redacted_at`. A status change copies the old version forward with its `updated_at`, and a
judged supersede is stamped one above the version it retires, so neither dates a
departure; the stamp, the retirement time, the delete time and the redaction time do. A
`memory.amend` correction never held the key at a record time, so it is set aside before
anything else; an upstream correction stamped after `T` still reads `revised`. A state run
is dated by its first version's stamp: `memory.redact` stamps `redacted_at` on an older
version in place, which would move every later event time. A memory judged against a decision
it declared no edge to (`still_changed`) leaves `redacted_at` out for that reason.

A claim is a row's content (its hash, then the whitespace-collapsed decoded value) and
whether it is live (`live`). A redaction or an anonymize marker is no new claim. On a
dependent decision the realized-outcome clause is left out (`decision_statement.
premise_text`), so recording an outcome neither moves `T` nor settles a note.

The delta reads of a namespace's decision keys (the keys whose versions changed, and those
whose live rows lapsed, since a cursor) take their cursor and answer types from here, and
`merge_change_reads` joins their rows and records statements on one frontier.

Pure: no I/O. The store builds `Version` values; the caller reads the text of the
versions `SameClaims` asks for, only where two hashes differ.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Final, Literal, NamedTuple, cast

from server.core.datetimes import end_of_second
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_statement import collapse_ws, premise_text
from server.memory.domain.expire_reasons import is_anonymized
from server.memory.domain.record_kinds import WRITER, Pursuit, SetAsideReason
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.domain.trust import CONFIRMED_STATES, subject_of, verification_state

WATCHED: Final = frozenset({"depends_on", "derived_from"})
ChangeKind = Literal[
    "revised", "superseded", "retired", "expired", "refuted", "set_aside", "reinstated"
]
# The most source rows a moved row's history is followed through.
LINEAGE_HOPS: Final = 5

EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class Edge:
    """One `loom.operator_edges` row. `written_at` is its `created_at`, in whole seconds;
    `declared` is when the edge was first declared, to the microsecond, and None for an
    edge written without one (by an older build)."""

    from_key: str
    to_key: str
    relation: str
    written_at: datetime
    author: str = ""
    run_id: str = "-"
    tombstoned: bool = False
    declared: datetime | None = None


@dataclass(frozen=True, slots=True)
class Version:
    """One version of a row as the history holds it. `stamped_at` is the version stamp's
    time (`rows.version_time`); `at` its event time, set by `event_times`. `held`: a
    person holds the row (pinned, locked or verified by a human). `moved_from` names the
    source row `(memory_id, memory_key)` of a moved row's marker; `correction` is a
    `memory.amend` correction, and `event` an event distilled from a run
    (`memory_stage.is_distilled_event`). `state` and `state_cause` are the version's kind state
    (`record_kinds.state_value`: refuted, set_aside or '') and its cause (`cause_value`),
    '' unless a read filled them (`upstream_reads.version_states`)."""

    memory_key: str
    memory_id: str
    agent: str
    user_id: str
    session_id: str
    version: int
    stamped_at: datetime
    status: str = "active"
    content_sha256: str = ""
    actor: str = ""
    memory_type: str = ""
    tombstoned_at: datetime | None = None
    invalid_at: datetime | None = None
    expires_at: datetime | None = None
    valid_to: datetime | None = None
    on_expire: str = ""
    superseded_by: str = ""
    duplicate_of: str = ""
    verified_by: str = ""
    verified_at: datetime | None = None
    verified_sha256: str = ""
    confirmed_at: datetime | None = None
    redacted_at: datetime | None = None
    redaction_reason: str = ""
    moved_from: tuple[str, str] | None = None
    correction: bool = False
    event: bool = False
    held: bool = False
    pinned: bool = False
    at: datetime = EPOCH
    state: Pursuit = ""
    state_cause: str = ""

    @property
    def identity(self) -> tuple[str, str, str, str]:
        """The row's identity and key: `(agent, user_id, session_id, memory_key)`."""
        return (self.agent, self.user_id, self.session_id, self.memory_key)


class VersionState(NamedTuple):
    """A version's kind state and cause, as `Version.state` and `state_cause` hold them."""

    state: Pursuit
    cause: str


class Successor(NamedTuple):
    """The live row that replaced a superseded or retired upstream row, and the hash of its
    text."""

    memory_key: str
    memory_id: str
    agent: str
    user_id: str
    session_id: str
    content_sha256: str


@dataclass(frozen=True, slots=True)
class Cause:
    """What made an upstream row refuted (an experiment's evidence, or its writer) or set
    it aside (a reason and a note)."""

    kind: Literal["experiment", "writer", "set_aside"]
    experiment_key: str = ""
    reason: SetAsideReason | None = None
    note: str = ""


@dataclass(frozen=True, slots=True)
class Change:
    """One changed upstream row on one edge. `row` is the row's newest version, `then` the
    version the dependent stood behind (None for a row that was not live then).
    `changed_by` is null for `retired` and `expired`, and for `superseded` until the
    successor is read. A `refuted` or `set_aside` change names its `cause` and its own
    reference time `since` (`state_reference`); None takes the note's."""

    edge: Edge
    row: Version
    kind: ChangeKind
    changed_at: datetime
    changed_by: str | None
    then: Version | None
    successor_id: str = ""
    successor: Successor | None = None
    cause: Cause | None = None
    since: datetime | None = None


@dataclass(frozen=True, slots=True)
class Note:
    """A dependent row's note on one edge: its reference time and the changes after it."""

    dependent: Version
    edge: Edge
    since: datetime
    changes: tuple[Change, ...]


class KeepArgs(NamedTuple):
    """The arguments of the `memory.link` re-affirm that keeps a row resting on its
    upstream, in the row's namespace."""

    namespace: str
    from_key: str
    to_key: str
    relation: str
    successor_key: str | None


def keep_args(namespace: str, note: Note) -> KeepArgs:
    """The re-affirm that settles `note`'s edge: moved to the successor of the newest of
    its changed rows that was replaced at another key, if any was."""
    moved = [
        c.successor
        for c in sorted(note.changes, key=lambda c: c.changed_at, reverse=True)
        if c.successor is not None and c.successor.memory_key != note.edge.to_key
    ]
    edge = note.edge
    successor = moved[0].memory_key if moved else None
    return KeepArgs(namespace, edge.from_key, edge.to_key, edge.relation, successor)


def watches_upstream(relation: str, from_key: str, run_id: str) -> bool:
    """An edge of `relation` from `from_key`, written under `run_id`, raises notes: a
    watched relation, and not the reflection `run.complete` writes for its run."""
    return relation in WATCHED and from_key != f"reflection:{run_id}"


def counted(edge: Edge) -> bool:
    """A live edge that raises notes."""
    return not edge.tombstoned and watches_upstream(edge.relation, edge.from_key, edge.run_id)


def event_times(
    versions: Sequence[Version], *, redactions: bool = True
) -> tuple[list[Version], list[Version]]:
    """The states of `versions` (any rows, any order), each with its event time, in version
    order per row; and the `memory.amend` corrections. A correction and the stamp between
    it and the head's copy two above it never held the key, so neither is a state. Without
    `redactions` no `redacted_at` counts as a time: for when a text was written, whatever
    was redacted before it since."""
    by_id: dict[str, list[Version]] = {}
    for v in sorted(versions, key=lambda v: v.version):
        by_id.setdefault(v.memory_id, []).append(v)
    states: list[Version] = []
    corrections: list[Version] = []
    for rows in by_id.values():
        between = {v.version + 1 for v in rows if v.correction}
        at = EPOCH
        for v in rows:
            if v.correction:
                corrections.append(v)
                continue
            if v.version in between:
                continue
            stamps = [v.stamped_at, v.invalid_at, v.tombstoned_at]
            if redactions:
                stamps.append(v.redacted_at)
            at = max(at, *(s for s in stamps if s is not None))
            states.append(replace(v, at=at))
    return states, corrections


def standing(v: Version) -> bool:
    """Not deleted, and of a status a read serves."""
    return v.tombstoned_at is None and v.status in SERVED_STATUSES


def _ends(v: Version) -> list[datetime]:
    """The times the version stops being served: its expiry (unless the sweep demotes it,
    which serves the same text again) and its stated end."""
    ends = [v.valid_to] if v.valid_to is not None else []
    if v.expires_at is not None and v.on_expire != "demote":
        ends.append(v.expires_at)
    return ends


def live(v: Version | None, at: datetime) -> bool:
    """A read at `at` serves the version: standing, and neither expired nor ended."""
    return v is not None and standing(v) and all(at < end for end in _ends(v))


def anonymized(v: Version) -> bool:
    """The expiry sweep's anonymize marker: a shell, not a claim."""
    return is_anonymized(v.content_sha256, v.redaction_reason)


def alive(v: Version | None, at: datetime) -> bool:
    """The version holds a claim a read at `at` serves."""
    return v is not None and live(v, at) and not anonymized(v)


def claim_text(value: str) -> str:
    """The text a stored value holds: a string decoded, any other JSON with sorted keys,
    and text that is no JSON, or nests deeper than the parser reads, as it is."""
    try:
        decoded = json.loads(value)
        return decoded if isinstance(decoded, str) else json.dumps(decoded, sort_keys=True)
    except (ValueError, RecursionError):
        return value


def norm(value: str, memory_type: str, *, dependent: bool) -> str:
    """A stored value as the rule compares it: decoded, on a dependent decision without its
    realized outcome, each run of whitespace one space."""
    text = claim_text(value)
    if dependent and memory_type == SCHEMA_NAME:
        text = premise_text(text)
    return collapse_ws(text)


VersionRef = tuple[tuple[str, str, str, str], int]


def version_ref(v: Version) -> VersionRef:
    """The identity, key and version that address one stored version."""
    return (v.identity, v.version)


@dataclass
class SameClaims:
    """Whether two versions hold one claim: equal hashes; or either redacted (a privacy
    action, not a change of claim); else equal `norm` texts. `texts` holds the stored values
    read so far; a comparison that needs one not read answers False and lists the version
    in `missing`, for the caller to read and compare again."""

    texts: dict[VersionRef, str] = field(default_factory=dict)
    missing: set[VersionRef] = field(default_factory=set)

    def __call__(self, a: Version, b: Version, *, dependent: bool = False) -> bool:
        if a.content_sha256 == b.content_sha256:
            return True
        if (a.redacted_at is not None and not anonymized(a)) or (
            b.redacted_at is not None and not anonymized(b)
        ):
            return True
        ta, tb = self.texts.get(version_ref(a)), self.texts.get(version_ref(b))
        if ta is None or tb is None:
            self.missing.update(version_ref(v) for v, t in ((a, ta), (b, tb)) if t is None)
            return False
        return norm(ta, a.memory_type, dependent=dependent) == norm(
            tb, b.memory_type, dependent=dependent
        )


def lineage(
    states: Sequence[Version], by_key: Mapping[str, Mapping[str, Sequence[Version]]]
) -> list[Version]:
    """A row's states with a moved row's history in front: from its first version carrying
    a move marker on, prefixed with the source row's states dated before that version
    (read at the source's key in `by_key`, by key then memory id), up to `LINEAGE_HOPS`
    sources. Versions before the marker belong to an ended earlier life of the key."""
    out = list(states)
    for _ in range(LINEAGE_HOPS):
        marked = next((i for i, v in enumerate(out) if v.moved_from), None)
        if marked is None:
            break
        mark = out[marked]
        source_id, source_key = mark.moved_from or ("", "")
        before = [
            v
            for v in by_key.get(source_key, {}).get(source_id, ())
            if v.stamped_at < mark.stamped_at
        ]
        out = before + [replace(mark, moved_from=None), *out[marked + 1 :]]
    return out


def moved_out(states: Sequence[Version]) -> str:
    """The id of the row a departed row names in `duplicate_of`, where a move retired it
    for the row it wrote, or a dedup for a canonical; "" for a row still standing."""
    head = states[-1]
    return "" if standing(head) else head.duplicate_of


def rows_at(
    key: str, by_key: Mapping[str, Mapping[str, Sequence[Version]]]
) -> dict[str, list[Version]]:
    """The rows an edge into `key` rests on, by memory id, each with its history across
    moves (`lineage`): every row at `key`, a row moved out of the key standing as the row
    the move wrote, under its new key, through up to `LINEAGE_HOPS` moves. A move is a
    departed row's `duplicate_of` naming a row whose marker names it back; a dedup's is
    not, and reads as the row leaving."""
    by_id = {mid: states for rows in by_key.values() for mid, states in rows.items()}
    out: dict[str, list[Version]] = {}
    for states in by_key.get(key, {}).values():
        row = states
        for _ in range(LINEAGE_HOPS):
            dest = by_id.get(moved_out(row), ())
            if not any(v.moved_from == (row[-1].memory_id, row[-1].memory_key) for v in dest):
                break
            row = dest
        out[row[-1].memory_id] = lineage(row, by_key)
    return out


def content_run(
    states: Sequence[Version], same: SameClaims, *, dependent: bool, cut: bool = False
) -> list[Version] | None:
    """The newest state and, newest first, the states before it that hold the same claim
    without a break: a tags-only, whitespace-only or (on a dependent decision)
    outcome-only version continues the run. None when the run reaches the oldest state
    and the list was `cut`: an older version may hold the same claim."""
    if not states:
        return None
    head = states[-1]
    run = [head]
    for v in reversed(states[:-1]):
        if not standing(v) or not same(v, head, dependent=dependent):
            return run
        run.append(v)
    return None if cut else run


def state_run_start(states: Sequence[Version], *, cut: bool = False) -> Version | None:
    """The first of the newest states (in version order) that hold the head's kind state
    without a break: when, and by whom, the row was refuted or set aside. None when the
    head holds none, and when the run reaches the oldest state and the list was `cut`: an
    older version may hold the same state."""
    if not states or not states[-1].state:
        return None
    start = states[-1]
    for v in reversed(states[:-1]):
        if v.state != start.state:
            return start
        start = v
    return None if cut else start


def _attested(run: Sequence[Version]) -> datetime:
    """The end of the second somebody last said the dependent is still true in: its
    confirmation, or its current attestation when that is a confirmed one, over any version
    of its current claim (`run`, newest first); across a move, the source row's. EPOCH with
    none."""
    head = run[0]
    source = next((v for v in run if v.memory_id != head.memory_id), None)
    hashes = {v.content_sha256 for v in run}
    attested = EPOCH
    for v in (head, source):
        if v is None:
            continue
        if v.confirmed_at is not None:
            attested = max(attested, end_of_second(v.confirmed_at))
        if v.verified_at is not None and any(
            verification_state(v.verified_by, v.verified_sha256, h) in CONFIRMED_STATES
            for h in hashes
        ):
            attested = max(attested, end_of_second(v.verified_at))
    return attested


def stood_since(run: Sequence[Version], own_start: datetime = EPOCH) -> datetime:
    """When a row last stood behind what it says: the latest of the first write of its
    current claim (`run`, newest first), its current attestation (at the end of its second)
    and `own_start`, the start of its own state run (set aside or refuted; EPOCH with
    none)."""
    return max(run[-1].at, _attested(run), own_start)


def reference_time(edge: Edge, run: Sequence[Version], own_start: datetime = EPOCH) -> datetime:
    """`T`: the latest of the edge's write, at the end of its second, and the time the
    dependent last stood behind its claim (`stood_since`)."""
    return max(end_of_second(edge.written_at), stood_since(run, own_start))


def parse_cause(state: str, raw: str) -> Cause | None:
    """The cause a version in `state` holds as `raw` (`record_kinds.cause_value`): what
    refuted it, an experiment's key, or its writer for `writer` or no key, as
    `served_label.kind_label` reads it; or the reason and note it was set aside for, on two
    lines. None for no state."""
    if state == "refuted":
        if raw in ("", WRITER):
            return Cause("writer")
        return Cause("experiment", experiment_key=raw)
    if state == "set_aside":
        reason, _, note = raw.partition("\n")
        return Cause("set_aside", reason=cast(SetAsideReason, reason), note=note)
    return None


def first_declared(edge: Edge) -> datetime | None:
    """When the edge was declared, unless a write in a later second re-affirmed or re-linked
    it since; None too for an edge an older build wrote without a declaration."""
    declared = edge.declared
    if declared is None or edge.written_at > declared.replace(microsecond=0):
        return None
    return declared


def edge_term(edge: Edge, claim_writer: str) -> datetime:
    """E: the end of the second of the edge's write once it was written again, or for one
    with no declaration; its declaration when the dependent's own claim writer
    (`claim_writer`, an actor) declared it; else EPOCH, since another person's edge to a row
    refuted or set aside before it was declared still raises the note."""
    declared = first_declared(edge)
    if declared is None:
        return end_of_second(edge.written_at)
    if edge.author and edge.author == subject_of(claim_writer):
        return declared
    return EPOCH


def state_reference(edge: Edge, run: Sequence[Version], own_start: datetime = EPOCH) -> datetime:
    """`T_state`, the time after which an upstream's state run raises a note: the latest of
    the edge term (`edge_term`), and the first write of the dependent's current claim
    (`run`, newest first), its attestation and `own_start`, the start of its own state run,
    each counted only from the edge's declaration on."""
    declared = edge.declared or edge.written_at
    terms = (run[-1].at, _attested(run), own_start)
    return max([edge_term(edge, run[-1].actor), *(t for t in terms if t >= declared)])


def state_changes(
    edge: Edge,
    rows: Mapping[str, Sequence[Version]],
    since: datetime,
    now: datetime,
    *,
    cut: Collection[str] = (),
) -> list[Change]:
    """The upstream rows in `rows` (memory id → its states in version order) live, and
    refuted or set aside now, whose run of that state started after `since`: each a change
    dated by the stamp of, and naming the writer of, the run's first version, with its
    cause. A row whose list was `cut` and whose run reaches its oldest version read raises
    nothing: the run may have started before it."""
    out: list[Change] = []
    for mid, states in rows.items():
        start = state_run_start(states, cut=mid in cut)
        if start is None or not alive(states[-1], now) or start.stamped_at <= since:
            continue
        head = states[-1]
        out.append(
            Change(
                edge,
                head,
                cast(ChangeKind, head.state),
                start.stamped_at,
                start.actor or None,
                None,
                cause=parse_cause(head.state, head.state_cause),
                since=since,
            )
        )
    return out


def run_end(states: Sequence[Version]) -> Version | None:
    """The version that ended the row's last refuted or set-aside run: the first of the
    newest states (in version order) that hold no kind state, after one that held one.
    None while the head holds a state, and when no state run was read."""
    i = len(states) - 1
    while i >= 0 and not states[i].state:
        i -= 1
    return states[i + 1] if 0 <= i < len(states) - 1 else None


def reinstated_changes(
    edge: Edge,
    rows: Mapping[str, Sequence[Version]],
    dependent: Version,
    since: datetime,
    now: datetime,
) -> list[Change]:
    """For a dependent (its newest state `dependent`) set aside with reason `premise` and
    the edge's upstream key as its note, the upstream rows in `rows` live now whose refuted
    or set-aside run ended after `since`, the note's reference time (`reference_time`,
    which the set-aside moved): each a change dated by the stamp of, and naming the writer
    of, the version that ended the run, with no cause. Re-affirming the edge, revising or
    verifying the dependent settles it, and the dependent stays set aside."""
    cause = parse_cause(dependent.state, dependent.state_cause)
    if cause is None or (cause.reason, cause.note) != ("premise", edge.to_key):
        return []
    out: list[Change] = []
    for states in rows.values():
        end = run_end(states)
        if end is not None and alive(states[-1], now) and end.stamped_at > since:
            out.append(
                Change(edge, states[-1], "reinstated", end.stamped_at, end.actor or None, None)
            )
    return out


def _state_at(states: Sequence[Version], at: datetime) -> Version | None:
    """The newest state with an event time at or before `at`."""
    found = None
    for v in states:
        if v.at > at:
            break
        found = v
    return found


def changes(
    edge: Edge,
    since: datetime,
    rows: Mapping[str, Sequence[Version]],
    same: SameClaims,
    now: datetime,
    *,
    corrections: Mapping[str, Sequence[Version]] | None = None,
    cut: Collection[str] = (),
) -> list[Change] | None:
    """The changes, on `edge`, of the upstream rows in `rows` (memory id → its states in
    version order, each with its event time) between the reference time `since` and
    `now`. None when a row whose list was `cut` may hide its state at `since`.

    A key with no history at `since` is compared from its first write, which raises
    nothing (a decision recorded before the fact it rests on). A row live then and live
    now is compared by claim, and a later `memory.amend` correction of it reads
    `revised`. A row live now that was not live then is `revised` unless a row live then
    held its claim. A row live then and gone now is `expired`, `superseded` or `retired`
    by how it left: walking back from its last live span, a lapse inside that span is an
    expiry (the sweep's later tombstone or anonymize marker changes nothing), else the
    next version is a supersession or a retirement, naming what replaced it."""
    rows = {mid: vs for mid, vs in rows.items() if vs}
    if not rows:
        return []
    if any(rows[mid][0].at > since for mid in cut if mid in rows):
        return None
    first = min(vs[0].at for vs in rows.values())
    t = since if first <= since else first
    at_t = {mid: _state_at(states, t) for mid, states in rows.items()}
    then = [a for a in at_t.values() if a is not None and alive(a, t)]
    out: list[Change] = []
    for mid, states in rows.items():
        a, b = at_t[mid], states[-1]
        if a is None or not alive(a, t):
            if alive(b, now) and not any(same(b, c) for c in then):
                out.append(_revised(edge, states, same, None))
            continue
        if alive(b, now):
            if not same(a, b):
                out.append(_revised(edge, states, same, a))
            elif fix := max(
                (c for c in (corrections or {}).get(mid, ()) if t < c.stamped_at <= now),
                key=lambda c: c.stamped_at,
                default=None,
            ):
                out.append(Change(edge, b, "revised", fix.stamped_at, fix.actor, a))
            continue
        out.append(_departure(edge, states, a, t, now))
    return out


def _revised(
    edge: Edge, states: Sequence[Version], same: SameClaims, then: Version | None
) -> Change:
    """The row now holds another claim: dated by, and naming the writer of, the first
    version of its current claim."""
    start = (content_run(states, same, dependent=False) or [states[-1]])[-1]
    return Change(edge, states[-1], "revised", start.at, start.actor, then)


def _departure(
    edge: Edge, states: Sequence[Version], then: Version | None, t: datetime, now: datetime
) -> Change:
    """How a row live at `t` and gone now left: the last span (a state from its event time,
    or from `t` for the first, to the next state's) whose state was live at its start
    ended in a lapse (`expired`), else in the next state (`superseded` or `retired`)."""
    first = next(i for i, v in enumerate(states) if v is then)
    spans = [
        (v, max(v.at, t), states[i + 1].at if i + 1 < len(states) else now)
        for i, v in enumerate(states[first:], start=first)
    ]
    # `then`'s span is live at its start, and the last span is not live at `now`: a last
    # live span that is the last span ends in a lapse.
    last = max(i for i, (v, start, _) in enumerate(spans) if alive(v, start))
    v, start, end = spans[last]
    lapse = min((e for e in _ends(v) if start < e <= end), default=None)
    if lapse is not None:
        return Change(edge, states[-1], "expired", lapse, None, then)
    leave = spans[last + 1][0]
    return Change(
        edge,
        states[-1],
        "superseded" if leave.status == "superseded" else "retired",
        leave.at,
        None,
        then,
        successor_id=leave.superseded_by or leave.duplicate_of,
    )


class ChangeCursor(NamedTuple):
    """Where a delta read of a namespace's decision keys starts: after (version, key) in
    that order. `key == ""` starts at `version` itself (every key is longer than '')."""

    version: int  # epoch ns, as `next_version` stamps it
    key: str = ""


NO_UNTIL: Final = 2**64 - 1  # a delta read with no upper version bound


class DecisionChanges(NamedTuple):
    """One delta read of a namespace's decision keys."""

    changes: list[tuple[str, int]]  # (key, its newest version read), oldest first
    frontier: ChangeCursor | None  # cut: where the next read starts; None: read to the end


def merge_change_reads(
    reads: Sequence[tuple[Sequence[tuple[str, int]], bool]], *, limit: int
) -> DecisionChanges:
    """One answer from statements over the same window, each `(key, version)` rows oldest
    first by (version, key) and each cut at its limit or not.

    A cut statement read nothing past its last (version, key), so the answer stops at the
    smallest such point among the cut statements: an entry past it is dropped and read
    again from there (`frontier`), and no change only one statement sees is skipped. A
    key in several statements takes its latest version at or before the frontier. The
    merged list keeps its oldest `limit` entries, `limit` at least 1 (a caller answers a
    limit of 0 itself); when more are dropped, the frontier moves back to the last one
    kept."""
    cuts = [(rows[-1][1], rows[-1][0]) for rows, cut in reads if cut and rows]
    frontier = min(cuts, default=None)
    newest: dict[str, int] = {}
    for rows, _cut in reads:
        for key, version in rows:
            if frontier is None or (version, key) <= frontier:
                newest[key] = max(version, newest.get(key, 0))
    ordered = sorted(newest.items(), key=lambda kv: (kv[1], kv[0]))
    if len(ordered) > limit:
        ordered = ordered[:limit]
        frontier = (ordered[-1][1], ordered[-1][0])
    return DecisionChanges(ordered, ChangeCursor(*frontier) if frontier is not None else None)


class LapseCursor(NamedTuple):
    """Where a lapse read starts: after (at, key) in that order; `key == ""` starts at `at`
    itself. A read up to `until` (excluded) that was not cut leaves `LapseCursor(until)`."""

    at: datetime  # naive UTC, to the second (the lapse columns are DateTime)
    key: str = ""


class DecisionLapses(NamedTuple):
    """One lapse read of a namespace's live decision rows."""

    keys: list[tuple[str, datetime]]  # (key, its first lapse in the window), oldest first
    frontier: LapseCursor | None  # cut: where the next read starts; None: read to `until`
    ahead: datetime | None  # the earliest lapse at or after `until`; None with none or when cut
