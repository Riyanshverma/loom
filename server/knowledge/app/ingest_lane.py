"""knowledge.source.worker.put_batch: up to 500 documents of a claimed source's turn
uploaded in one call, each decided as `knowledge.source.worker.put` decides one and
written through one bulk write (`writes.store_source_batch`). Where a put rewrites a
copy's row alone, for a new revision of the same text or a list due a refresh, and
answers `unchanged`, the batch writes the copy whole and answers `stored`: a row write
per entry is the per-entry cost a batch exists to remove.

The entries are taken in order and the call stops at the first one that fails: that
entry answers `failed` with the code a put of it alone would be refused with, every
later entry answers `not_attempted`, and nothing of those is written. An entry is
written whole or not at all. The batch is read and decided before anything is written:
one keyed read of the copies at the entries' addresses and at the listed ids moved
documents name (`store.documents_at`), the exclusion list, the source's controls and
the card's tags once, each entry planned (its access list, its fields, its payload, the
source's retention and first-run window, a document type extracted), one read of the
person erasures' keep-out entries, one screen of every text to write, then the address
another writer holds, the source's copy cap, the unchanged rule and each entry's label,
as put decides them. The texts the call inflates or extracts, those of entries answered
without a write included, hold at most `BATCH_TEXT_BYTES_MAX` bytes, however far their
payloads inflate: the entry past it answers `failed` with `BATCH_SPLIT`. A source with
an unfurl option then quotes the pages each entry's links point to after its text, under
one deadline for the batch, less each page the keep-out entries it read hold, and
screens the entries that quote one again. The entries left are written by one chunks
insert and one documents commit; a whole-call failure of that write (the turn's guard, a
store, the provider) writes none of them, and its first entry answers `failed`.

A copy a person erasure's keep-out holds is retired as the keep-out entries are read,
before any entry is decided, as a put retires it before its screen. It stays retired
when an earlier entry then ends the batch: that entry answers `not_attempted`, and
`unchanged` when it is sent again.

A document type the deployment's extractor converts (a PDF, an office file) is sent as
base64 of its bytes. A copy that holds the same bytes (`source_bytes_sha256`), revision
and title answers `unchanged` without an extraction, so a batch sent again costs the
extractor nothing.

A claim that does not hold before any entry is answered refuses the call (409
CLAIM_LOST); after that it is the status of the entry it stopped. The transport keeps
the answer under the worker's idempotency key, so a batch sent again with its key
answers what the first call answered and writes nothing.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import dataclasses
import functools
import hashlib
import logging
import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from time import monotonic
from typing import Any

from server.core import document_formats
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.errors import (
    ClaimLostError,
    LoomServerError,
    ModelCallDeferred,
    ModelCallRefused,
    SecretRefusedError,
    ValidationError,
    classified,
    coded_statuses,
    error_class,
)
from server.embedding import EmbedderInputTooLarge
from server.knowledge.api.models_knowledge import KnowledgeBulkAddInput, _KnowledgeBulkEntry
from server.knowledge.api.models_source_worker import (
    BATCH_TEXT_BYTES_MAX,
    KnowledgeSourceWorkerBatchEntry,
    KnowledgeSourceWorkerBatchResult,
    KnowledgeSourceWorkerPutBatchInput,
    KnowledgeSourceWorkerPutBatchOutput,
)
from server.knowledge.app import (
    catalog_tags,
    extractors,
    screening,
    source_push_turns,
    suppression,
    writes,
)
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import unfurl as unfurl_app
from server.knowledge.app.mcp_worker_read import MAX_LIVE_TEXT_BYTES
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import access_list, card_tags, convert, failures, hidden_text
from server.knowledge.domain import source_worker_observations as observations
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import assigned_uri, copy_uri
from server.knowledge.domain.document_gate import DocumentAdmission, HeldDocument
from server.knowledge.domain.item_links import WriteCounts
from server.knowledge.domain.source_fields import BYTES_KEY
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, AccessRefused
from server.knowledge.domain.unfurl import Sections, UnfurlConfig
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import sources as store
from server.memory.app import labels as write_labels
from server.memory.app.provenance import writer_actor
from server.memory.domain.labels import LabelSet
from server.observability import audit, metrics
from server.observability.budget_shape import note_budget_shape
from server.settings import settings

log = logging.getLogger(__name__)

Result = KnowledgeSourceWorkerBatchResult
# The wait an entry that stopped on an extractor, a provider or a store that cannot answer
# now asks for, when the failure names none.
DEPENDENCY_RETRY_S = 30  # not a setting: the put_batch op's wire contract
# The class of an entry such a dependency stopped (`failures.dependency_of`), whatever its
# code reads alone: the entry sent again after the wait can be stored.
DEPENDENCY_CLASS = ("dependency", True)


class Answered(Exception):
    """An entry answered with no write of its text: its result."""

    def __init__(self, status: str, *, reason: str = "", source_uri: str = "") -> None:
        super().__init__(status)
        self.result = Result(status=status, reason=reason, source_uri=source_uri)


class _Split(Exception):
    """The entry whose text takes the call past `BATCH_TEXT_BYTES_MAX`: it and every
    entry after it go again in smaller batches."""


@dataclass(frozen=True)
class Planned:
    """One entry decoded and checked, before any write: its place in the call, its copy's
    address in the turn's home and the document's in the namespace, its text, its checked
    fields, the list its copy stores (None for a namespace source's), an extraction's
    hidden passages, the tags and metadata its copy stores and the label declaration it
    is labelled from."""

    place: int
    uri: str
    address: str
    text: str
    upload: turns.Upload
    revision: str
    permissions: access_list.AccessList | None
    hidden: hidden_text.HiddenMarks | None
    tags: list[str]
    metadata: dict[str, Any]
    declared: write_labels.Declared


class _Lane:
    """One put_batch call: its turn, the copies held at its addresses, what it reads
    once, its results by entry and where it stopped."""

    def __init__(
        self,
        turn: turns.Turn,
        entries: Sequence[KnowledgeSourceWorkerBatchEntry],
        private: contextlib.AsyncExitStack,
        *,
        derived: bool,
    ):
        self.turn = turn
        self.entries = entries
        # Whether the source's card says its documents are produced from Loom reads.
        self.derived = derived
        self.uris = [copy_uri(turn.src, e.document_id) for e in entries]
        # The copies read at once: at the entries' addresses, and at the listed id each
        # moved document names (`moved_from`), whose copy holds it for the first-run window.
        self._read = [
            *self.uris,
            *(copy_uri(turn.src, e.moved_from) for e in entries if e.moved_from),
        ]
        self.home = ""  # where the copies live, once `enter` took it
        # Whether an entry set the mirror latch, or made the mirror, for the call: the
        # latch is checked once per call, before its first write to the mirror.
        self.latched = False
        self.results: list[Result | None] = [None] * len(entries)
        self.stop = len(entries)  # the entry that ended the batch; their count for none
        self.deferred_at: int | None = None  # the first entry left for the worker to resend
        self.now = utc_now()
        self.held: dict[str, dict[str, Any]] = {}
        # Each access list kept from readers, by its entry and reason.
        self.withheld: list[tuple[int, str]] = []
        self.admitted: list[str] = []  # the documents answered as their puts admit them
        self.held_back: list[HeldDocument] = []  # the one a required suite held
        # Each checked entry's declared links and facet values its copy does not keep, and
        # the counts of each copy the write derived, by its address.
        self.invalid: dict[int, tuple[int, int]] = {}
        self.derive_counts: dict[str, WriteCounts] = {}
        # Bytes of the texts the call inflated or extracted, an entry's answered without
        # a write included: reading one costs the call the same whether or not it is
        # written, and a gzip payload inflates far past its size.
        self.text_bytes = 0
        self._excluded: frozenset[str] | None = None
        self._wanted: card_tags.Wanted | None = None
        self._private = private

    async def enter(self, turn: turns.Turn) -> None:
        """Take `turn`'s home as where the call's copies live: a mirror's work is private
        from here to the end of the call (`turns.mirror_scope`), and the copies at the
        entries' addresses, and at the listed ids moved documents name, are read there
        once."""
        self.turn, self.home = turn, turn.home
        await self._private.enter_async_context(turns.mirror_scope(turn.src, turn.home))
        with sequential_reads():  # a replica behind a person's write would say free
            self.held = await store.documents_at(turn.src.org, turn.home, self._read)

    async def holds(self, i: int) -> bool:
        """Whether the source holds entry `i`'s document: a copy at its address, or the
        source's own copy at the listed id a moved document names (`moved_from`), which
        the commit retires once the moved one is stored. Read from the batch's held
        copies, with no statement; async as `turns.kept_by_controls` awaits it."""
        if self.uris[i] in self.held:
            return True
        moved_from = self.entries[i].moved_from
        listed = self.held.get(copy_uri(self.turn.src, moved_from)) if moved_from else None
        return listed is not None and listed["actor"] == SYNC_WORKER_ACTOR

    def withheld_counts(self) -> Counter[str]:
        """The access lists kept from readers, by reason, of the entries up to the one
        that ended the batch: an entry after it is not answered, and is counted when it
        is sent again."""
        return Counter(reason for i, reason in self.withheld if i <= self.stop)

    def fail(self, i: int, failure: BaseException) -> None:
        """End the batch at entry `i` with `failure`'s status. ClaimLostError and
        ModelCallDeferred refuse the call instead while no entry before `i` is answered:
        CLAIM_LOST, or a wait the worker answers by sending the call again with its key.
        An entry after `i` already answered is answered `not_attempted`, so it does not
        turn the refusal into an answer the replay cache keeps."""
        if isinstance(failure, ClaimLostError | ModelCallDeferred) and not any(
            r is not None for r in self.results[:i]
        ):
            raise failure
        self.results[i], self.stop = _failed(failure), i

    def count_text(self, size: int) -> None:
        """Count `size` bytes of text the call read: _Split past `BATCH_TEXT_BYTES_MAX`,
        never at the first text, which the live text bound keeps under it."""
        self.text_bytes += size
        if self.text_bytes > BATCH_TEXT_BYTES_MAX:
            raise _Split

    def defer(self, i: int) -> None:
        """End the batch before entry `i`: it and every entry after it answer
        not_attempted, and the worker sends them again."""
        self.stop = min(self.stop, i - 1)
        self.deferred_at = i

    async def excluded(self, address: str) -> bool:
        if self._excluded is None:
            self._excluded = await turns.excluded_addresses(self.turn)
        return address in self._excluded

    async def wanted(self) -> card_tags.Wanted:
        if self._wanted is None:
            self._wanted = await catalog_tags.wanted_for(self.turn.src)
        return self._wanted

    def output(self) -> KnowledgeSourceWorkerPutBatchOutput:
        """One result an entry. An entry answered once its upload was checked counts what
        of it its copy does not keep and its copy's derive did not store
        (`turns.upload_counts`) when its result is one of `turns.COUNTED_ANSWERS`, and one
        answered before (such as `access_missing`) counts none."""
        results = []
        for i, r in enumerate(self.results):
            if r is None or i > self.stop:
                r = Result(status="not_attempted")
            elif r.status in turns.COUNTED_ANSWERS and i in self.invalid:
                counts = self.derive_counts.get(r.source_uri)
                r = r.model_copy(update=turns.upload_counts(*self.invalid[i], counts))
            results.append(r)
        return KnowledgeSourceWorkerPutBatchOutput(results=results)


async def handle_knowledge_source_worker_put_batch(
    input: KnowledgeSourceWorkerPutBatchInput,
) -> KnowledgeSourceWorkerPutBatchOutput:
    turn = await turns.current(
        input.org, input.namespace, domain.normalize_name(input.name), input.claim
    )
    # The card's flag decides only for an entry that declares nothing.
    derived = not all(map(write_labels.declares, input.entries)) and (
        await source_push_turns.source_derived(turn.src, turn.config)
    )
    src = turn.src
    async with contextlib.AsyncExitStack() as private:
        lane = _Lane(turn, input.entries, private, derived=derived)
        # A mirrored source with no mirror has none made until an entry's list is
        # accepted (`_plan`).
        if turn.home:
            await lane.enter(turn)
        await _put_batch(lane)
    # Counted outside the write's private scope, which drops every public metric, with
    # no source or address.
    for reason, n in lane.withheld_counts().items():
        metrics.record_access_withheld(reason, n)
    answer = lane.output()
    statuses = Counter(r.status for r in answer.results)
    failed = [i for i, r in enumerate(answer.results) if r.status == "failed"]
    log.info(
        "knowledge.source.worker.put_batch: source=%s entries=%d stored=%d unchanged=%d "
        "failed_at=%s deferred_at=%s",
        src.source_id,
        len(input.entries),
        statuses["stored"],
        statuses["unchanged"],
        failed[0] if failed else "-",
        lane.deferred_at if lane.deferred_at is not None else "-",
    )
    return answer


async def _put_batch(lane: _Lane) -> None:
    planned: list[Planned] = []
    for i, entry in enumerate(lane.entries):
        try:
            planned.append(await _plan(lane, i, entry))
        except Answered as a:
            lane.results[i] = a.result
        except _Split:
            lane.results[i], lane.stop = _split(), i
            break
        except Exception as failure:  # noqa: BLE001 — one entry's failure ends the batch with a status for every entry
            lane.fail(i, failure)
            break
    if planned:
        await _write_planned(lane, planned)
    # An entry answered before the batch stopped at an earlier one answers not_attempted,
    # so the record keeps its entry.
    answered = set(lane.uris[: lane.stop + 1])
    await turns.record_batch(lane.turn, [u for u in lane.admitted if u in answered], lane.held_back)


async def _write_planned(lane: _Lane, planned: list[Planned]) -> None:
    """The planned entries less those the keep-out entries read for them hold, which answer
    unchanged, decided, unfurled and written. A keep-out list that cannot be read ends the
    batch at its first planned entry."""
    try:
        kept_out, erased = await turns.kept_out_among(
            lane.turn, [(p.address, p.uri, p.upload.title, p.text) for p in planned]
        )
    except Exception as failure:  # noqa: BLE001 — an unreadable keep-out list ends the batch at its first planned entry
        lane.fail(planned[0].place, failure)
        return
    for p in planned:
        if p.uri in kept_out:
            lane.results[p.place] = Result(status="unchanged", source_uri=p.uri)
            lane.admitted.append(p.uri)
    planned = [p for p in planned if p.uri not in kept_out]
    if not planned:
        return
    to_write = await _decided(lane, planned, await _screened(lane, planned))
    if to_write:
        to_write = await _unfurled(lane, to_write, erased)
    if to_write:
        await _write(lane, to_write)


async def _plan(lane: _Lane, i: int, entry: KnowledgeSourceWorkerBatchEntry) -> Planned:
    """Entry `i` decoded and checked, writing nothing: Answered for an entry answered
    without a write, ValidationError for invalid input (no field echoed) and for any
    entry but the access probe of a turn bound to a revision (`revision_turn`), a
    derived source's entry that declares nothing refused (DerivationRequiredError)
    before anything of it is read, and _Split once its text, inflated or extracted,
    takes the call past its text bound. The first list a mirrored source with no mirror
    accepts makes the mirror, as a put of it does, and the call's copies live there."""
    turns.refuse_revision_put(lane.turn, entry.document_id)
    uri, src = lane.uris[i], lane.turn.src
    declared = write_labels.source_entry_declaration(entry, derived=lane.derived)
    try:
        turn, permissions, _home = await turns.upload_home(
            lane.turn, entry, lane.now, latched=lane.latched
        )
    except AccessRefused as e:
        lane.withheld.append((i, e.reason))
        raise Answered("access_missing", reason=e.reason) from None
    lane.latched = lane.latched or permissions is not None
    if turn.home != lane.home:
        await lane.enter(turn)
    upload = turns.checked_upload(entry)
    lane.invalid[i] = (upload.links_invalid, upload.facets_invalid)
    address = assigned_uri(src.source_id, entry.document_id)
    hidden: hidden_text.HiddenMarks | None = None
    textual = entry.mime_type in observations.MIME_TYPES
    if textual:
        if (inflated := turns.upload_text(entry)) is None:
            lane.count_text(MAX_LIVE_TEXT_BYTES)  # inflated up to the live bound
            raise Answered("too_large")
        text, size = inflated
        lane.count_text(size)
    else:
        data = _bytes_of(entry)
    if turns.list_past_bound(turn, permissions, lane.now):
        lane.withheld.append((i, "acl_stale"))
    # No status of its own: the exclusion list names a document by its address in the
    # namespace, and a worker that does not know one fails its turn on it.
    if await lane.excluded(address):
        lane.admitted.append(uri)
        raise Answered("unchanged", source_uri=uri)
    # As a put answers it: a copy past retention is left to the governance pass.
    if await turns.kept_by_controls(turn, upload.date, copy_held=functools.partial(lane.holds, i)):
        lane.admitted.append(uri)
        raise Answered("unchanged", source_uri=uri)
    if textual:
        fmt = observations.MIME_TYPES[entry.mime_type]
    else:
        if _holds_bytes(lane, lane.held.get(uri), entry, upload, permissions):
            lane.admitted.append(uri)
            raise Answered("unchanged", source_uri=uri)
        fmt = document_formats.format_of_media_type(entry.mime_type)
        if not fmt:
            raise Answered("no_extractor")
        text, hidden = await _extracted(lane, data, fmt, entry.mime_type, upload.title)
    tags, metadata = turns.upload_fields(
        turn, entry, upload, uri, await lane.wanted(), ingested_format=fmt
    )
    if not textual:
        metadata[BYTES_KEY] = entry.text_sha256
    return Planned(
        place=i,
        uri=uri,
        address=address,
        text=text,
        upload=upload,
        revision=entry.revision,
        permissions=permissions,
        hidden=hidden,
        tags=tags,
        metadata=metadata,
        declared=declared,
    )


def _bytes_of(entry: KnowledgeSourceWorkerBatchEntry) -> bytes:
    """A document type's bytes: too_large past the file bound a source's sync reads."""
    try:
        data = base64.b64decode(entry.payload, validate=True)
    except (binascii.Error, ValueError):
        raise ValidationError("payload: not base64") from None
    if len(data) > settings.knowledge_source_sync_max_file_bytes:
        raise Answered("too_large")
    if hashlib.sha256(data).hexdigest() != entry.text_sha256:
        raise ValidationError("text_sha256: not the SHA-256 of the payload's bytes")
    return data


def _holds_bytes(
    lane: _Lane,
    held: dict[str, Any] | None,
    entry: KnowledgeSourceWorkerBatchEntry,
    upload: turns.Upload,
    permissions: access_list.AccessList | None,
) -> bool:
    """Whether the copy `held` of a document type is the sync's, can be searched, and
    holds the bytes it was extracted from, the entry's revision, its title and its list:
    the entry is left as it is, and not extracted."""
    return (
        held is not None
        and held["actor"] == SYNC_WORKER_ACTOR
        and bool(held["searchable"])
        and held["bytes_sha256"] == entry.text_sha256
        and held["title"] == upload.title
        and turns.same_copy(lane.turn.bound_s, held, entry.revision, permissions, lane.now)
    )


async def _extracted(
    lane: _Lane, data: bytes, fmt: str, media_type: str, title: str
) -> tuple[str, hidden_text.HiddenMarks]:
    """The extractor's reading of a document type's bytes as Markdown, with the passages
    the original hid, as a source's sync reads a file (`extractors.read_source_file`),
    its size in UTF-8 bytes counted against the call's text bound (`_Lane.count_text`):
    no_extractor when no extractor of the deployment converts it or the one it goes to
    refuses the server's credential, both the deployment's configuration, which no wait
    mends; extraction_failed with the extractor's code; too_large past the live text
    bound, counted up to that bound as an inflated text is. An extractor that cannot take
    it now raises (ExtractorUnavailable)."""
    try:
        read = await extractors.read_source_file(
            data, name=title or fmt, fmt=fmt, media_type=media_type
        )
    except (extractors.FormatUnavailable, extractors.ExtractorRefused):
        raise Answered("no_extractor") from None
    except extractors.ExtractionFailed as e:
        raise Answered("extraction_failed", reason=e.code) from None
    size = len(read.content.encode("utf-8"))
    lane.count_text(min(size, MAX_LIVE_TEXT_BYTES))
    if size > MAX_LIVE_TEXT_BYTES:
        raise Answered("too_large")
    return read.content, read.hidden


async def _screened(lane: _Lane, planned: list[Planned]) -> list[screening.Screened]:
    """Each planned text screened as put screens one, under the source's policy, all in
    one pass: the screens of the entries before the first one the policy refuses, which
    ends the batch (VALIDATION_FAILED, reason `secret_refused`, as a put of it answers)."""
    turn, src = lane.turn, lane.turn.src
    try:
        screens, refused = await screening.screen_until_refused(
            src.org,
            src.namespace,
            [(p.uri, p.text, p.upload.title, "") for p in planned],
            await turns.screen_policy(turn),
        )
    except Exception as failure:  # noqa: BLE001 — the screen's failure ends the batch at its first entry
        lane.fail(planned[0].place, failure)
        return []
    if refused is not None:
        lane.fail(planned[len(screens)].place, refused)
    return screens


@dataclass(frozen=True)
class _ToWrite:
    p: Planned
    seen: screening.Screened  # of the entry's own text
    label: LabelSet
    # Of the text with the pages it quotes, and those sections over it before the screen;
    # None when it quotes none.
    stored: screening.Screened | None = None
    unfurled: Sections | None = None

    @property
    def screen(self) -> screening.Screened:
        """The screen of the text the entry stores."""
        return self.stored if self.stored is not None else self.seen


async def _decided(
    lane: _Lane, planned: list[Planned], screens: list[screening.Screened]
) -> list[_ToWrite]:
    """Put's decision before its write over each screened entry, in order, writing
    nothing: the address another writer holds (SOURCE_ADDRESS_TAKEN) and the source's
    copy cap (`over_cap`, each new copy of the call counted, the turn's access probe
    never) as put decides them (`turns.CopyRoom`), the copy left as it is (`unchanged`),
    then the entry's label from one read of the request's run evidence, its removal
    entries stored first. The entries to write, up to the first that failed."""
    turn, src = lane.turn, lane.turn.src
    room = turns.CopyRoom.of(turn, lane.home)
    out: list[_ToWrite] = []
    with write_labels.one_call():
        for p, seen in zip(planned, screens, strict=False):
            held = lane.held.get(p.uri)
            try:
                if not await room.takes(p.uri, held):
                    lane.results[p.place] = Result(status="over_cap")
                    continue
                # A document type's copy also names the bytes it was read from: new bytes
                # with the same text are written once, so the next batch skips extraction.
                if (
                    held is not None
                    and turns.same_content(held, seen)
                    and turns.same_copy(turn.bound_s, held, p.revision, p.permissions, lane.now)
                    and held["bytes_sha256"] == p.metadata.get(BYTES_KEY, "")
                ):
                    lane.results[p.place] = Result(status="unchanged", source_uri=p.uri)
                    lane.admitted.append(p.uri)
                    continue
                label = await turns.upload_label(
                    src.org, lane.home, p.declared, op=turns.WORKER_PUT_BATCH
                )
                await write_labels.record_write(
                    src.org, lane.home, label, actor=writer_actor() or ""
                )
            except Exception as failure:  # noqa: BLE001 — one entry's failure ends the batch with a status for every entry
                lane.fail(p.place, failure)
                break
            out.append(_ToWrite(p, seen, label))
    return out


async def _unfurled(
    lane: _Lane, to_write: list[_ToWrite], erased: suppression.Suppressor
) -> list[_ToWrite]:
    """The entries to write, each with the pages its links to the source's listed hosts
    point to quoted after its text, less each page the keep-out entries `erased`, read
    once for the batch before any fetch (`turns.kept_out_among`), hold for its address
    (`_with_pages`), and those that quote one screened again with them under the source's
    policy, where `refuse` masks (`screening.masking_policy`), each original kept as the
    entry's own screen keeps it (`screening.quoted`). One read of the controls gives both
    the option and the policy, so the pages are fetched and screened under the same
    controls. The source's controls unreadable end the batch at its first entry to write,
    and the screen failing at its first entry that quotes a page. A source with no option
    returns `to_write` as it is."""
    turn = lane.turn
    try:
        controls = await turns.turn_controls(turn)
    except Exception as failure:  # noqa: BLE001 — unreadable controls end the batch at its first entry to write
        lane.fail(to_write[0].p.place, failure)
        return []
    if controls.unfurl is None:
        return to_write
    note_budget_shape("unfurl")
    pages = await _with_pages(lane, controls.unfurl, to_write, erased)
    quoting = [(w, u) for w, u in pages if u.content != w.p.text]
    stored: dict[str, screening.Screened] = {}
    if quoting:
        src = turn.src
        try:
            # Each entry's own text passed the policy: a value in a page its author did not
            # write is masked, never a reason to refuse the entry.
            screens = await screening.screen_texts(
                src.org,
                src.namespace,
                [(w.p.uri, u.content, w.p.upload.title, "") for w, u in quoting],
                screening.masking_policy(controls.policy),
            )
            stored = {
                w.p.uri: screening.quoted(s, w.seen)
                for (w, _), s in zip(quoting, screens, strict=True)
            }
        except Exception as failure:  # noqa: BLE001 — the screen's failure ends the batch with a status for every entry
            first = quoting[0][0].p.place
            lane.fail(first, failure)
            pages = [(w, u) for w, u in pages if w.p.place < first]
    return [
        dataclasses.replace(w, stored=stored.get(w.p.uri), unfurled=u.sections) for w, u in pages
    ]


async def _with_pages(
    lane: _Lane, cfg: UnfurlConfig, to_write: list[_ToWrite], erased: suppression.Suppressor
) -> list[tuple[_ToWrite, unfurl_app.Unfurled]]:
    """Each entry of `to_write` with its text unfurled (`unfurl_app.apply`), less each
    page the keep-out entries `erased` hold for its address, `BATCH_FETCHING` at once in
    entry order under one `BATCH_UNFURL_S` deadline: the entries before the first whose
    fetches would end past the deadline, which answers not_attempted with every later one,
    or before the first whose unfurl fails, which ends the batch with its code. The later
    entries' unfurls are then cancelled: the lane drops their writes, so their fetches
    would only load the hosts and their breakers."""
    deadline = monotonic() + unfurl_app.BATCH_UNFURL_S
    slots = asyncio.Semaphore(unfurl_app.BATCH_FETCHING)
    where = unfurl_app.source_key(lane.turn.src)

    async def one(w: _ToWrite) -> unfurl_app.Unfurled:
        async with slots:
            return await unfurl_app.apply(
                cfg,
                w.p.text,
                item_sha256=turns.item_digest(w.seen),
                where=where,
                skip=w.p.hidden.ranges() if w.p.hidden is not None else (),
                deadline=deadline,
                held=functools.partial(erased.held_pages, w.p.address),
            )

    tasks = [asyncio.create_task(one(w)) for w in to_write]
    kept: list[tuple[_ToWrite, unfurl_app.Unfurled]] = []
    try:
        for w, task in zip(to_write, tasks, strict=True):
            try:
                kept.append((w, await task))
            except unfurl_app.UnfurlDeferred:
                lane.defer(w.p.place)
                break
            except Exception as failure:  # noqa: BLE001 — one entry's failure ends the batch with a status for every entry
                lane.fail(w.p.place, failure)
                break
    finally:
        for t in tasks:
            t.cancel()  # a no-op on an entry already unfurled
        await asyncio.gather(*tasks, return_exceptions=True)
    return kept


async def _write(lane: _Lane, to_write: list[_ToWrite]) -> None:
    """The entries left written by one bulk write in the turn's home, whole or absent:
    each answers `stored`, up to the first the write refuses alone, which ends the batch
    with its code. When the model gateway refuses the embedding call, each entry before
    that one answers `over_budget`. Any other failure of the write, a call not sent for
    its endpoint (MODEL_ENDPOINT_INSECURE) included, ends the batch at its first entry."""
    turn, src = lane.turn, lane.turn.src
    first = to_write[0].p.place
    entries = []
    for w in to_write:
        entry = _KnowledgeBulkEntry(
            source_uri=w.p.uri,
            content=w.screen.content,
            title=w.screen.title,
            description=convert.description_of(w.seen.content),  # the item's own
            tags=w.p.tags,
            metadata=w.p.metadata,
            access=None,  # the list travels apart (`SourceBatch.access_json`)
        )
        entry._label_columns = write_labels.label_columns(w.label)
        entries.append(entry)
    uris = [w.p.uri for w in to_write]
    # not served: a write's prior rows; the write serves no text
    try:
        with sequential_reads():  # the newest rows, superseded included, the write judges
            priors = {
                d.source_uri: d
                for d in await documents_repo.get_many_by_uris(
                    src.org, lane.home, uris, include_superseded=True
                )
            }
        with turns.derive_counted(turn, lane.derive_counts):
            done = await writes.store_source_batch(
                KnowledgeBulkAddInput(
                    org=src.org, namespace=lane.home, source_class="imported", entries=entries
                ),
                writes.SourceBatch(
                    author=src.worker_subject,
                    review_route=turns.WORKER_PUT_BATCH,
                    commit_guard=functools.partial(turns.commit_guard, turn),
                    priors=priors,
                    screens={w.p.uri: w.screen for w in to_write},
                    access_json={
                        w.p.uri: access_list.to_json(w.p.permissions)
                        for w in to_write
                        if w.p.permissions is not None
                    },
                    hidden={w.p.uri: w.p.hidden for w in to_write if w.p.hidden is not None},
                    unfurled={w.p.uri: w.unfurled for w in to_write if w.unfurled is not None},
                ),
            )
    except EmbedderInputTooLarge as failure:
        # The provider does not say which window it refused: a smaller batch finds it.
        if len(to_write) > 1:
            lane.results[first], lane.stop = _split(), first
        else:
            lane.fail(first, failure)
        return
    except Exception as failure:  # noqa: BLE001 — the write is whole or absent: its first entry fails, the rest are not attempted
        lane.fail(first, failure)  # the gateway's wait (MODEL_CALL_DEFERRED) included
        return
    stored: list[_ToWrite] = []
    for w in to_write:
        o = done.outcomes.get(w.p.uri)
        if o is None:
            break  # after the entry that ended the write: not attempted
        if o.written:
            lane.results[w.p.place] = Result(status="stored", source_uri=w.p.uri)
            stored.append(w)
            continue
        refused = o.refused
        if refused is not None and refused.code == ModelCallRefused.code:
            # The model gateway refused the embedding call for the namespace's identity,
            # over its budget or not allowed: nothing was written.
            lane.results[w.p.place] = Result(status="over_budget")
            continue
        code = refused.code if refused is not None else LoomServerError.code
        lane.results[w.p.place] = _refused(code, refused.reason if refused else "")
        lane.stop = w.p.place
        lane.held_back += _held_of(done.admission, w.p.uri)
        break
    lane.admitted.extend(w.p.uri for w in stored)
    await _audited(lane, stored)


def _held_of(admission: DocumentAdmission, uri: str) -> list[HeldDocument]:
    """The admission's held entry of the document at `uri`, recorded as put records the
    one its refusal names; none for an entry refused for another reason."""
    return [entry for entry in admission.held if entry.source_uri == uri][:1]


async def _audited(lane: _Lane, stored: list[_ToWrite]) -> None:
    """Each stored copy's declaration counted, and one audit row for the call: the
    source, how many copies it stored, and the label fields of the first
    `labels.AUDITED_ENTRIES` copies whose label is not computed from the writer's reads
    alone, by the hash of their address: the audit log outlives the documents."""
    if not stored:
        return
    src = lane.turn.src
    for w in stored:
        write_labels.count_stored(turns.WORKER_PUT_BATCH, w.label)
    await audit.emit(
        event_type=turns.WORKER_PUT_BATCH,
        org=src.org,
        namespace=lane.home,
        actor=writer_actor() or "-",
        subject={
            "source_id": src.source_id,
            "stored": len(stored),
            **write_labels.bulk_audit_fields(
                [(address_sha256(w.p.uri), w.label) for w in stored],
                most=write_labels.AUDITED_ENTRIES,
            ),
        },
    )


def _failed(failure: BaseException) -> Result:
    """The result of the entry `failure` stopped: a Loom error's code, reason and wait,
    `DEPENDENCY_RETRY_S` for a dependency's failure (`failures.dependency_of`) that names
    none, and a value the source's policy refuses as its put answers it
    (`turns.secret_refusal`); VALIDATION_FAILED for a window the embedder refused as too
    long; EXTRACTOR_UNAVAILABLE for an extractor that cannot take the document now, with
    the wait it asked for; and INTERNAL_ERROR for anything else, logged by its type
    alone. Each carries its class: `DEPENDENCY_CLASS` for a dependency's failure, and for
    any other the class the same error's body carries over HTTP (`classified`)."""
    if isinstance(failure, SecretRefusedError):
        failure = turns.secret_refusal(failure)
    if isinstance(failure, LoomServerError):
        wait = failure.extra.get("retry_after_s")
        if failures.dependency_of(failure) is not None:
            wait = wait or DEPENDENCY_RETRY_S
            category, retryable = DEPENDENCY_CLASS
        else:
            said = classified(failure.to_detail(), int(failure.status_code))
            category, retryable = str(said["category"]), bool(said["retryable"])
        return Result(
            status="failed",
            error_code=failure.code,
            reason=str(failure.extra.get("reason") or ""),
            retry_after_s=_seconds(wait),
            category=category,
            retryable=retryable,
        )
    if isinstance(failure, EmbedderInputTooLarge):
        return _coded(ValidationError.code, ValidationError.status_code, "too_large")
    if isinstance(failure, extractors.ExtractorUnavailable):
        wait = failure.retry_after_s if isinstance(failure, extractors.ExtractorBusy) else None
        category, retryable = DEPENDENCY_CLASS
        return Result(
            status="failed",
            error_code="EXTRACTOR_UNAVAILABLE",
            retry_after_s=_seconds(wait) or DEPENDENCY_RETRY_S,
            category=category,
            retryable=retryable,
        )
    log.warning("knowledge.source.worker.put_batch: entry failed: %s", type(failure).__name__)
    return _coded(LoomServerError.code, LoomServerError.status_code)


def _refused(code: str, reason: str) -> Result:
    """The result of the entry the bulk write refused alone, which names its error's code
    and reason and no status: classed at the status the error class that declares the code
    answers (`coded_statuses`), as the server's own fault for a code no class declares."""
    return _coded(code, coded_statuses().get(code, LoomServerError.status_code), reason)


def _coded(code: str, status: int, reason: str = "") -> Result:
    """A `failed` result under `code` with no wait, classed as an error with that code
    answered at HTTP `status` is (`error_class`)."""
    category, retryable = error_class(code, status)
    return Result(
        status="failed", error_code=code, reason=reason, category=category, retryable=retryable
    )


def _split() -> Result:
    """The result of the entry a smaller batch would take: the worker sends it and every
    entry after it again in smaller batches. No error a caller sees, so it has no class."""
    return Result(status="failed", error_code="BATCH_SPLIT")


def _seconds(wait: object) -> int:
    """A wait as whole seconds, rounded up; 0 for none."""
    if isinstance(wait, bool) or not isinstance(wait, int | float) or wait <= 0:
        return 0
    return math.ceil(wait)


__all__ = ["handle_knowledge_source_worker_put_batch"]
