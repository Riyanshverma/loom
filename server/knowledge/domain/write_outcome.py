"""What a document write answers it did, and the one order every write checks in.

Every document write answers `outcome` (what the call did), `revision` (the live revision
after it) and `written` (whether it stored anything), so one retry helper serves every
write route. Inside the source's claim (`source_claims`) a write runs the source's locks,
then `settle`: a guarded write whose document already holds what it sends is `unchanged`
(so a retry of a stored write answers its revision), else one whose `expected_revision`
is not the live revision is a `conflict`; then it stores. Pure: no I/O."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from server.knowledge.domain.sources import json_object

# not a setting: the largest revision a guard names; a Postgres head stores it as an int4.
REVISION_MAX = 2_147_483_647

# What one document write did: a new revision is live (`published`), the call stored
# nothing because the document already held it (`unchanged`) or because the live
# revision was not the one it named (`conflict`), a live document was deleted
# (`deleted`), its title, description or tags changed or it was re-indexed (`updated`),
# or an agent's add or upsert was held as a draft for a person under Agent drafts
# (`draft`).
Outcome = Literal["published", "unchanged", "conflict", "deleted", "updated", "draft"]
# What a delete or a metadata change did: as `Outcome`, never `draft`.
ChangeOutcome = Literal["published", "unchanged", "conflict", "deleted", "updated"]
# What one `knowledge.bulk_add` entry did: as `Outcome`, or `refused`, an entry another
# check kept from being written while the others were.
BulkOutcome = Literal["published", "unchanged", "conflict", "refused", "draft"]
WRITTEN: frozenset[str] = frozenset({"published", "deleted", "updated"})


def written(outcome: str) -> bool:
    """Whether a call that answers `outcome` stored something, as skill.save's `written`."""
    return outcome in WRITTEN


class Head(Protocol):
    """What these checks read of a document row (`documents.DocumentRow` is one)."""

    doc_id: str
    revision: int
    content_sha256: str
    actor: str
    ingested_at: datetime
    superseded_at: datetime | None
    title: str
    description: str
    content: str
    tags: list[str]
    metadata: str
    blob_path: str
    blob_content_type: str
    original_filename: str
    blob_erased_at: datetime | None
    source_class: str
    evidence_class: str


class DocumentCurrent(BaseModel):
    # The live revision; 0 when no document is live at the address.
    revision: int
    # That revision's content_sha256 (its title and text, as knowledge.get answers it);
    # '' when none is live.
    content_sha256: str
    # Who wrote that revision: `human:…` a person, `process:…` an agent, `worker:…` Loom
    # itself; '' when none is live or the row records no writer.
    actor: str
    # When that revision's text was written, UTC; null when none is live.
    written_at: datetime | None


@dataclass(frozen=True)
class Live:
    """The live document at a write's address, as the write read it."""

    exists: bool
    revision: int
    content_sha256: str
    actor: str
    # When the live revision's text was written: a metadata edit and a write of the
    # same text with no new original carry it; a draft's publish stores its own time.
    written_at: datetime | None
    doc_id: str

    def current(self) -> DocumentCurrent:
        """The live document as a conflict names it."""
        return DocumentCurrent(
            revision=self.revision,
            content_sha256=self.content_sha256,
            actor=self.actor,
            written_at=self.written_at,
        )


NOTHING_LIVE = Live(False, 0, "", "", None, "")


def live_of(prior: Head | None) -> Live:
    """The live document a write would replace; a tombstone or no row is NOTHING_LIVE."""
    if prior is None or prior.superseded_at is not None:
        return NOTHING_LIVE
    return Live(
        True, prior.revision, prior.content_sha256, prior.actor, prior.ingested_at, prior.doc_id
    )


def guard(expected_revision: int | None, live: Live) -> DocumentCurrent | None:
    """None when the write may go on: no guard, 0 with nothing live, or the live revision
    named. Else the live document, which the conflict names."""
    if expected_revision is None:
        return None
    if expected_revision == 0:
        named = not live.exists
    else:
        named = live.exists and live.revision == expected_revision
    return None if named else live.current()


