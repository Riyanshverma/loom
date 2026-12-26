"""A decision key's versions: their order, which one is current, which lineage edges
support each, and a version as the version reader serves it
(docs/architecture/decision-lineage.md, Versions and their sources). Pure: no I/O."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal, Protocol

from server.core.datetimes import as_aware_utc
from server.memory.domain.decision_people import People
from server.memory.domain.lineage import AUTHOR_STANCES, SUPPORTING_STATES, LineageEdge, Quote

# The gate migration past which every live replica keeps one record per mined decision: a
# writer of a placement (a restating edge, a version, a proposal, a fold), of an edge's
# said time, speaker and stance, or of an `email` or `issue` origin waits for it
# (`decision_gates.versions_ready`).
DECISION_VERSIONS_MIGRATION: Final = 459
# Where a changed version of a decision goes: a new current version, the history (said
# before the current one) or a proposal waiting for a reviewer (the current one is frozen).
Placement = Literal["version", "history", "proposal"]
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class VersionStamp:
    record_id: str
    said_at: datetime | None  # None when the record stores no said time
    ingested_at: datetime


class _StoredVersion(Protocol):
    @property
    def record_id(self) -> str: ...
    @property
    def valid_at(self) -> datetime | None: ...
    @property
    def created_at(self) -> datetime: ...


def stamp_of(record: _StoredVersion) -> VersionStamp:
    """A stored decision record's stamp: its said time (`valid_at`) and ingest time, read
    back as UTC."""
    return VersionStamp(
        record.record_id, as_aware_utc(record.valid_at), as_aware_utc(record.created_at)
    )


def _order(stamp: VersionStamp) -> tuple[datetime, datetime]:
    return (stamp.said_at or stamp.ingested_at, stamp.ingested_at)


def oldest_first(stamps: Sequence[VersionStamp]) -> list[VersionStamp]:
    """`stamps` oldest first: by said time (its ingest time for a version that stores
    none), then by ingest time, the order the key's record history reads its records in."""
    return sorted(stamps, key=_order)


def current(stamps: Sequence[VersionStamp], *, active_id: str | None) -> str | None:
    """The record id of the version the key serves: its active record, as the record
    history answers it; else the version said latest, ingest time breaking ties; None for
    none."""
    if active_id is not None:
        return active_id
    placed = oldest_first(stamps)
    return placed[-1].record_id if placed else None


def place(current: VersionStamp | None, candidate: VersionStamp, *, frozen: bool) -> Placement:
    """Where a supported change goes: said after the current version (ingest time breaking
    a tie) it is the new current `version`, or a `proposal` when a person or a process
    stands behind the current one (`frozen`); said before it, `history`, never a proposal.
    With no current version it is the current version."""
    if current is not None and _order(candidate) < _order(current):
        return "history"
    return "proposal" if frozen and current is not None else "version"


def place_between(
    stamps: Sequence[VersionStamp], candidate: VersionStamp
) -> tuple[VersionStamp | None, VersionStamp | None]:
    """The versions of `stamps` right before and right after `candidate` by said time
    (ingest time breaking ties): where a history version's interval is stitched in."""
    before = [s for s in stamps if _order(s) < _order(candidate)]
    after = [s for s in stamps if _order(s) > _order(candidate)]
    return (
        max(before, key=_order) if before else None,
        min(after, key=_order) if after else None,
    )


def start(stamp: VersionStamp) -> datetime:
    """When a version took effect: its said time, else its ingest time."""
    return stamp.said_at or stamp.ingested_at


def _aware(at: datetime | None) -> datetime:
    return as_aware_utc(at) or _EPOCH


def _said_order(edge: LineageEdge) -> tuple[datetime, datetime]:
    """An edge by when its words were said (its document's item time when it stores no
    said time), then when it last changed."""
    return (_aware(edge.said_at or edge.item_time), _aware(edge.changed_at))


def _versions_of(edge: LineageEdge) -> frozenset[str]:
    """The versions an edge supports; '' for the active one, on an edge that names none."""
    return frozenset(edge.record_ids) or frozenset({""})


def fold(edges: Sequence[LineageEdge], cap: int) -> tuple[list[LineageEdge], list[LineageEdge]]:
    """The key's unfolded edges kept and those to fold so that at most `cap` stay unfolded:
    the first and the latest by said time always stay, and the earliest restating edges in
    between fold. An edge already folded takes no room under the cap and is never answered
    again, so each source past the cap folds exactly one more. Only a restating edge folds:
    an author's edge (stance `states` or `changes`) and an edge that is the only support of
    a version never do, so fewer may fold than the cap asks."""
    unfolded = sorted((e for e in edges if e.stance != "folded"), key=_said_order)
    over = len(unfolded) - max(cap, 2)
    if over <= 0:
        return unfolded, []
    # A folded edge still supports its version, so folding never lowers a count.
    support = Counter(v for e in edges for v in _versions_of(e))
    folded = [
        e
        for e in unfolded[1:-1]
        if e.stance == "restates" and all(support[v] > 1 for v in _versions_of(e))
    ][:over]
    gone = {id(e) for e in folded}
    return [e for e in unfolded if id(e) not in gone], folded


def supports(edge: LineageEdge, record_id: str, *, active_id: str | None) -> bool:
    """Whether `edge` supports the version `record_id`: it names it in its record ids or on
    a quote, or names none at all (an edge written before versions were tagged) and the
    version is the key's active one."""
    tagged = {*edge.record_ids, *(q.record_id for q in edge.quotes if q.record_id)}
    if tagged:
        return record_id in tagged
    return record_id == active_id


def authored_at(edges: Sequence[LineageEdge], record_id: str) -> datetime | None:
    """When the version `record_id` was said, as the documents that stated it hold it: the
    latest said time (else item time) of a live or kept author edge (`AUTHOR_STANCES`)
    that supports it, read as the key's current version; None without one."""
    said = [
        e.said_at or e.item_time
        for e in edges
        if e.state in SUPPORTING_STATES
        and e.stance in AUTHOR_STANCES
        and supports(e, record_id, active_id=record_id)
    ]
    return max((_aware(t) for t in said if t is not None), default=None)


@dataclass(frozen=True, slots=True)
class EdgeRead:
    doc_namespace: str
    source_uri: str
    origin: str
    state: str
    scope: str
    stance: str
    said_at: datetime | None
    speaker: str
    speaker_keys: tuple[str, ...]
    quotes: tuple[Quote, ...]  # each with the version it supports, when tagged
    record_ids: tuple[str, ...]  # () on an edge written before versions were tagged


@dataclass(frozen=True, slots=True)
class VersionRead:
    version_id: str  # the record id
    said_at: datetime | None
    ingested_at: datetime
    status: str  # active | superseded | pending (a proposal)
    current: bool
    texts: Mapping[str, str]  # scenario, reasoning, outcome, alternatives
    people: People
    edges: tuple[EdgeRead, ...]
    # The memory row versions that hold its text; () for a version no row stated.
    memory_versions: tuple[int, ...]
    source_gone: bool = False
    scrubbed: bool = False
    proposal: bool = False  # a pending proposal, listed after the versions