@dataclass(frozen=True, kw_only=True)
class Proposed:
    """What a text write would store, as `is_unchanged` compares it. Keyword-only, so no
    call can swap its string fields unseen."""

    title: str
    content: str
    description: str
    tags: tuple[str, ...]
    # As the write stores it: its `source_link` and `source_modified_at` folded in.
    metadata: Mapping[str, Any]
    # The class a write that decides it stores (one that sends `derived_from`); '' keeps
    # the live document's.
    source_class: str = ""
    # How the writer knows the text, as it declares it ('' unknown); None leaves it out of
    # the comparison: a write before every live process stores the class keeps the live
    # document's, and a draft is compared with the live document by its text fields.
    evidence_class: str | None = None
    # The write carries an original's bytes.
    sends_original: bool = False
    # Their sha256; '' when absent or unreadable.
    original_sha256: str = ""
    # As sent; without fresh bytes, '' keeps the carried original's (`_original_after`).
    blob_content_type: str = ""
    original_filename: str = ""


def holds_fields(prior: Head, proposed: Proposed) -> bool:
    """Whether `prior` is live with the text fields of `proposed`, the check every text
    write shares: the same title and text, character for character (the content hash
    folds whitespace and compatibility characters, so a re-indented block would match),
    description, tags in order, metadata, the class the write decides, if it does (its
    chunks carry it too), and the evidence class it states, if it does. `is_unchanged`
    adds the original to it; an unguarded replacing load checks it alone, whatever
    original `prior` holds (`writes._leaves_as_is`)."""
    return (
        prior.superseded_at is None
        and prior.title == proposed.title
        and prior.content == proposed.content
        and prior.description == proposed.description
        and list(prior.tags) == list(proposed.tags)
        and json_object(prior.metadata) == dict(proposed.metadata)
        and proposed.source_class in ("", prior.source_class)
        and proposed.evidence_class in (None, prior.evidence_class)
    )


def is_unchanged(prior: Head | None, proposed: Proposed) -> bool:
    """Whether a guarded write would leave `prior` exactly as it is: `prior` holds its
    fields (`holds_fields`) and the original it would store. Never over an erased
    original: a write stores no erasure stamp, so the same bytes sent again would be
    downloadable once more."""
    if prior is None or not holds_fields(prior, proposed) or prior.blob_erased_at is not None:
        return False
    if proposed.sends_original and not proposed.original_sha256:  # unreadable: refused
        return False
    return _original_after(prior, proposed) == (
        prior.blob_path,
        prior.blob_content_type,
        prior.original_filename,
    )


def _original_after(prior: Head, proposed: Proposed) -> tuple[str, str, str]:
    """The original's path, content type and file name a write over the live, unerased
    `prior` stores, as `writes._resolve_blob` does: fresh bytes with the type and name
    sent; else `prior`'s original when it has one, an empty type or name keeping its own;
    else none, with the type and name sent."""
    if proposed.sends_original:
        return proposed.original_sha256, proposed.blob_content_type, proposed.original_filename
    if prior.blob_path:
        return (
            prior.blob_path,
            proposed.blob_content_type or prior.blob_content_type,
            proposed.original_filename or prior.original_filename,
        )
    return "", proposed.blob_content_type, proposed.original_filename


@dataclass(frozen=True)
class Settled:
    """A write that stores nothing, and why."""

    outcome: Literal["unchanged", "conflict"]
    live: Live
    # With `conflict`: the live document it names.
    current: DocumentCurrent | None
    # A `conflict` over a head the read of the document leaves out: reading the document
    # again answers the same row, so the write's note says what ends it.
    unpublished: bool = False


def settle(expected_revision: int | None, live: Live, *, unchanged: bool) -> Settled | None:
    """The check order: `unchanged` (which the caller decides for its op) first, then the
    guard. None: the write goes on."""
    if unchanged:
        return Settled("unchanged", live, None)
    current = guard(expected_revision, live)
    return Settled("conflict", live, current) if current is not None else None


def draft_guard(expected_draft_sha256: str | None, open_draft_sha256: str | None) -> bool:
    """Whether an agent's write may store its draft: True only when it names no draft and
    holds none open, or names the content_sha256 of the open draft it holds. A hash of a
    draft that was decided or outdated is a conflict, never a fresh draft."""
    if expected_draft_sha256 is None:
        return open_draft_sha256 is None
    return open_draft_sha256 is not None and expected_draft_sha256 == open_draft_sha256
