"""One ingestion job: the original's bytes to a published document revision.

Stages, each recorded on the job row so `knowledge.ingest_status` shows where
it is:

0. **transcribe**, for an audio or video job: the transcribe worker
   (`server/knowledge/workers/transcribe.py`) streams the upload to the transcriber its
   format is routed to, within the deployment's slots, the namespace's daily audio quota
   and spend share and the length and size bounds (`server/knowledge/app/media.py`),
   checks the transcript it answers with, stores it, books the call and hands the job on
   to the ingest queue, which runs the stages below over the stored transcript;
1. **parse**: read the original and send its bytes to the extractor service its
   format is routed to (`server/knowledge/app/extractors.py`), which returns the
   artifact the server checks as untrusted input; store the artifact JSON as an
   original of its own (content-addressed, like the upload). The server parses no
   format itself but a transcript upload (`.vtt`, `.transcript.json`), which it
   converts as it converts a Zoom recording's (`transcript_upload`) and publishes with
   its turn map;
2. **embed**: cut structural chunks, reuse the stored vector of every chunk
   whose embedding input this namespace already embedded under the same model,
   embed the rest in one batch;
3. **publish**: decide the revision (and check the expected one), record the
   new chunk version (`doc_version`) on the job and insert its chunks, each
   naming that revision; then, under the source's claim (which every write of the
   source takes, `source_claims`), check a cancel and refuse the
   publish when the source changed since the revision was decided, write the
   document row (the switch: revision, format, artifact, parser, coverage) and
   retire the chunks and the dataset snapshots of earlier versions. A table of
   the artifact becomes a typed dataset (`server/knowledge/app/datasets.py`),
   its rows and catalog row written with the chunks, before the claim. The
   claim covers those few statements only, however many chunks and rows the
   source has.

Every slow step runs before anything is published, so a job that fails leaves the
earlier revision serving. Chunks a publish inserted for a document row it never wrote
(an error, a cancel, a cancelled pass, a crash) are retired by the job's retry, its
failure or its next run; a run whose job row is gone deletes the chunk version it saved
as its own clock stamp and sent no document row for, with that version's dataset rows,
and writes no retirement (`_drop_unsent`). The document row names the job that wrote it
(`ingestion_id`), which is how a run tells its own publish, and a job put back to write
a transcript's turn map holds the revision it published on its own row. A job is taken
under a lease, so two workers never run it at once (under the Postgres authority its
row's own, `pg_jobs.JobLease`; otherwise a deployment-wide lease on its id), and re-read
under it, so a cancel (recorded apart from the job's versions,
`ingest_jobs.request_cancel`) or a finished run is seen. Under Postgres a run takes only
a job Postgres holds: once a running job's row is deleted, the run's next read or save
of it, its dataset catalog write, or the read that follows a lease renewal that found no
row, finds it gone and stops it, and no worker runs the copy ClickHouse still holds.
A transient failure (an extractor, store or provider outage) whose dependency is
confirmed down holds the job: back to pending until the hold ends, its attempt given
back unless the run's call reached the service it failed on, an extraction whose body
went out or a transcription that sent its call, which keeps it (`_hold`,
`dependency_holds`). One whose dependency answers puts the job back with a growing
delay until `knowledge_ingest_max_attempts`, and a job that ends there records the
failure's class. Anything else, a source the extractor refuses included, fails the job
with a typed code.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import time
from bisect import bisect_right
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from server.clients._vendor import CredentialRefused, TooLarge, VendorError
from server.core import governance_journal, ifc, leases, org_quota, pg
from server.core.ch import sequential_reads
from server.core.datetimes import to_naive_utc
from server.core.document_formats import MEDIA_FORMATS, SERVER_FORMATS, read_format
from server.core.error_summary import error_summary
from server.core.errors import (
    BACKEND_NOT_NOW,
    AuthInsufficientError,
    BackendUnavailableError,
    ChecksRequiredError,
    DocumentLockedError,
    EmbedTimeoutError,
    HoldsUnreadableError,
    LegalHoldError,
    OverloadedError,
    ProviderUnavailableError,
    QuotaExceededError,
    SecretRefusedError,
    ValidationError,
    caller_text,
)
from server.core.hashing import sha256_document_text
from server.core.instances import fleet_at_cached
from server.core.leases import LeaseLost
from server.core.logging_config import log_value
from server.core.naming import is_mirror_name
from server.core.pg import PostgresUnavailableError
from server.core.pg_lease import PublicationPending
from server.core.shielded import shielded
from server.embedding.embedder import EmbedderExtraMissing, EmbedderKeyMissing
from server.knowledge.app import (
    attribution_optout,
    chunk_writes,
    datasets,
    dependency_checks,
    dependency_holds,
    discussion_writes,
    document_effects,
    document_gate,
    document_rules,
    extractors,
    hidden_reads,
    ingest_jobs,
    legal_holds,
    media_sources,
    private_sync,
    screening,
    source_claims,
    suppression,
    vector_reuse,
    window_settings,
)
from server.knowledge.app import media as app_media
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.app.extractors import (
    ExtractionFailed,
    ExtractorBusy,
    ExtractorUnavailable,
    FormatUnavailable,
    SourceReadFailed,
    SourceSizeMismatch,
    extract,
)
from server.knowledge.domain import (
    failures,
    hidden_text,
    job_routes,
    media,
    provenance,
    source_fields,
    transcript_upload,
    unfurl,
)
from server.knowledge.domain.attribution_optout import OptOut, relabel
from server.knowledge.domain.chunking import (
    Chunk,
    WindowSpec,
    chunk_document,
    embedding_text,
    turn_spans,
)
from server.knowledge.domain.discussion import (
    DiscussionItem,
    ItemMeta,
    TurnMap,
    section_map,
)
from server.knowledge.domain.document_gate import DocumentAdmission
from server.knowledge.domain.document_review import RECHECK_HIDDEN_ACTOR
from server.knowledge.domain.extract.artifact import Artifact, Block, Coverage
from server.knowledge.domain.extract.structural import StructuralChunk, chunk_artifact
from server.knowledge.domain.ingest_states import (
    OPEN_STATES,
    TURN_MAP_RETRYING,
    JobFailed,
    published_waiting,
)
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.domain.sources import json_object
from server.knowledge.store import datasets as datasets_repo
from server.knowledge.store import discussion_turns, held_items, ingestions, pg_datasets, pg_jobs
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentInsertRow, DocumentRow, OlderNotRetired
from server.knowledge.store.ingestions import Lane
from server.knowledge.store.pg_documents import HeadMoved
from server.observability import metrics
from server.observability.otel import traced
from server.settings import settings

if TYPE_CHECKING:
    from server.embedding import Embedder
    from server.knowledge.app.key_outputs import KeyProfile
    from server.knowledge.store.blobs import Stored
    from server.knowledge.store.chunks import ChunkInsertRow

log = logging.getLogger(__name__)

# Under the Postgres authority, the token this task's run took its job with
# (`pg_jobs.take`); every save carries it.
_RUN_TOKEN: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "knowledge_ingest_token", default=None
)
# The (address, chunk version) this task's run saved on its job as its own clock stamp
# and has sent no document row for: the version a run whose job row is gone deletes
# (`_drop_unsent`).
_UNSENT: contextvars.ContextVar[tuple[str, int] | None] = contextvars.ContextVar(
    "knowledge_ingest_unsent", default=None
)

# The lease a job runs under, and the claim a publish of one source runs under.
# A run that gives up on a document insert whose outcome is unknown leaves the job's lease to expire
# instead of releasing it (`Lease.let_expire`), so no worker takes the job before the insert has
# landed or stopped. The run's last `lease.held` check is inside the claimed block, and the lease
# was renewed within JOB_LEASE_S / 2 before it; the send comes within the block's bound of that
# check, so the lease expires at least JOB_LEASE_S / 2 minus the block's bound after the send,
# judged on the lease store's clock. That is past the insert's own bound: its send may start on the
# server up to `rmt_carry._TRANSIT_S` later, run for a claimed statement's server-side limit, and
# commit within `rmt_carry._RELEASE_MARGIN_S`. The rerun reads its outcome from the stored rows.
JOB_LEASE_S = 120.0  # not a setting: renewed while the job runs; it bounds a dead holder
# The first retry waits this long, doubling per attempt.
_RETRY_BASE_S = 5  # not a setting: knowledge_ingest_max_attempts bounds the retries
# The longest wait between attempts, far inside the job row's 30-day TTL.
_RETRY_MAX_S = 3600  # not a setting: a longer outage is the attempts' to ride out

# A store that cannot answer now (down, past its deadline, out of slots), an
# embedder past its deadline, down after its client's retries or without its key or
# package in this process, an extractor that cannot take the source now.
# A Postgres error at the document's commit that may have committed it
# (`outcome_unknown`) stops the run as an uncertain insert does, and the next one
# settles it; one that committed nothing (a lock timeout under an erasure) retries.
_TRANSIENT = (
    *BACKEND_NOT_NOW,
    EmbedTimeoutError,
    ProviderUnavailableError,
    EmbedderKeyMissing,
    EmbedderExtraMissing,
    ExtractorUnavailable,
    PostgresUnavailableError,
    HoldsUnreadableError,
)
# How long a deleted or cancelled job's transcription runs on: its job is read again this
# often while the call runs.
WATCH_S = 15.0  # not a setting: a cut call frees its transcriber this soon
# A save every HEARTBEAT_TICKS reads (a minute), half JOB_LEASE_S, so `ingestions.due` never
# offers a running transcription as stale.
HEARTBEAT_TICKS = 4  # not a setting: tied to JOB_LEASE_S
WATCH_MISSES = 4  # not a setting: reads that may fail in a row before the call is cut
# How often a job whose transcriber's capabilities cannot be read asks for them again.
_ROUTE_WAIT = timedelta(seconds=60)  # not a setting: the capabilities' own cache


class _InsertUncertain(Exception):
    """The document row's insert failed transiently (a client-side timeout
    among them, or the source claim's deadline cutting it off): the row may
    still land. The run leaves the job's lease to expire and stops as a crash
    would, writing nothing more, so the job stays `processing` at its publish
    stage; once the lease has expired its next run settles it as it settles
    any publish that stopped midway. `cause` is the transient error."""

    def __init__(self, cause: Exception) -> None:
        super().__init__(str(cause))
        self.cause = cause


class _AfterRow(Exception):
    """This run's document row was written and a later step failed, for any
    reason (the retire of the earlier version's chunks, the claim's release):
    the publish stands, so the job ends published. `cause` is the error."""

    def __init__(self, revision: int, cause: Exception) -> None:
        super().__init__(str(cause))
        self.revision = revision
        self.cause = cause


class JobGone(Exception):
    """The job's row is gone: deleted while it ran by an erasure of its namespace or
    user, or by a privacy purge of every version of its address. Nothing more is written
    for it, not even its own row."""


@dataclass(frozen=True)
class Parsed:
    artifact: Artifact
    # The document text and the spans of the passages the original hid (`render_text`).
    rendered: hidden_text.Rendered
    # An extraction's structural chunks; a converted transcript's text chunks, which record
    # where they start in its text.
    chunks: Sequence[Chunk | StructuralChunk]
    original_size: int  # the stored original's bytes, for the document row
    # What the required regression suites said of the extracted text (`_admitted`).
    admission: DocumentAdmission
    # The document's title and metadata (JSON): the job's; for a converted transcript the
    # file's own title, else its name, when the ingest named none, with `ingested_format`
    # and the meeting's start as the source date the caller gave none. The title and the
    # description (the job's) are screened (`_parse`).
    title: str
    description: str
    metadata: str
    # The embedder the chunks were counted by, which embeds them (`_vectors`).
    embedder: Embedder
    # A converted transcript's turn map, written beside its document row; None otherwise.
    turn_map: TurnMap | None = None
    # What the namespace's speaker suppression did to a converted transcript (`_suppressed`);
    # None for any other document.
    suppressed: Suppressed | None = None
    # The stored artifact's hash, set once it is stored (`_with_artifact`).
    artifact_sha256: str = ""
    # What the secret screen made of the text (`_screened_artifact`, `_screened_transcript`).
    screened: screening.Screened | None = None

    def held(self) -> frozenset[int]:
        """The indexes of the chunks that hold a held value's placeholder: none is
        embedded."""
        if self.screened is None or not self.screened.held:
            return frozenset()
        marks = self.rendered.marks
        return frozenset(
            i
            for i, c in enumerate(self.chunks)
            if (
                marks.get(c.block_ids[0], ("", ""))[0]
                if isinstance(c, StructuralChunk)
                else _text_mark(c, self.rendered.spans).reason
            )
            == hidden_text.HELD
        )


@dataclass(frozen=True)
class Suppressed:
    """A converted transcript after the speaker suppression of its namespace
    (docs/architecture/speaker-erasure.md): the result, the holds that kept its turns,
    and the ids of the entries applied, which the publish compares under the claim."""

    result: suppression.SuppressionResult
    hold_ids: tuple[int, ...]
    applied: frozenset[str]


_SUPPRESSION_UNREAD = "Loom couldn't read the words kept out after erasures; retry"
_OPTOUT_UNREAD = "Loom couldn't read the namespace's attribution opt-out list; retry"


def _author(job: dict[str, Any]) -> dict[str, str]:
    return {c: str(job[c]) for c in datasets_repo.AUTHOR}


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def _current(job: dict[str, Any]) -> dict[str, Any]:
    """The job's row as it is now; JobGone once it has been deleted. A job
    Postgres holds is read under the run's token: LeaseLost once another run took it,
    so a run that lost the job acts on nothing of the run that has it."""
    key = (job["org"], job["namespace"], job["ingestion_id"])
    token = _RUN_TOKEN.get()
    if token is None:
        current = await ingestions.get_ingestion(*key)
        if current is None:
            raise JobGone(job["ingestion_id"])
        return current
    read = await pg_jobs.read(*key, token)
    if read == "gone":
        raise JobGone(job["ingestion_id"])
    if read == "taken":
        raise LeaseLost(f"knowledge-ingest:{job['ingestion_id']}")
    return read


async def _save(job: dict[str, Any], **fields: Any) -> dict[str, Any]:
    """A new version of the job row; only the worker that holds the job's lease writes
    them. The chunk version a publish recorded is kept: a caller's copy of the row may
    predate it. A deleted job is not written again (JobGone). A job Postgres
    holds is saved under the run's token, and one another run took since is not written
    (LeaseLost). A job an earlier build queued with no route format is saved with the
    one its run reads, so the queue leaves it out while its route is held."""
    current = await _current(job)
    fields.setdefault("doc_version", current["doc_version"])
    fields.setdefault("route_format", job.get("route_format") or job_routes.route_format(job))
    row = ingestions.ingestion_row(job, **fields)
    token = _RUN_TOKEN.get()
    if token is None:
        await ingestions.insert_ingestion(row)
        return row
    outcome = await pg_jobs.save(row, token)
    if outcome == "gone":
        raise JobGone(job["ingestion_id"])
    if outcome == "taken":
        raise LeaseLost(f"knowledge-ingest:{job['ingestion_id']}")
    return row


async def _cancelled(job: dict[str, Any]) -> bool:
    return await ingest_jobs.cancel_requested(job["org"], job["namespace"], job["ingestion_id"])


async def _own_publish(job: dict[str, Any]) -> int | None:
    """The revision this job published (an earlier run that stopped after its
    document row), whatever has been written to the source since; None when it
    published nothing. A job waiting to write its turn map saved it on its row with that
    state (`_map_later`), the row `take_and_run` read under the lease; any other job's
    is read from a document row that names it."""
    if published_waiting(job):
        return int(job["revision"])  # a merge may fold its document row into a later write's
    return await documents_repo.revision_by_ingestion(
        job["org"], job["namespace"], job["source_uri"], job["ingestion_id"]
    )


async def _retire_unpublished(job: dict[str, Any]) -> None:
    """Retire the chunk version the job last recorded, for a document row it
    never wrote: search must not serve a revision that was not published. Its
    callers know the row was not written: a run that failed before its own
    insert returned, or one `take_and_run` found unsettled. Only this job's own
    chunk version is touched, under its lease; retiring it again is a no-op."""
    from server.knowledge.store import chunks as chunks_repo

    version = int((await _current(job))["doc_version"])
    if not version:
        return
    with governance_journal.not_journalled("knowledge.reingest"):
        await chunks_repo.mark_doc_superseded(
            job["org"], job["namespace"], job["source_uri"], only_version=version
        )
        await datasets_repo.forget(job["org"], job["namespace"], [job["source_uri"]], only=version)


async def _save_version(job: dict[str, Any], version: int, over: int) -> dict[str, Any]:
    """The job saved at the publish stage with the chunk version its run inserts next.
    A version above one past `over`, the version of the row this run read, is the run's
    own clock stamp, which another writer's chunks carry only when its clock read the
    same nanosecond or the row it read is numbered one below: it is noted for this
    task, and deleted by this run once the job's row is gone. One past `over` is a
    number another writer that read the same row takes too, so it is not noted: while
    the job's row is there, a run that stops after it is retired by its retry, its
    failure or its next run, as any version is."""
    saved = await _save(job, stage=ingestions.PUBLISH, doc_version=version)
    _UNSENT.set((job["source_uri"], version) if version > over + 1 else None)
    return saved


async def _drop_unsent(job: dict[str, Any]) -> None:
    """Delete the chunk version this run saved as its own clock stamp and sent no
    document row for, with the version's dataset rows: the job's row is gone, so
    nothing retires it later. Deleted, not retired: a retirement is a row of the
    address, and a deleted job writes none. Raises nothing but a cancel of its task,
    which leaves both deletes running to their end: the run ends as its job's
    deletion ended it."""
    unsent = _UNSENT.get()
    if unsent is None:
        return
    await shielded(_delete_unsent(job, *unsent), name="knowledge.ingest.unsent_version")


async def _delete_unsent(job: dict[str, Any], uri: str, version: int) -> None:
    """`_drop_unsent`'s two deletes, bound by the org and namespace the job was taken by:
    one's failure is logged and does not skip the other."""
    from server.knowledge.store import chunks as chunks_repo

    org, ns, job_id = job["org"], job["namespace"], job["ingestion_id"]
    # The job's row is gone: each warning names the scope and the version beside its id.
    try:
        with governance_journal.not_journalled("knowledge.reingest"):
            await chunks_repo.delete_versions(org, ns, [(uri, version)])
    except Exception as e:  # noqa: BLE001 — the run ends as a deleted job's whatever this does
        log.warning(
            "knowledge_ingest: job %s of %s/%s: the delete of its chunk version %d failed: %s",
            job_id,
            log_value(org),
            log_value(ns),
            version,
            error_summary(e),
        )
    try:
        await datasets_repo.forget(org, ns, [uri], only=version)
    except Exception as e:  # noqa: BLE001 — the run ends as a deleted job's whatever this does
        log.warning(
            "knowledge_ingest: job %s of %s/%s: the delete of the dataset rows of its chunk"
            " version %d failed: %s",
            job_id,
            log_value(org),
            log_value(ns),
            version,
            error_summary(e),
        )


async def _gone(job: dict[str, Any]) -> bool:
    """Whether the job's row is gone, read once after a lost lease: under the
    Postgres authority a renewal that finds no row loses the lease. Under the
    ClickHouse authority the read is sequentially consistent, since it decides a
    delete."""
    try:
        with sequential_reads():
            await _current(job)
    except JobGone:
        return True
    except LeaseLost:
        return False
    except Exception as e:  # noqa: BLE001 — a lost lease ends the run whatever this read does
        log.warning(
            "knowledge_ingest: job %s: its row was not read after its lease was lost: %s",
            job["ingestion_id"],
            error_summary(e),
        )
    return False


async def _deleted(job: dict[str, Any]) -> None:
    """End the run of a job whose row is gone: the chunk version it saved as its own
    clock stamp and sent no document row for is deleted, and the deletion is logged."""
    await _drop_unsent(job)
    log.info("knowledge_ingest: job %s was deleted while it ran", job["ingestion_id"])


async def _end(
    job: dict[str, Any],
    state: str,
    code: str,
    message: str,
    *,
    failure_class: str = "item",
    **fields: Any,
) -> str:
    """End a job that publishes nothing: failed (an item failure unless the caller says
    otherwise) or cancelled, with `message`, or a source media job's fixed text
    (`_told`), and any other column in `fields`."""
    await _retire_unpublished(job)
    await _save(
        job,
        state=state,
        error_code=code,
        error_message=_told(job, code, message)[:2000],
        failure_class=failure_class if state == "failed" else "",
        **fields,
    )
    return state


# A source media job's message for a code with no text of its own (`_told`).
_SOURCE_TEXT = {
    "retrying": "a read or a service failed; the job is tried again",
    "retries_exhausted": "the job failed on each of its attempts",
    "cancelled": "the job was cancelled",
    "internal": "the job failed on an unexpected error",
}
_SOURCE_FAILED_TEXT = "the job failed; its code says why"
# A held source media job's message when the service it waits for is not its extractor
# (`_hold`): a hold is no end, so `_told` never serves it.
_SOURCE_HELD_TEXT = "a service the job needs is unavailable; the job waits for it"


def _source_ref(job: dict[str, Any]) -> media.MediaSourceRef | None:
    """The source item a source media job transcribes; None for an upload's job, any job
    that is not audio or video, and a media record no build wrote."""
    if str(job.get("format") or "") not in MEDIA_FORMATS:
        return None
    try:
        return app_media.media_job(job).source
    except ValueError:
        return None


def _told(job: dict[str, Any], code: str, message: str) -> str:
    """The message a job stores with `code`: `message`, except a source media job's, which
    is the code's fixed text (`media.CODE_TEXT`), since a store client's message can name
    a file or a meeting and `knowledge.ingest_status` serves the message to every viewer of
    the job's namespace. The bound codes' texts hold only numbers and setting names."""
    if code in media.BOUND_CODES or _source_ref(job) is None:
        return message
    return media.CODE_TEXT.get(code) or _SOURCE_TEXT.get(code, _SOURCE_FAILED_TEXT)


async def _overtaken(job: dict[str, Any]) -> bool:
    """A run of this job stopped mid-publish (a cancelled pass, a crash: the job
    is still `processing` at the publish stage, which is saved with its chunk
    version, the version its document row takes), and a later write of the
    source has landed since (a text write, a metadata edit or a delete).
    Whether the job's row landed before that write cannot be told once a merge
    has folded the row away, so a rerun cannot publish without perhaps putting
    this job's older file over the later write. A pending job is not judged: one a
    failure put back never published, and one waiting to write its turn map has its
    revision on its row (`_own_publish`). Nor is one stopped before it published."""
    # not served: a write's prior row; the write serves no text
    version = int(job["doc_version"])
    if job["state"] != "processing" or job["stage"] != ingestions.PUBLISH or not version:
        return False
    doc = await documents_repo.get_one(
        job["org"], job["namespace"], job["source_uri"], include_superseded=True
    )
    return doc is not None and doc.version > version


async def _finish_published(job: dict[str, Any], revision: int, *, counted: bool) -> str:
    """End a job whose document row landed but whose run did not finish (it
    stopped before its last save, or failed after the row): write a converted
    transcript's turn map when its revision has none (`_map_published`, which may put
    the job back to wait for it), retire the earlier versions' chunks it may not have
    reached, and record the revision. Nothing is published again. `counted`: this run
    already spent its attempt (`run` saves the attempt before any work; a run that only
    finishes an earlier one's publish saves none)."""
    from server.knowledge.store import chunks as chunks_repo

    if _transcript_job(job) and (waiting := await _map_published(job, revision, counted=counted)):
        return waiting
    org, ns, uri = job["org"], job["namespace"], job["source_uri"]
    if int(job["doc_version"]):
        with governance_journal.not_journalled("knowledge.reingest"):
            await chunks_repo.mark_doc_superseded(
                org, ns, uri, before_version=int(job["doc_version"])
            )
            await datasets_repo.forget(org, ns, [uri], before=int(job["doc_version"]))
    complete = json.loads(job["coverage"] or "{}").get("complete", True)
    state = "ready" if complete else "partial"
    await _save(
        job,
        state=state,
        stage="",
        revision=revision,
        chunks=await chunks_repo.count_version(org, ns, uri, int(job["doc_version"])),
        error_code="",
        error_message="",
        failure_class="",
    )
    return state


def _transcript_job(job: dict[str, Any]) -> bool:
    """Whether the job converted a transcript, an uploaded one or an audio or video job's:
    its row's `format`, which the run saves at its embed stage before any document row, as
    the conversion found it (by the request's format, else the file's name or media type;
    an older build's job names none)."""
    return str(job.get("format") or "") in (transcript_upload.FORMAT, *MEDIA_FORMATS)


def _spent(job: dict[str, Any], counted: bool) -> int:
    """The attempts the job has spent with this run's."""
    return int(job["attempts"]) + (0 if counted else 1)


async def _map_published(job: dict[str, Any], revision: int, *, counted: bool) -> str | None:
    """Write the turn map of a published transcript revision that has none: converted
    again from the original at the threshold set now, relabelled by the opt-out list and
    screened again, over the stored text when the conversion reproduces it, else at
    `section` precision. None once the map is in, the head has moved on (a later write
    owns the source), or the map is given up (logged; the revision reads `section`);
    `pending` while a transient failure leaves attempts, or while an audio or video job's
    opt-out list is unread (`_map_later`). Raises nothing but JobGone, LeaseLost and what
    is no Exception."""
    org, ns, uri = job["org"], job["namespace"], job["source_uri"]
    try:
        # One block: a lagging replica that answered no map would have it written again at
        # its key, at a later version.
        with sequential_reads():
            if await discussion_turns.has_turn_map(org, ns, uri, revision):
                return None
            # not served: the published row the map is written against, its text compared
            head = await documents_repo.get_one(org, ns, uri)
        if head is None or head.revision != revision:
            return None
        c, title = await _convert_original(job)
        kept, _ = await _suppressed(job, c, title)
        # Relabelled as the publish relabelled its text, from one read of the list: an
        # audio or video job's people are in its map alone, which no text compare tests.
        optout = await _optout(job)
        item, _ = relabel(kept.result.item, optout)
        c = _relabelled(job, c, title, optout)
        turn_map = await _stored_map(job, head.content, c, item)
        await discussion_writes.record_turn_map(head, turn_map, strict=True)
        return None
    except (JobGone, LeaseLost):
        raise
    except app_media.Waiting as w:
        return await _map_later(job, revision, w.wait, counted=counted)
    except _TRANSIENT as e:
        if _spent(job, counted) < settings.knowledge_ingest_max_attempts:
            return await _map_later(job, revision, e, counted=counted)
        code = "turn_map_retries_exhausted"
    except Exception as e:  # noqa: BLE001 — a published document's job must end; only its map is lost
        code = f"turn_map_failed: {type(e).__name__}"
    log.warning(
        "knowledge_ingest: job %s published without its turn map: %s", job["ingestion_id"], code
    )
    return None


async def _stored_map(
    job: dict[str, Any], stored: str, c: transcript_upload.Converted, item: DiscussionItem
) -> TurnMap:
    """The map of whichever conversion reproduces the stored text once screened as its
    publish screened it (`_screened_transcript`), carried onto the screened text: the
    suppressed one (`item`), or the whole one when a hold kept the turns at its publish
    and has been released since; else `section` precision, never ranges that miss the
    stored text. The wait rows of held turns were written ahead of the row
    (`_suppression_unchanged`)."""
    maps = {item.text: item.turn_map}
    maps.setdefault(c.text, c.turn_map)  # screened once when the two texts are the same
    for text, turn_map in maps.items():
        screened = await _screened_transcript(job, text, "")
        if screened.content == stored:
            return screened.edits.turn_map(turn_map)
    return section_map(
        kind="meeting", item_type="meeting_transcript", item_time=c.turn_map.item_time
    )


async def _map_later(
    job: dict[str, Any], revision: int, why: Exception | app_media.Wait, *, counted: bool
) -> str:
    """Put a published transcript's job back to wait for its map's next attempt: after a
    transient failure (`why` the error), after the delay `_retry_or_fail` takes, this
    attempt counted; after a wait (an audio or video job's opt-out list unread), until its
    time with the attempt refunded. The revision stays published and served (no chunk is
    retired) and a cancel cannot take it back; the next run reaches `_finish_published`
    with the revision saved here (`_own_publish`), which no merge of a later write's
    document row hides."""
    spent = _spent(job, counted)
    if isinstance(why, app_media.Wait):  # no failure: the attempt is refunded
        attempts, due, text = spent - 1, why.until, media.WAIT_TEXT[why.code]
    else:  # caller_text: a store error's own text can name a statement
        attempts, due, text = spent, _due_after(spent), caller_text(why)
    await _save(
        job,
        state="pending",
        revision=revision,
        attempts=attempts,
        error_code=TURN_MAP_RETRYING,
        error_message=text,
        next_attempt_at=due,
    )
    return "pending"


def render_text(artifact: Artifact) -> hidden_text.Rendered:
    """The document text `knowledge.get` serves for a parsed source: its blocks
    in order, a heading as Markdown so the text keeps its structure; with the spans
    of the blocks the original hid (`hidden_text.join_parts`)."""
    parts = []
    for b in artifact.blocks:
        mark = hidden_text.block_mark(artifact.format, b.attrs, b.locator)
        parts.append(hidden_text.Part(_block_text(b), *(mark or ("", "")), key=b.id))
    return hidden_text.join_parts(parts)


def _block_text(b: Block) -> str:
    return f"{'#' * max(1, min(b.depth, 6))} {b.text}" if b.type == "heading" else b.text


async def _screened_artifact(
    job: dict[str, Any], artifact: Artifact
) -> tuple[Artifact, screening.ArtifactScreen]:
    """`screening.screen_artifact` of the job's extraction; JobFailed `secret_refused` when
    the policy refuses it. A detector failure before every replica can hold the text is
    OverloadedError, which the job retries as any transient failure."""
    try:
        return await screening.screen_artifact(
            job["org"], job["namespace"], job["source_uri"], artifact
        )
    except SecretRefusedError as e:
        raise _secret_refused() from e


async def _screened_transcript(job: dict[str, Any], text: str, title: str) -> screening.Screened:
    """A converted transcript's text and title screened as a write's are; JobFailed
    `secret_refused` when the policy refuses it."""
    try:
        return await screening.screen_text(
            org=job["org"],
            namespace=job["namespace"],
            source_uri=job["source_uri"],
            content=text,
            title=title,
            description="",
        )
    except SecretRefusedError as e:
        raise _secret_refused() from e


def _secret_refused() -> JobFailed:
    return JobFailed(
        "secret_refused",
        "the file holds a credential-shaped value and the secret policy refuses it",
    )


def _text_mark(
    c: Chunk, spans: Sequence[hidden_text.HiddenSpan], visible: Sequence[str] = ()
) -> hidden_text.ChunkMark:
    """The mark of a converted transcript's chunk: by the screen's spans its text overlaps."""
    (mark,) = hidden_text.chunk_marks([(c.char_start, c.char_start + len(c.text))], spans, visible)
    return mark


async def _original(job: dict[str, Any]) -> bytes:
    """The job's uploaded original; JobFailed `original_gone` once it is no longer stored."""
    data = await _stored(job, job["sha256"])
    if data is None:
        raise JobFailed("original_gone", media.CODE_TEXT["original_gone"])
    return data


async def _stored(job: dict[str, Any], sha: str) -> bytes | None:
    """The bytes the job's namespace stores under `sha`; None once they are no longer
    stored."""
    from server.knowledge.store import blobs

    org, ns = job["org"], job["namespace"]
    # The writer's replica wrote the row, and a worker on any replica may take the job as
    # soon as it is queued.
    with sequential_reads():
        stored = await blobs.locate(org, ns, sha)
        return await blobs.read(org, ns, sha, stored=stored) if stored is not None else None


async def _extract(job: dict[str, Any]) -> tuple[Artifact, int]:
    """The job's original sent to the extractor service its format is routed to: the
    artifact it returned, checked, and the original's size in bytes. An audio or video job
    with no transcript, which a build that does not transcribe queued with no format of its
    own, fails `unsupported_format` before its original is read: media goes only to the
    transcribe worker."""
    opts = json.loads(job["options"] or "{}")
    declared = str(opts.get("format") or "")
    if read_format(job["filename"], job["content_type"], declared) in MEDIA_FORMATS:
        raise JobFailed("unsupported_format", media.UNQUEUED_TEXT)
    data = await _original(job)
    # Options go to the extractor only when set: one that does not take an
    # option refuses it, even an empty one.
    passed = {k: str(opts[k]) for k in ("encoding", "sql_dialect") if opts.get(k)}
    try:
        artifact = await extract(
            data,
            name=job["filename"],
            media_type=job["content_type"],
            declared_format=declared,
            options=passed,
        )
    except ExtractionFailed as e:  # the source, not the service: retrying cannot help
        raise JobFailed(e.code, str(e)) from e
    except FormatUnavailable as e:  # the deployment's extractors, which retries do not change
        raise JobFailed("format_unavailable", str(e)) from e
    return artifact, len(data)


def _server_converts(job: dict[str, Any]) -> bool:
    """Whether the server converts the job's file itself: an audio or video job's stored
    transcript, or a file of `SERVER_FORMATS` by its declared format, else its name, else
    its media type, so a job an older build queued with no format converts by its name."""
    if job.get("transcript_sha256"):
        return True
    declared = str(json.loads(job["options"] or "{}").get("format") or "")
    # '' for a name refused where an extractor is asked (`unsupported_format`)
    return read_format(job["filename"], job["content_type"], declared) in SERVER_FORMATS


def _converted(job: dict[str, Any], data: bytes) -> tuple[transcript_upload.Converted, str]:
    """The job's transcript converted at the threshold set now, and the document's title:
    the job's, or when the ingest named none (`handle_knowledge_ingest` leaves it empty)
    the file's own, else its name. JobFailed `transcript_invalid` names what breaks the
    format."""
    try:
        c, own = transcript_upload.convert(
            data,
            name=job["filename"],
            media_type=job["content_type"],
            threshold=settings.knowledge_transcript_low_confidence,
        )
    except transcript_upload.TranscriptInvalid as e:
        raise JobFailed("transcript_invalid", str(e)) from e
    return c, job["title"] or own or job["filename"]


async def _convert_original(job: dict[str, Any]) -> tuple[transcript_upload.Converted, str]:
    """`_converted` of the job's original, or of an audio or video job's stored transcript
    (`_media_converted`), off the event loop: a file of 50,000 turns is seconds of work."""
    if job.get("transcript_sha256"):
        t = await _media_converted(job)
        return t.converted, t.title
    data = await _original(job)
    return await asyncio.to_thread(_converted, job, data)


@dataclass(frozen=True)
class _MediaTranscript:
    """An audio or video job's stored transcript, laid out (`_media_converted`)."""

    converted: transcript_upload.Converted
    title: str
    size: int  # the stored transcript's bytes
    fmt: str
    by: media.TranscribedBy
    coverage: Coverage  # the decoded seconds, all extracted, and what the transcript lost

    def artifact(self, c: transcript_upload.Converted) -> Artifact:
        """The extraction record of `c`, this transcript as screened."""
        return media.artifact_of(c, coverage=self.coverage, fmt=self.fmt, by=self.by)


async def _media_converted(job: dict[str, Any]) -> _MediaTranscript:
    """An audio or video job's stored transcript laid out with its turn map: the people,
    start and link the uploader's options name (a transcriber names none), its title the
    job's, else the file's name. JobFailed `transcript_gone` once it is no longer stored."""
    data = await _stored(job, job["transcript_sha256"])
    if data is None:
        raise JobFailed("transcript_gone", media.CODE_TEXT["transcript_gone"])
    record = app_media.media_job(job)
    if record.transcribed_by is None:
        raise ValueError("a transcribed job names its transcriber")
    opts = media.parse_media_options(json.loads(job["options"] or "{}").get("transcription") or {})

    def converted() -> transcript_upload.Converted:
        upload = replace(
            transcript_upload.parse_transcript_json(data),
            participants=opts.participants,
            started_at=opts.started_at,
            recording_link=opts.recording_link,
        )
        return media.media_turn_map(upload, threshold=settings.knowledge_transcript_low_confidence)

    try:
        c = await asyncio.to_thread(converted)
    except transcript_upload.TranscriptInvalid as e:
        raise JobFailed("invalid_artifact", f"{media.CODE_TEXT['invalid_artifact']}: {e}") from e
    return _MediaTranscript(
        converted=c,
        title=job["title"] or job["filename"],
        size=len(data),
        fmt=str(job["format"]),
        by=record.transcribed_by,
        coverage=media.coverage_of(record.seconds or 0.0, record.transcribed_by.lost),
    )


def _transcript_metadata(job: dict[str, Any], turn_map: TurnMap) -> str:
    """The job's metadata (JSON) with what makes its document a meeting transcript
    (`ingested_format`), and the meeting's start as its source date when the caller gave
    none. Uploads belong to no source, so no source retention reads that date."""
    metadata = json_object(job["metadata"])
    metadata["ingested_format"] = transcript_upload.FORMAT
    # Only a transcriber's transcript names one: an uploaded file's claim is dropped.
    by = app_media.media_job(job).transcribed_by if job.get("transcript_sha256") else None
    if by is None:
        metadata.pop(media.TRANSCRIBED_BY_KEY, None)
    else:
        metadata[media.TRANSCRIBED_BY_KEY] = media.transcribed_by_json(by)
    if turn_map.item_time is not None and not metadata.get(source_fields.DATE_KEY):
        metadata[source_fields.DATE_KEY] = turn_map.item_time.isoformat()
    return json.dumps(metadata, sort_keys=True)


def _spec(
    job: dict[str, Any], text: str, title: str, metadata: str, embedder: Embedder
) -> WindowSpec:
    """How the job's `text` is windowed, in `embedder`'s tokens: by the shape of the
    document row it publishes (`window_settings.stored_shape`), with `title` and
    `metadata`, the job's description and the file name and media type it serves."""
    _, content_type, filename = _served_original(job)
    row = {
        "source_uri": job["source_uri"],
        "title": title,
        "description": job["description"],
        "blob_content_type": content_type,
        "original_filename": filename,
        "metadata": metadata,
    }
    return window_settings.window_spec(text, window_settings.stored_shape(row), embedder)


async def _parse_transcript(job: dict[str, Any]) -> Parsed:
    """A transcript upload, or an audio or video job's stored transcript, converted by the
    server, never sent to an extractor: its text laid out as a Zoom recording's, chunked as
    one (`chunk_document`, whose chunks record where they start in the text) in windows
    snapped to its turns, with its turn map. Its windows are planned in a worker thread:
    counting tokens must not hold the event loop."""
    from server.embedding import get_embedder

    artifact_of: Callable[[transcript_upload.Converted], Artifact]
    if job.get("transcript_sha256"):
        t = await _media_converted(job)
        c, title, artifact_of, size = t.converted, t.title, t.artifact, t.size
    else:
        data = await _original(job)
        c, title = await asyncio.to_thread(_converted, job, data)
        artifact_of, size = transcript_upload.artifact, len(data)
    kept, suppress = await _suppressed(job, c, title)
    if kept.result.entries:
        item = kept.result.item
        turns = c.turns - kept.result.dropped
        c, title = replace(c, text=item.text, turn_map=item.turn_map, turns=turns), item.title
    c = await _opted_out(job, c, title)
    if not c.text:
        raise JobFailed("no_text", "the transcript holds no turn with text")
    await _refuse_kept_out(job, title, c.text, suppress)
    del suppress  # the whole list is not held while the text is chunked and embedded
    screened = await _screened_transcript(job, c.text, title)
    c = replace(c, text=screened.content, turn_map=screened.edits.turn_map(c.turn_map))
    title = screened.title
    artifact = artifact_of(c)
    rendered = replace(render_text(artifact), spans=screened.spans)
    assert rendered.content == c.text, "a converted transcript's artifact renders its text"
    admission = await _admitted({**job, "title": title}, c.text)
    metadata = _transcript_metadata(job, c.turn_map)
    embedder = get_embedder()
    spec = _spec(job, c.text, title, metadata, embedder)
    chunks = await asyncio.to_thread(
        chunk_document,
        c.text,
        spec=spec,
        apart=[(sp.start, sp.end) for sp in screened.spans],
        turns=turn_spans(c.turn_map),
        max_chunks=settings.knowledge_ingest_max_chunks,
    )
    parsed = Parsed(
        artifact=artifact,
        rendered=rendered,
        chunks=chunks,
        original_size=size,
        admission=admission,
        title=title,
        description=job["description"],
        metadata=metadata,
        embedder=embedder,
        turn_map=c.turn_map,
        suppressed=kept,
        screened=screened,
    )
    return await _with_artifact(job, parsed)


def _item(job: dict[str, Any], c: transcript_upload.Converted, title: str) -> DiscussionItem:
    """A converted transcript as the discussion item the speaker suppression reads: an
    upload's address is its source URI, as the saga's is."""
    uri, tm = job["source_uri"], c.turn_map
    meta = ItemMeta(
        item_id=uri,
        address=uri,
        item_type=tm.item_type,
        item_time=tm.item_time,
        title=title,
        topic=tm.topic,
    )
    return DiscussionItem(meta, title, c.text, tm, {})


async def _suppressed(
    job: dict[str, Any], c: transcript_upload.Converted, title: str
) -> tuple[Suppressed, suppression.Suppressor]:
    """`c` after the speaker suppression of the job's namespace: the turns of each person
    a speaker erasure erased there removed, unless a hold there covers the document, whose
    turns are kept for its release to erase; and the suppressor, which the keep-out
    content test applies too. BackendUnavailableError (retried) when the entries or the
    holds cannot be read: an upload is never stored unsuppressed."""
    org, ns = job["org"], job["namespace"]
    try:
        suppress = await suppression.suppressor(org, ns)
        held = await legal_holds.held_set(org, ns)
        result, hold_ids = await suppression.apply_held(
            suppress, _item(job, c, title), org=org, namespace=ns, held=held
        )
    except (suppression.SuppressionUnreadable, HoldsUnreadable) as e:
        raise BackendUnavailableError(_SUPPRESSION_UNREAD, operation="knowledge.ingest") from e
    return Suppressed(result, hold_ids, suppression.applied_ids(suppress)), suppress


async def _optout(job: dict[str, Any]) -> OptOut:
    """The job's namespace's attribution opt-out list. BackendUnavailableError (retried)
    when it cannot be read: an upload is never stored naming a person the list may hold.
    An audio or video job waits instead (`app_media.Waiting`), its attempt refunded: a
    paid transcript is never failed for a list that is down."""
    try:
        return await attribution_optout.read(job["org"], job["namespace"])
    except attribution_optout.OptOutUnreadable as e:
        if job["format"] in MEDIA_FORMATS:
            wait = app_media.Wait(media.Waits.OPTOUT_UNREADABLE, _now() + app_media.MIN_WAIT)
            raise app_media.Waiting(wait) from e
        raise BackendUnavailableError(
            _OPTOUT_UNREAD, operation="knowledge.ingest", reason=e.reason
        ) from e


def _relabelled(
    job: dict[str, Any], c: transcript_upload.Converted, title: str, optout: OptOut
) -> transcript_upload.Converted:
    """`c` with each person on `optout` read as `Participant`, their name and email out of
    its participants."""
    before = _item(job, c, title)
    item, _ = relabel(before, optout)
    return c if item is before else replace(c, text=item.text, turn_map=item.turn_map)


async def _opted_out(
    job: dict[str, Any], c: transcript_upload.Converted, title: str
) -> transcript_upload.Converted:
    """`c`, after the speaker suppression, relabelled by the job's namespace's attribution
    opt-out list (`_optout`)."""
    return _relabelled(job, c, title, await _optout(job))


async def _refuse_kept_out(
    job: dict[str, Any], title: str, text: str, suppress: suppression.Suppressor | None = None
) -> None:
    """JobFailed `suppressed` when a keep-out entry of the job's namespace holds this
    version (a person erasure there erased the document at the job's address whole, and
    its title or text writes one of the person's forms), before anything is chunked or
    embedded: tested with `suppress`, the namespace's suppressor a transcript's conversion
    read, else with one read of the entries that erased the address.
    BackendUnavailableError (retried) when the entries cannot be read."""
    org, ns, uri = job["org"], job["namespace"], job["source_uri"]
    try:
        entry = await (
            suppress.kept_out_by(uri, title, text)
            if suppress is not None
            else suppression.kept_out_by_store(org, ns, uri, title, text)
        )
    except suppression.SuppressionUnreadable as e:
        raise BackendUnavailableError(_SUPPRESSION_UNREAD, operation="knowledge.ingest") from e
    if entry is not None:
        raise JobFailed(
            "suppressed",
            f"keep-out entry {entry.entry_id} of a person erasure holds this document: the"
            " erasure removed the document at this source, and this text still names the"
            " person",
        )


async def _suppression_unchanged(job: dict[str, Any], kept: Suppressed) -> None:
    """Under the source's claim, before the row: BackendUnavailableError (retried) when the
    namespace's speaker suppression entries are not those the conversion applied, or cannot
    be read; else the wait rows for the turns a hold kept, written ahead of the row."""
    org, ns, uri = job["org"], job["namespace"], job["source_uri"]
    try:
        now = await suppression.entry_ids(org, ns)
    except suppression.SuppressionUnreadable as e:
        raise BackendUnavailableError(_SUPPRESSION_UNREAD, operation="knowledge.ingest") from e
    if now != kept.applied:
        raise BackendUnavailableError(
            "a speaker erasure started while this upload was converted; retry",
            operation="knowledge.ingest",
        )
    await suppression.record_held(org, ns, uri, kept.result, hold_ids=kept.hold_ids, source_name="")


async def _with_artifact(job: dict[str, Any], parsed: Parsed) -> Parsed:
    """`parsed` with its artifact stored as an original of its own (content-addressed,
    like the upload), once its chunks are known to fit: JobFailed `no_text` or
    `too_large` otherwise (chunking stopped past the cap, so it names no count)."""
    from server.knowledge.store import blobs

    if not parsed.chunks:
        raise JobFailed("no_text", "the file holds no text to index")
    if len(parsed.chunks) > (cap := settings.knowledge_ingest_max_chunks):
        raise JobFailed(
            "too_large", f"more than the {cap} chunks this deployment publishes per source"
        )
    await _current(job)  # a deleted job stores no extracted text
    sha = await blobs.put(
        job["org"], job["namespace"], parsed.artifact.to_json(), uploader=str(job["user_id"])
    )
    return replace(parsed, artifact_sha256=sha)


async def _parse(job: dict[str, Any]) -> Parsed:
    """The job's file as the document it publishes: converted by the server when it is
    a transcript (`_server_converts`), else extracted by the service its format is
    routed to."""
    from server.embedding import get_embedder

    # Neither is chunked, so a value in one is masked, never held, as a write's are; what
    # follows (the gate's digest, the windows, the row) reads them screened.
    title, description = await screening.masked_all([job["title"], job["description"]])
    job = {**job, "title": title, "description": description}
    if _server_converts(job):
        return await _parse_transcript(job)
    artifact, size_bytes = await _extract(job)
    if not artifact.coverage.complete and not job["allow_partial"]:
        raise JobFailed(
            "incomplete_extraction",
            f"{artifact.coverage.extracted} of {artifact.coverage.total} {artifact.coverage.unit}"
            " extracted; ingest with allow_partial to publish it anyway",
        )
    artifact, screened = await _screened_artifact(job, artifact)
    rendered = render_text(artifact)
    await _refuse_kept_out(job, job["title"], rendered.content)
    admission = await _admitted(job, rendered.content)
    embedder = get_embedder()
    spec = _spec(job, rendered.content, job["title"], job["metadata"], embedder)
    chunks = await asyncio.to_thread(
        chunk_artifact, artifact, spec=spec, max_chunks=settings.knowledge_ingest_max_chunks
    )
    parsed = Parsed(
        artifact=artifact,
        rendered=rendered,
        chunks=chunks,
        original_size=size_bytes,
        admission=admission,
        title=job["title"],
        description=job["description"],
        metadata=job["metadata"],
        embedder=embedder,
        screened=screened.joined(rendered.content, rendered.starts),
    )
    return await _with_artifact(job, parsed)


async def _admitted(job: dict[str, Any], content: str) -> DocumentAdmission:
    """The admission of the text the job would publish, read once the text exists and
    before it is chunked, its artifact stored or anything embedded.
    JobFailed("checks_required"), with the refusal's sentence, when a required
    regression suite holds it: the op answered its job before the text existed, so the
    job's status carries the refusal. The sentence stored is the narrowed one, with no
    state of the suite: the status op serves it to every reader of the job."""
    digest = sha256_document_text(f"{job['title']}\n{content}")
    try:
        return await document_gate.require(job["org"], job["namespace"], job["source_uri"], digest)
    except ChecksRequiredError as e:
        raise JobFailed(
            "checks_required", ChecksRequiredError(e.held, narrowed=True).message
        ) from e


async def _vectors(
    job: dict[str, Any], inputs: list[str], embedder: Embedder, *, live: bool
) -> tuple[list[list[float]], int]:
    """A vector per embedding input by `embedder`, the one that counted its windows, and
    how many were reused: an input the namespace's live chunks hold under that model keeps
    its stored vector (`vector_reuse.embed_reusing`), read at the source's address when it
    holds a `live` document and, in a mirror, at the other sources' copies of the item.
    Each window fits the embedder's limit by its own count, so none is cut."""
    from server.core.vectors import codes_state

    await codes_state.refuse_width("chunks", embedder.dim)
    got = await vector_reuse.embed_reusing(
        job["org"],
        job["namespace"],
        embedder,
        inputs,
        source_uris=[job["source_uri"]] if live else [],
        copies_of=[job["source_uri"]],
        path="ingest",
    )
    return got.vectors, got.reused


def _revision_for(job: dict[str, Any], prior: DocumentRow | None) -> int:
    """The revision this publish takes over the source's latest row `prior`, or
    JobFailed("revision_conflict") when the job may not publish over it."""
    from server.knowledge.app.writes import next_revision

    current = prior if prior is not None and prior.superseded_at is None else None
    expected = int(job["expected_revision"])
    at = current.revision if current is not None else 0
    # 0 expects no live document; a live one written before revisions were
    # numbered (or by an older build) also reads revision 0.
    if expected >= 0 and (at != expected or (expected == 0 and current is not None)):
        now_at = f"revision {at}" if current is not None else "no live document"
        raise JobFailed("revision_conflict", f"the source has {now_at}, not {expected}")
    return next_revision(prior)


async def _still_to_publish(
    job: dict[str, Any],
    prior: DocumentRow | None,
    datasets_read: datasets.Published,
    lease: Any,
    suppressed: Suppressed | None,
) -> DocumentRow | None:
    """What a publish checks again under the source's claim: the job is not cancelled,
    the source is as it was read (`_check_under_claim`), a converted transcript's speaker
    suppression is the namespace's (`_suppression_unchanged`) and this run still holds the
    job. Returns the source's head as the claim holds it, which the published row is
    built over."""
    if await _cancelled(job):
        raise JobFailed("cancelled", "cancelled before it was published")
    head = await _check_under_claim(job, prior, datasets_read)
    if suppressed is not None:
        await _suppression_unchanged(job, suppressed)
    if not lease.held:
        raise LeaseLost(f"knowledge-ingest:{job['ingestion_id']}")
    return head


async def _judge(job: dict[str, Any], prior: DocumentRow | None) -> None:
    """JobFailed with the refusal's reason and sentence when the review refuses this
    publish over the source's newest row `prior` (`document_rules.judge`: the source is a
    repository's document, whose text is edited in its file, the job's agent publishes
    over a protected document or under a protected prefix, or over a published document
    under Agent drafts, which holds text edits only, or the source is at a `code:closing/`
    address, `closing_address`, or a new document at a `catalog://` address,
    `card_address`, or at an `entity:` address, `entity_address`);
    JobFailed `legal_hold` when the publish drops a `source:*` tag of a held document,
    worded for any reader of the job's status, who may not read the holds."""
    org, ns, uri, tags = job["org"], job["namespace"], job["source_uri"], list(job["tags"])
    try:
        await document_rules.judge(
            "knowledge.ingest",
            org=org,
            namespace=ns,
            uri=uri,
            actor=str(job["actor"]),
            prior=prior,
            write_tags=tags,
        )
        await legal_holds.assert_tags_kept(org, ns, {uri: (prior, tags)}, caller_is_admin=False)
    except (DocumentLockedError, AuthInsufficientError, LegalHoldError, ValidationError) as refused:
        # Loom's own refusal: its reason code and sentence, never an outside error's text
        code = "legal_hold" if isinstance(refused, LegalHoldError) else refused.extra["reason"]
        raise JobFailed(code, refused.message) from refused


async def _check_under_claim(
    job: dict[str, Any], prior: DocumentRow | None, datasets_read: datasets.Published
) -> DocumentRow | None:
    """Under the source's claim: JobFailed("revision_conflict") when the source is no
    longer as it was when this publish decided its revision; the review's refusal over
    that unchanged head (`_judge`, the verdict that decides); a retry when one of its
    datasets was approved since the publish read them (`datasets.check_unchanged`).
    Returns the head read under the claim: `prior` at the same version, with the names
    it holds now, since a user erasure writes ERASED over a name in place."""
    uri = job["source_uri"]
    # Read with sequential consistency: a write that released the claim just before this
    # publish took it may have landed on another replica.
    heads = await source_claims.heads_under_claim(job["org"], job["namespace"], {uri: prior})
    # Any row written since the revision was decided (any write that took the claim
    # first, or one of an older build, which takes none) changes the latest version, so
    # this publish's revision, which its chunks record, is stale. Its version
    # is past the one it read (`_publish`): with the source unchanged its row outranks
    # every earlier one in FINAL.
    if uri in heads.moved:
        raise JobFailed("revision_conflict", "the source changed while it was published")
    head = heads.rows[uri]
    await _judge(job, head)
    await datasets.check_unchanged(job, datasets_read)
    return head


async def _publish_datasets(
    job: dict[str, Any],
    parsed: Parsed,
    version: int,
    revision: int,
    prior: DocumentRow | None,
    lease: Any,
) -> datasets.Published:
    """The artifact's tables as datasets of the job's document version; an
    approved dataset of the live `prior` row carries its types."""
    live = prior if prior is not None and prior.superseded_at is None else None
    key = (job["org"], job["namespace"], job["ingestion_id"])
    try:
        return await datasets.publish(
            job,
            parsed.artifact,
            doc_version=version,
            revision=revision,
            artifact_sha256=parsed.artifact_sha256,
            prior_version=live.version if live else 0,
            lease=lease,
            alive=lambda: _current(job),  # a deleted job writes no more of its rows
            held_job=key if _RUN_TOKEN.get() is not None else None,
        )
    except pg_datasets.JobErased as e:
        raise JobGone(job["ingestion_id"]) from e


def _chunk_rows(
    job: dict[str, Any],
    parsed: Parsed,
    vectors: list[list[float]],
    *,
    version: int,
    revision: int,
    now: datetime,
    visible: Sequence[str],
    author_kind: str = "",
    prior: Any = None,
) -> list[Any]:
    """The new version's chunk rows, embedded with the model that counted them, each
    written by `author_kind`; a chunk of a passage a person shows to agents (`visible`,
    which the row keeps) is not hidden. Each carries the label of `prior`, the row the
    version replaces, which the version keeps."""
    from server.knowledge.store import chunks as chunks_repo

    embedder = parsed.embedder
    marks, spans = parsed.rendered.marks, parsed.rendered.spans
    excluded = sum(hidden_text.excluded(sp, visible) for sp in spans)
    return chunks_repo.build_chunk_rows(
        org=job["org"],
        namespace=job["namespace"],
        source_uri=job["source_uri"],
        title=parsed.title,
        chunks=parsed.chunks,
        hidden=[
            hidden_text.mark_for(*marks.get(c.block_ids[0], ("", "")), visible)
            if isinstance(c, StructuralChunk)
            else _text_mark(c, spans, visible)  # a transcript hides only what the screen does
            for c in parsed.chunks
        ],
        hidden_spans=excluded + (parsed.screened.tag_runs if parsed.screened else 0),
        contexts=[c.context for c in parsed.chunks],
        embeddings=vectors,
        tags=list(job["tags"]),
        metadata=job["metadata"],
        doc_version=version,
        revision=revision,
        doc_format=parsed.artifact.format,
        embedding_model=embedder.model_name,
        embedding_dim=embedder.dim,
        now=now,
        author=_author(job),
        author_kinds=[author_kind] * len(parsed.chunks),
        head=prior,
    )


async def _publish(
    job: dict[str, Any], parsed: Parsed, vectors: list[list[float]], lease: Any
) -> tuple[dict[str, Any], int]:
    """Insert the new version and switch the document to it, its windows counted once
    its row is in (`_with_artifact` refused a job with no chunks); returns the job row
    as saved and the revision."""
    # not served: a write's prior row; the write serves no text

    org, ns, uri = job["org"], job["namespace"], job["source_uri"]
    if await _cancelled(job):
        raise JobFailed("cancelled", "cancelled before it was published")
    await _retire_unpublished(job)  # an earlier run's half-done publish
    # The revision is decided before the chunks are written, since each chunk records
    # it; the claimed block refuses the publish if the source has changed since.
    prior = await documents_repo.get_one(org, ns, uri, include_superseded=True)
    revision = _revision_for(job, prior)
    now = datetime.now(UTC).replace(tzinfo=None)
    version = documents_repo.version_past(documents_repo.version_of(prior))
    visible = prior.hidden_visible if prior is not None else []
    # The uploader's, as its queueing decided it ('' for a job an older build queued).
    kind = str(job.get("author_kind") or "")
    rows = _chunk_rows(
        job,
        parsed,
        vectors,
        version=version,
        revision=revision,
        now=now,
        visible=visible,
        author_kind=kind,
        prior=prior,
    )
    if not lease.held:  # another worker may have taken the job: it publishes, not this run
        raise LeaseLost(f"knowledge-ingest:{job['ingestion_id']}")
    # Recorded before the insert, so a run that stops after it is retired; the
    # stage goes with it, so the publish stage always names this version.
    job = await _save_version(job, version, documents_repo.version_of(prior))
    await chunk_writes.insert_chunks(rows)
    datasets_read = await _publish_datasets(job, parsed, version, revision, prior, lease)
    # Set while the document row's insert has been sent and has not returned:
    # a transient failure then (the statement's own timeout, or the claim's
    # deadline cutting it off) may leave the row to land later.
    in_flight = published = False
    try:
        async with source_claims.claim_source(org, ns, uri) as held:
            if not held:
                # Contention, retried as the job's own failure: no store is down.
                raise OverloadedError("another write of this source holds it", reason="source_busy")
            prior = await _still_to_publish(job, prior, datasets_read, lease, parsed.suppressed)
            row = _document_row(
                job,
                parsed,
                prior=prior,
                version=version,
                revision=revision,
                now=now,
                author_kind=kind,
            )
            # an ingested document's chunks follow its blocks: no key output keyed them
            effects = WriteContext.stored(
                row, route="knowledge.ingest", actor=row["actor"], prior=prior, keys_digest=""
            )
            await _current(job)  # a deleted job writes no document row
            values = await _insert_held(job, parsed, revision, now)
            in_flight = True
            try:
                landed = await _insert_landing(row, prior, parsed.admission, values)
            except OlderNotRetired:  # the row is in: the publish stands, and its effects
                in_flight, published = False, True
                await _effects_over_older(row, parsed, effects, prior=prior)
                raise  # `_AfterRow`: `_finish_published` writes a map that did not land
            in_flight, published = False, True
            metrics.record_knowledge_windows(parsed.chunks[0].content_class, len(parsed.chunks))
            await _row_effects(row, parsed, effects, landed=landed, visible=visible, prior=prior)
    except asyncio.CancelledError:
        if in_flight:  # stopped (a pass deadline, a shutdown) with the insert in flight
            lease.let_expire()
        raise
    except Exception as e:
        if in_flight and isinstance(e, _TRANSIENT) and _may_have_landed(e):
            lease.let_expire()
            raise _InsertUncertain(e) from e
        if published:  # whatever failed after the row, the publish stands
            raise _AfterRow(revision, OlderNotRetired.unwrap(e)) from e
        raise
    return job, revision


async def _insert_held(
    job: dict[str, Any], parsed: Parsed, revision: int, at: datetime
) -> screening.HeldWrite:
    """The held rows of the values the version's text holds (`screening.held_rows`), put
    in before the document row, since a person's list of held values joins on its
    revision; taken back when their own insert fails."""
    values = await screening.held_write(
        await screening.held_rows(
            parsed.screened,
            org=job["org"],
            namespace=job["namespace"],
            source_uri=job["source_uri"],
            revision=revision,
            chunk_of=_chunk_of(parsed),
            author=_author(job),
            actor=str(job["actor"]),
            at=at,
        )
    )
    try:
        await values.insert()
    except BaseException:  # re-raised: a cancel or a lost lease takes the rows back too
        await asyncio.shield(values.undo())
        raise
    return values


async def _insert_landing(
    row: DocumentInsertRow,
    prior: DocumentRow | None,
    admission: DocumentAdmission,
    values: screening.HeldWrite,
) -> bool:
    """`_insert_document`, run under the source's claim, with the held rows `values` put
    in taken back when the row did not land: not when only the retirement failed
    (OlderNotRetired), nor after a transient failure that may still write it."""
    try:
        return await _insert_document(row, prior, admission)
    except OlderNotRetired:
        raise
    except Exception as e:
        if not (isinstance(e, _TRANSIENT) and _may_have_landed(e)):
            await asyncio.shield(values.undo())
        raise


async def _effects_over_older(
    row: DocumentInsertRow, parsed: Parsed, effects: WriteContext, *, prior: DocumentRow | None
) -> None:
    """What follows a row that is in while its older versions' retirement failed
    (OlderNotRetired): the windows counted, its turn map, the suppression's audit rows,
    what follows its screen over `prior` (`screening.after_stored`) and its effects. A
    map that does not land is left to `_AfterRow`."""
    metrics.record_knowledge_windows(parsed.chunks[0].content_class, len(parsed.chunks))
    await discussion_writes.record_turn_map(row, parsed.turn_map)  # never raises
    await _audit_suppressed(row, parsed)  # never raises
    await screening.after_stored(  # never raises
        row["org"], row["namespace"], {row["source_uri"]: (parsed.screened, prior)}
    )
    await document_effects.after_publish(effects)


def _chunk_of(parsed: Parsed) -> Callable[[tuple[int, int]], int]:
    """`chunk_of` for the version's held places: the index of the chunk that holds a place
    of the rendered text, the first structural one cut from the block it stands in, else
    the first text chunk that overlaps it (`held_items.chunk_in`); 0 when none. Built once
    per version, so a place costs a bisect over the passages and one over the windows."""
    spans = parsed.rendered.spans  # sorted and apart
    starts = [sp.start for sp in spans]
    cut_from: dict[str, int] = {}  # a block's passage hash -> its first structural chunk
    windows: list[Chunk] = []
    for c in parsed.chunks:
        if not isinstance(c, StructuralChunk):
            windows.append(c)
        elif (mark := parsed.rendered.marks.get(c.block_ids[0])) is not None:
            cut_from.setdefault(mark[1], c.idx)
    overlapping = held_items.chunk_in(windows)

    def of(place: tuple[int, int]) -> int:
        i = bisect_right(starts, place[0]) - 1
        if i >= 0 and place[0] < spans[i].end and spans[i].passage_sha256 in cut_from:
            return cut_from[spans[i].passage_sha256]
        return overlapping(place)

    return of


async def _row_effects(
    row: DocumentInsertRow,
    parsed: Parsed,
    effects: WriteContext,
    *,
    landed: bool,
    visible: Sequence[str],
    prior: DocumentRow | None,
) -> None:
    """What follows a published row (landed, or committed and owed to ClickHouse): its
    turn map first, then the counts, the earlier versions' datasets, what follows its
    screen over `prior` (`screening.after_stored`: its values counted, and the held rows
    of values the text no longer holds retired) and, once the row is in ClickHouse
    (`landed`), its effects. A map that fails never skips them:
    TurnMapDeferred after them sends the job to `_AfterRow`, whose `_finish_published`
    writes it."""
    org, ns, uri = row["org"], row["namespace"], row["source_uri"]
    mapped = await discussion_writes.record_turn_map(row, parsed.turn_map)
    await _audit_suppressed(row, parsed)
    hidden_reads.count_marked(parsed.rendered.spans, visible)
    await datasets_repo.forget(org, ns, [uri], before=row["version"])
    await screening.after_stored(org, ns, {uri: (parsed.screened, prior)})
    if landed:
        await document_effects.after_publish(effects)
    if parsed.turn_map is not None and not mapped:
        raise discussion_writes.TurnMapDeferred(uri)


async def _audit_suppressed(row: DocumentInsertRow, parsed: Parsed) -> None:
    """The `speaker.suppressed` audit rows of a published transcript the suppression
    dropped turns from, under the job's writer. Never raises."""
    if parsed.suppressed is not None and parsed.suppressed.result.entries:
        org, ns, uri = row["org"], row["namespace"], row["source_uri"]
        result = parsed.suppressed.result
        await suppression.audit_dropped(org, ns, uri, result, actor=str(row["actor"]), source_id="")


def _document_row(
    job: dict[str, Any],
    parsed: Parsed,
    *,
    prior: DocumentRow | None,
    version: int,
    revision: int,
    now: datetime,
    author_kind: str = "",
) -> DocumentInsertRow:
    """The loom.documents row the job publishes over `prior`: its extracted text and the
    spans of the passages the original hid, original and artifact, at `version` and
    `revision`, written by `author_kind`."""
    checked = parsed.artifact.attrs.get("hidden_checked") is True
    sha, content_type, filename = _served_original(job)
    return documents_repo.build_document_row(
        **_author(job),
        prior=prior,
        org=job["org"],
        namespace=job["namespace"],
        source_uri=job["source_uri"],
        title=parsed.title,
        description=parsed.description,
        content=parsed.rendered.content,
        hidden_checked=int(checked),
        hidden_json=hidden_text.spans_json(parsed.rendered.spans, checked=checked),
        tags=list(job["tags"]),
        metadata=job["metadata"],
        version=version,
        ingested_at=now,
        # A text the screen changed serves no original: the file still holds the value.
        **(
            {"blob_path": "", "blob_size": 0, "blob_content_type": "", "original_filename": ""}
            if parsed.screened is not None and parsed.screened.drop_original
            else {
                "blob_path": sha,
                "blob_size": parsed.original_size,
                "blob_content_type": content_type,
                "original_filename": filename,
            }
        ),
        revision=revision,
        format=parsed.artifact.format,
        artifact_sha256=parsed.artifact_sha256,
        parser=f"{parsed.artifact.parser}/{parsed.artifact.parser_version}",
        coverage=json.dumps(parsed.artifact.coverage.to_dict(), sort_keys=True),
        author_kind=author_kind,
        ingestion_id=job["ingestion_id"],
    )


def _served_original(job: dict[str, Any]) -> tuple[str, str, str]:
    """The original the job's document serves, as its sha, media type and file name: the
    upload, or for an audio or video job its stored transcript (`<stem>.transcript.json`),
    so the media itself is not kept."""
    if sha := job.get("transcript_sha256"):
        return str(sha), "application/json", media.transcript_name(job["filename"])
    return job["sha256"], job["content_type"], job["filename"]


def _may_have_landed(e: Exception) -> bool:
    """Whether a transient failure of the document's insert may still have written it:
    a ClickHouse insert that failed may land later; a Postgres commit only when its
    answer was lost."""
    if isinstance(e, PostgresUnavailableError):
        return pg.may_have_committed(e)
    return True


async def _insert_document(
    row: DocumentInsertRow,
    prior: DocumentRow | None,
    admission: DocumentAdmission,
    *,
    rechunked: bool = True,
) -> bool:
    """The document row, then, when the run wrote chunks at its version (`rechunked`),
    the older versions' chunks retired (`retire_older`); False when the row is committed
    and still owed to ClickHouse (Postgres authority). OlderNotRetired when only the
    retirement failed, the row in; JobFailed when a write of the source committed since
    `prior` was read, or the source is new and its org at its documents limit. The run's
    note of its unsent chunk version is dropped before the row is sent."""
    # From here the row may land and decides what its chunks are: the version is no
    # longer this run's to delete.
    _UNSENT.set(None)
    try:
        await documents_repo.insert_one(
            row,
            admission=admission,
            over=documents_repo.version_of(prior),
            retire_older=rechunked,
            chunked=rechunked,
        )
    except HeadMoved as e:
        raise JobFailed("revision_conflict", "another write of the source committed first") from e
    except QuotaExceededError as e:  # not transient: no retry embeds it again
        raise JobFailed("quota_exceeded", e.message) from e
    except PublicationPending:  # committed: the delivery worker publishes it and the retirement
        return False
    return True


async def _refuse_early(job: dict[str, Any]) -> DocumentRow | None:
    """End the job before anything is extracted or embedded when the review refuses it
    over the source's newest row (advisory: the publish judges again under the claim),
    or when it is a new source of an org at its documents limit. Returns that row."""
    # not served: a write's prior row; the write serves no text
    org, ns, uri = job["org"], job["namespace"], job["source_uri"]
    prior = await documents_repo.get_one(org, ns, uri, include_superseded=True)
    await _judge(job, prior)
    room = await org_quota.room(org, org_quota.DOCUMENTS)
    if room is None or room > 0:
        return prior
    try:
        org_quota.refuse_past_room(org, org_quota.DOCUMENTS, documents_repo.new_source(prior), room)
    except QuotaExceededError as e:
        raise JobFailed("quota_exceeded", e.message) from e
    return prior


def _due_after(attempts: int) -> datetime:
    """When a job that spent `attempts` is due again: `_RETRY_BASE_S` after the first,
    the wait doubling per attempt up to `_RETRY_MAX_S`."""
    return _now() + timedelta(seconds=min(_RETRY_BASE_S * 2 ** (attempts - 1), _RETRY_MAX_S))


async def _retry_or_fail(job: dict[str, Any], e: Exception) -> str:
    """After a transient failure charged to the job: back to pending with a doubling
    delay, or failed once the attempts are spent, with the failure's class."""
    attempts = int(job["attempts"])
    failure_class = failures.failure_class(e)
    if attempts >= settings.knowledge_ingest_max_attempts:
        return await _end(job, "failed", "retries_exhausted", str(e), failure_class=failure_class)
    # Retired before it waits, so search does not serve them meanwhile.
    await _retire_unpublished(job)
    await _save(
        job,
        state="pending",
        error_code="retrying",
        error_message=_told(job, "retrying", str(e))[:2000],
        failure_class=failure_class,
        next_attempt_at=_due_after(attempts),
    )
    return "pending"


async def _exhausted(job: dict[str, Any]) -> str:
    """End a job whose earlier runs spent its attempts without ending it, with the class of
    the last failure it recorded: a transcription held after it sent its call kept that
    attempt, and the outage stays a dependency's."""
    return await _end(
        job,
        "failed",
        "retries_exhausted",
        "earlier runs stopped before they finished",
        failure_class=str(job.get("failure_class") or "item"),
    )


async def _hold(
    job: dict[str, Any], message: str, hold: dependency_holds.Hold, *, refund: bool
) -> str:
    """Back to pending until the hold ends, with `message`, the failure's, which tells
    inspect its class. The attempt is given back (`refund`) unless the run's call reached
    the service it failed on: a transcription that sent its call (`_Booking`, a call that
    may be paid for) or an extraction whose body went out (`ExtractorUnavailable.sent`),
    which may be what knocked the service out. A hold after a call that reached it thus
    counts, and knowledge_ingest_max_attempts ends such a job `retries_exhausted`. A hold
    after a call that never reached its service counts nothing, so nothing bounds it but
    the service's return: the job waits for as long as its route stays down, and holds no
    other route's work meanwhile (`dependency_holds.service_held`). The queue read leaves
    out the jobs of a held route, and the worker passes over one the read could not leave
    out with no run (`ingest_jobs.offered`). So of a held route's jobs
    only two kinds come here: the run that called its service, one a hold period in this
    process (the first job read once a hold ends asks the service again), and a run that
    read its job before the hold began (`_route_held` in `run`), which took the job's
    lease and read it, its publish and its cancel, and writes it back here once. A source
    media job's message is a fixed text, as `_told` keeps its others: an extractor's hold
    the one inspect reads as the extractor's."""
    if _source_ref(job) is not None:
        extractor = hold.dependency == "extractor"
        message = _HELD_ROUTE_TEXT if extractor else _SOURCE_HELD_TEXT
    await _retire_unpublished(job)
    until = to_naive_utc(hold.until)
    await _save(
        job,
        state="pending",
        attempts=int(job["attempts"]) - (1 if refund else 0),
        error_code="dependency_hold",
        error_message=message[:2000],
        failure_class="dependency",
        next_attempt_at=until,
    )
    log.info(
        "knowledge_ingest: job %s held: %s unavailable until %s",
        job["ingestion_id"],
        hold.dependency,
        until.isoformat(),
    )
    return "pending"


async def _run_again(job: dict[str, Any]) -> str:
    """Back to pending at once, the attempt not counted: the run stopped for
    another write (an approval), not for a failure."""
    await _retire_unpublished(job)
    await _save(
        job,
        state="pending",
        attempts=int(job["attempts"]) - 1,
        next_attempt_at=datetime.now(UTC).replace(tzinfo=None),
    )
    return "pending"


async def _after_failure(job: dict[str, Any], e: Exception, *, refund: bool = True) -> str:
    """The state a run that raised `e` leaves its job in; JobGone and LeaseLost propagate
    (`take_and_run`: nothing more is written for the run). Called while `e` is handled.
    `refund`: a dependency hold gives the run's attempt back (`_hold`)."""
    if isinstance(e, JobFailed):
        return await _end(job, "cancelled" if e.code == "cancelled" else "failed", e.code, str(e))
    if isinstance(e, _AfterRow):  # the row was written: the retire of older chunks runs again
        log.warning(
            "knowledge_ingest: job %s published; a step after its row failed: %s",
            job["ingestion_id"],
            error_summary(e.cause),
            exc_info=e.cause,  # its own cause chain, as the funnel raised it
        )
        return await _finish_published(await _current(job), e.revision, counted=True)
    if isinstance(e, _InsertUncertain):
        log.warning(
            "knowledge_ingest: job %s: the document insert failed (%s) and may yet land;"
            " its next run settles it",
            job["ingestion_id"],
            type(e.cause).__name__,
        )
        return "processing"
    if isinstance(e, datasets.ApprovalLanded):
        return await _run_again(job)
    if isinstance(e, _TRANSIENT):
        # A dependency confirmed down holds the job uncharged; one that answers (this
        # job's own input draws the failure) charges it. An extractor is asked, and held,
        # by the service that failed, so its outage holds only the jobs routed to it.
        dep = failures.dependency_of(e)
        if dep == "extractor" and isinstance(e, ExtractorUnavailable):
            if e.url in await dependency_checks.services_down((e.url,)):
                held = dependency_holds.hold_service(e.url)
                return await _hold(job, str(e), held, refund=refund and not e.sent)
            return await _retry_or_fail(job, e)
        if dep is not None and await dependency_checks.down(dep):
            return await _hold(job, str(e), dependency_holds.hold_shared(dep), refund=refund)
        return await _retry_or_fail(job, e)
    if isinstance(e, JobGone | LeaseLost):
        raise e
    # one defective job must not stall the queue (logged with its traceback)
    log.exception("knowledge_ingest: job %s failed", job["ingestion_id"])
    return await _end(job, "failed", "internal", type(e).__name__)


async def run(job: dict[str, Any], lease: Any) -> str:
    """Run one open job to its next state; returns that state. The caller
    holds the job's `lease`, renewed; the publish refuses once it is lost.
    A job whose attempts are spent fails before any work: a run that never
    finished (a pass cancelled at its deadline, a process that died) did not
    count its failure. An audio or video job waiting for its transcript runs its
    transcribe stage (`_transcribe`); a source media job with its transcript writes it as
    the source's copy (`_write_source`). A job whose extractor service a run of this process
    found down since the worker read it (the queue leaves out a job of a route held
    before, `ingest_jobs.due`) waits out that hold with no call and no attempt counted
    (`_route_held`)."""
    if media.in_transcribe_lane(job):
        return await _transcribe(job)
    if int(job["attempts"]) >= settings.knowledge_ingest_max_attempts:
        return await _exhausted(job)
    if _source_ref(job) is not None:
        return await _write_source(job)
    if (route_hold := _route_held(job)) is not None:
        return await _hold(job, _HELD_ROUTE_TEXT, route_hold, refund=False)
    job = await _save(
        job, state="processing", stage=ingestions.PARSE, attempts=int(job["attempts"]) + 1
    )
    if _is_recheck(job):
        return await _run_recheck(job, lease)
    try:
        prior = await _refuse_early(job)
        parsed = await _parse(job)
        job = await _save(
            job,
            stage=ingestions.EMBED,
            format=parsed.artifact.format,
            title=parsed.title,
            metadata=parsed.metadata,
            artifact_sha256=parsed.artifact_sha256,
            coverage=json.dumps(parsed.artifact.coverage.to_dict(), sort_keys=True),
            warnings=list(parsed.artifact.warnings),
        )
        from server.knowledge.app.writes import with_held

        held = parsed.held()
        inputs = [
            embedding_text(c.context, c.text) for i, c in enumerate(parsed.chunks) if i not in held
        ]
        live = prior is not None and prior.superseded_at is None
        vectors, reused = await _vectors(job, inputs, parsed.embedder, live=live)
        vectors = with_held(vectors, len(parsed.chunks), held)
        job, revision = await _publish(job, parsed, vectors, lease)
    except app_media.Waiting as w:
        await _retire_unpublished(job)
        return await _wait(job, w.wait)
    except Exception as e:  # noqa: BLE001 — every failure ends in a job state (`_after_failure`)
        return await _after_failure(job, e)
    state = "ready" if parsed.artifact.coverage.complete else "partial"
    dependency_holds.answered("store")  # its publish committed
    await _save(
        job,
        state=state,
        stage="",
        revision=revision,
        chunks=len(parsed.chunks),
        error_code="",
        error_message="",
        failure_class="",
    )
    log.info(
        "knowledge_ingest: %s/%s %s published revision %d (%d chunks, %d vectors reused)",
        job["org"],
        job["namespace"],
        job["source_uri"],
        revision,
        len(parsed.chunks),
        reused,
    )
    return state


# How long a source media job whose source cannot take its copy first waits before it asks
# again, the wait doubling while the source stays busy, up to the longest.
_SOURCE_BUSY_WAIT = timedelta(seconds=60)  # not a setting: a sync turn's lease is this short
_SOURCE_BUSY_MAX = timedelta(hours=1)  # not a setting: a held source asks at least hourly


def _busy_for(job: dict[str, Any]) -> timedelta:
    """How long a source media job its source cannot take now waits: `_SOURCE_BUSY_WAIT`,
    or twice the wait it last waited busy (`job` as the run took it, saved with that wait),
    up to `_SOURCE_BUSY_MAX`, so a source held for days is asked hourly."""
    waited = timedelta(0)
    if job["error_code"] == media.Waits.SOURCE_BUSY.value:
        waited = job["next_attempt_at"] - job["updated_at"]
    return min(max(_SOURCE_BUSY_WAIT, 2 * waited), _SOURCE_BUSY_MAX)


async def _write_source(job: dict[str, Any]) -> str:
    """The ingest stage of a source media job: its stored transcript written as the source's
    copy at the item's address (`media_sources.write_job`), under the source's turn lease
    and governance, the transcript read only once the source can take it. A source that
    cannot take it now (paused, held by its environment tier, its turn lease held, its gate
    blocked, a governance read failed, its org at its documents limit) leaves it waiting
    (`_busy_for`), and a store that asks the job to slow down for the time it asks; either
    refunds the attempt and keeps the transcript. A source or item gone ends it
    `source_gone`, a refused credential `credential_invalid`, and a copy the source refuses,
    now or on any run, `write_refused`; a store transcript there first ends it `ready` with
    code `superseded`, nothing written. A copy whose text a required regression suite holds
    ends it `checks_required`, the suite's entry kept in its media record: the source's next
    listing that names the item (for an unchanged item, its next full listing) records it
    where the source's status serves it, and queues the item again once the suite releases
    it (`media_sources.queue_item`), which transcribes it again: the ended job's transcript
    is swept. Any other failure of the store is tried again."""
    busy_for = _busy_for(job)  # from the wait the job was taken after
    job = await _save(
        job, state="processing", stage=ingestions.PUBLISH, attempts=int(job["attempts"]) + 1
    )

    async def transcript() -> bytes:
        data = await _stored(job, job["transcript_sha256"])
        if data is None:
            raise JobFailed("transcript_gone", media.CODE_TEXT["transcript_gone"])
        return data

    try:
        outcome = await media_sources.write_job(job, transcript)
    except media_sources.SourceBusy:
        return await _wait(job, app_media.Wait(media.Waits.SOURCE_BUSY, _now() + busy_for))
    except media_sources.Deferred as e:
        until = _now() + timedelta(seconds=e.retry_after_s)
        return await _wait(job, app_media.Wait(media.Waits.RATE_LIMITED, until))
    except media_sources.SourceMediaGone:
        return await _end(job, "failed", "source_gone", media.SOURCE_GONE_TEXT)
    except CredentialRefused:
        return await _end(job, "failed", "credential_invalid", media.CREDENTIAL_INVALID_TEXT)
    except ChecksRequiredError as e:  # kept in its record for a listing (`queue_item`)
        held = replace(app_media.media_job(job), held=e.held[0]).to_json()
        text = media.CODE_TEXT["checks_required"]
        return await _end(job, "failed", "checks_required", text, media=held)
    except VendorError as e:  # no answer, or one that may pass: tried again
        return await _retry_or_fail(job, e)
    except Exception as e:  # noqa: BLE001 — every failure ends in a job state (`_after_failure`)
        return await _after_failure(job, e)
    if outcome == "refused":
        return await _end(job, "failed", "write_refused", media.CODE_TEXT["write_refused"])
    if outcome == "superseded":
        await _save(
            job,
            state="ready",
            stage="",
            error_code="superseded",
            error_message=media.CODE_TEXT["superseded"],
            failure_class="",
        )
        return "ready"
    record = app_media.media_job(job)
    lost = record.transcribed_by.lost if record.transcribed_by is not None else ()
    state = "ready" if media.coverage_of(record.seconds or 0.0, lost).complete else "partial"
    await _save(job, state=state, stage="", error_code="", error_message="", failure_class="")
    log.info("knowledge_ingest: source media job %s written", job["ingestion_id"])
    return state


# What a job waiting for its held extractor service says; inspect reads its class from
# the opening words (`inspect.EXTRACTOR_MESSAGE_RE`).
_HELD_ROUTE_TEXT = "the extractor its format goes to did not answer; the job waits for it"


def route_of(job: dict[str, Any]) -> str:
    """The URL of the extractor service the job's next run calls, by the format its route
    is read by (`job_routes.route_format`, which the job is queued with): its transcriber
    while it waits for its transcript, else the service its original goes to, the route
    `_extract` reads before the original. '' for a job the server converts (a stored
    transcript, a transcript upload), and for a name or format no service is asked for."""
    fmt = job_routes.route_format(job)
    if media.in_transcribe_lane(job):
        return extractors.endpoint_for(fmt, job["content_type"])
    if not fmt or fmt in MEDIA_FORMATS or job.get("transcript_sha256"):
        return ""
    return extractors.endpoint_for(fmt, job["content_type"])


def _route_held(job: dict[str, Any]) -> dependency_holds.Hold | None:
    """The hold of the extractor service the job's next run calls (`route_of`), while one
    runs."""
    url = route_of(job)
    return dependency_holds.service_held(url) if url else None


# ---- The transcribe stage of an audio or video job ----


async def _route_down_wait(job: dict[str, Any], until: datetime) -> app_media.Wait:
    """The wait of a job whose transcriber is down until `until`: what holds it with no
    route first, so a job those hold keeps their wait through the outage, else the route's
    own. A source media job's source is read again (`media_sources.require_source`): one
    paused, held by its environment tier or removed stops there, as `_source_stopped`
    says. Then what `admit` asks with no route (`app_media.held`: its size, its
    namespace's quota and cost share)."""
    if (ref := _source_ref(job)) is not None:
        await media_sources.require_source(job, ref)
    size, _ = await app_media.media_size(job)
    return await app_media.held(job, size=size) or app_media.Wait(
        media.Waits.EXTRACTOR_UNAVAILABLE, until
    )


async def _route_unread_until(e: ExtractorUnavailable) -> datetime:
    """When a job whose transcriber's capabilities could not be read (`e`) asks again: at
    the end of the service's hold once the outage check confirms it down, which holds it
    (`dependency_holds.hold_service`, its backoff doubling while the outage lasts), so the
    queue read leaves the route's other jobs out meanwhile; else once the capabilities'
    own minute has passed."""
    if e.url and e.url in await dependency_checks.services_down((e.url,)):
        return to_naive_utc(dependency_holds.hold_service(e.url).until)
    return _now() + _ROUTE_WAIT


async def _wait(job: dict[str, Any], w: app_media.Wait) -> str:
    """Back to pending until `w.until`, the attempt refunded: a wait is no failure."""
    await _save(
        job,
        state="pending",
        error_code=w.code.value,
        error_message=media.WAIT_TEXT[w.code],
        next_attempt_at=w.until,
        attempts=int(job["attempts"]) - 1,
    )
    return "pending"


async def _watched[T](job: dict[str, Any], call: Awaitable[T]) -> tuple[T, dict[str, Any]]:
    """`call`'s result and the job as last saved. Every WATCH_S the job is read again
    (JobGone once deleted, LeaseLost once another run took it) and its cancel checked
    (JobFailed `cancelled`); every HEARTBEAT_TICKS reads the run's own copy is saved again,
    never a fresh read, so a lagging replica's older version is not written back. On any
    of these, or WATCH_MISSES failed reads in a row, the call is cancelled, which closes
    its request stream: the transcriber then stops the job and frees its slot."""
    task = asyncio.ensure_future(call)
    tick = misses = 0
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=WATCH_S)
            if done:
                return task.result(), job
            tick += 1
            try:
                with sequential_reads():
                    await _current(job)
                if await _cancelled(job):
                    raise JobFailed("cancelled", "cancelled while it was transcribed")
                if tick % HEARTBEAT_TICKS == 0:
                    job = await _save(job)
                misses = 0
            except app_media.STORE_ERRORS:
                misses += 1
                if misses >= WATCH_MISSES:
                    raise
    finally:
        if not task.done():
            task.cancel()
            # The cut call's own end is not the job's; a cancel of this run while it ends
            # is, and gather raises it.
            await asyncio.gather(task, return_exceptions=True)


def _bounded(job: dict[str, Any], bound: int | None) -> dict[str, Any]:
    """The job with `bound`, the bound its too_long or too_large end met (`JobFailed.bound`),
    in its media record, which `media.resubmits` reads; with None, the job as it is."""
    if bound is None:
        return job
    return {**job, "media": replace(app_media.media_job(job), bound=bound).to_json()}


@dataclass(slots=True)
class _Booking:
    """A transcription run's call: `run` names its booking (`app_media.ledger_row`), and
    `sent` says whether the call reached its route. A sent call may be paid for whatever
    became of it, so a hold keeps the run's attempt and knowledge_ingest_max_attempts
    bounds the paid calls; a run whose route never took the call gets its attempt back."""

    run: int  # the version of the job row the run's first save wrote
    sent: bool = False

    async def sending(self, chunks: AsyncIterable[bytes]) -> AsyncIterator[bytes]:
        """`chunks` as the call sends them: the client reads the first only once it is
        connected to the route, so a call that could not reach it is never `sent`."""
        self.sent = True
        async for chunk in chunks:
            yield chunk

    async def book(
        self,
        job: dict[str, Any],
        route: media.MediaCapabilities,
        seconds: float,
        started: float,
        *,
        outcome: str,
    ) -> None:
        await app_media.ledger_row(job, route, seconds, started, outcome=outcome, run=self.run)


async def _media_call(
    job: dict[str, Any],
    route: media.MediaCapabilities,
    max_s: int,
    stored: Stored | None,
    started: float,
    booking: _Booking,
) -> tuple[transcript_upload.TranscriptUpload, media.TranscribedBy, float, dict[str, Any]]:
    """One call of the job's media (an upload's `stored` bytes, or a source item streamed
    from its store) to `route` under the watch (`_watched`), its
    transcript checked off the event loop (media of hours is many turns), and the call
    booked (`booking`) before a transcript with no speech or one that fails the check
    ends the job: the route was paid whatever it answered. An answer the extraction
    client refuses unread (`ExtractionFailed.answered`) is booked at `max_s`, the most
    the route may have charged. Answers the transcript, what made it, the media's length,
    and the job as last saved."""
    fmt = str(job["format"])
    factor = settings.knowledge_stt_timeout_factor
    opts = media.parse_media_options(json.loads(job["options"]).get("transcription") or {})
    options, _ = media.request_options(opts, route, max_seconds=max_s, factor=factor)
    # The call's span names the route, the media's length and the outcome, never the file.
    with traced("knowledge.transcribe", backend=route.backend, model=route.model) as span:
        try:
            async with app_media.open_stream(job, stored) as stream:
                call = extract(
                    booking.sending(stream.chunks),
                    size=stream.size,
                    name=job["filename"] or f"media.{fmt}",
                    media_type=job["content_type"],
                    declared_format=fmt,
                    options=options,
                    timeout_s=media.call_deadline_s(max_s, factor),
                )
                artifact, job = await _watched(job, call)
        except asyncio.CancelledError:
            # The run itself was cancelled: its worker stops, or its pass was cut.
            if span is not None:
                span.set_attribute("outcome", "stopped")
            raise
        except Exception as e:
            if span is not None:
                span.set_attribute("outcome", _call_outcome(e))
            if isinstance(e, ExtractionFailed) and e.answered:
                await booking.book(job, route, float(max_s), started, outcome=e.code)
            raise
        seconds = float(artifact.coverage.total)
        if span is not None:
            span.set_attribute("seconds", seconds)
            span.set_attribute("outcome", "answered")
    metrics.record_stt_seconds(seconds=seconds, backend=route.backend)
    diarize = options.get("diarize", str(route.speakers).lower()) == "true"
    try:
        upload, by = await asyncio.to_thread(
            media.checked_transcript, artifact, route, video=fmt == "video", diarize=diarize
        )
    except media.MediaArtifactInvalid as e:
        await booking.book(job, route, seconds, started, outcome="invalid_artifact")
        raise JobFailed("invalid_artifact", f"{media.CODE_TEXT['invalid_artifact']}: {e}") from e
    outcome = "transcribed" if upload.turns else "no_speech"
    await booking.book(job, route, seconds, started, outcome=outcome)
    if not upload.turns:
        raise JobFailed("no_speech", media.CODE_TEXT["no_speech"])
    return upload, by, seconds, job


async def _hand_on(
    job: dict[str, Any],
    upload: transcript_upload.TranscriptUpload,
    by: media.TranscribedBy,
    seconds: float,
) -> str:
    """The booked call's transcript stored, then the job handed to the ingest queue with
    its attempts reset."""
    from server.knowledge.store import blobs

    data = await asyncio.to_thread(transcript_upload.dumps, upload)
    await _current(job)  # a deleted job stores no transcript
    sha = await blobs.put(job["org"], job["namespace"], data, uploader=str(job["user_id"]))
    record = replace(app_media.media_job(job), seconds=seconds, transcribed_by=by)
    await _save(
        job,
        state="pending",
        stage=ingestions.PARSE,
        transcript_sha256=sha,
        media=record.to_json(),
        attempts=0,
        next_attempt_at=_now(),
        error_code="",
        error_message="",
        failure_class="",
    )
    log.info("knowledge_transcribe: job %s handed on (%.0f s)", job["ingestion_id"], seconds)
    return "pending"


# The transcribe stage's ends as `loom.knowledge.stt.jobs` counts them, by the state a
# failure left the job in (`_after_failure`, `_retry_or_fail`): back to pending runs again;
# a cancel cut the call.
_STT_FAILED = {"pending": "retried", "cancelled": "cut"}


def _call_outcome(e: Exception) -> str:
    """How a transcription call that raised `e` ended, as its span names it: the contract's
    code of a refusal; `cut` by the delete of its job or by the job's cancel;
    `busy`, every slot taken; `no_extractor`, the route no longer declares the format;
    `unavailable`, any other outage; `source_read`, the store's read of the media;
    `rate_limited`, a source's budget or store asked it to wait; `source_busy`, its
    source is paused or held by its environment tier, or its credential's checkout did not
    answer; `source_changed`, the source item changed or went; `lease_lost`, another run
    took the job; a failure's own code; else `error`. A call whose own run was cancelled
    raises no Exception, and `_media_call` names it `stopped`."""
    if isinstance(e, ExtractionFailed):
        return e.code
    if isinstance(e, JobGone) or (isinstance(e, JobFailed) and e.code == "cancelled"):
        return "cut"
    if isinstance(e, ExtractorBusy):
        return "busy"
    if isinstance(e, FormatUnavailable):
        return "no_extractor"
    if isinstance(e, ExtractorUnavailable):
        return "unavailable"
    if isinstance(e, (SourceReadFailed, SourceSizeMismatch, VendorError)):
        return "source_read"
    if isinstance(e, media_sources.Deferred):
        return "rate_limited"
    if isinstance(e, media_sources.SourceBusy):
        return "source_busy"
    if isinstance(e, media_sources.SourceMediaGone):
        return "source_changed"
    if isinstance(e, LeaseLost):
        return "lease_lost"
    return e.code if isinstance(e, JobFailed) else "error"


async def _transcribe(job: dict[str, Any]) -> str:
    """The transcribe stage of an audio or video job (`_transcribe_once`), each run's end
    counted once in loom.knowledge.stt.jobs, under the backend of the route it read (`none`
    before one was read): transcribed, waiting, retried, failed, or cut by a cancel or by
    the delete of the job while it ran (`JobGone`, which `_transcribe_once` counts as
    it propagates). A run that lost its lease is another run's, and counts nothing."""
    state, end, backend = await _transcribe_once(job)
    metrics.record_stt_job(state=end, backend=backend)
    return state


def _failure_end(state: str) -> tuple[str, str]:
    """The state a failure left the job in, and the end it counts as (`_STT_FAILED`)."""
    return state, _STT_FAILED.get(state, state)


async def _transcribe_once(job: dict[str, Any]) -> tuple[str, str, str]:
    """One run of the transcribe stage: admitted (`app_media.admit`), its media sent to its
    route and the call booked (`_media_call`), the transcript stored before the hand-off
    (`_hand_on`). A job whose route cannot be read, or whose route's transcriber a run of
    this process found down since the worker read it (the queue leaves out a job of a route
    held before, `ingest_jobs.due`), sends no call and is judged as `_route_down_wait` says:
    a source media job whose source is paused or held by its environment tier waits
    `source_busy`, a removed one ends `source_changed`, and a kind with no adapter fails
    `unsupported_source`; then what needs no route fails (`original_gone`, `too_large`), a
    job its namespace's quota or cost share holds keeps that wait (`app_media.held`), and
    any other waits `extractor_unavailable`. A wait goes back to pending, the attempt
    refunded; a transient failure is retried (`_retry_or_fail`), or held when it is a
    dependency's (`_after_failure`); anything else ends it. A source media job skips the
    review before the call (its copy is judged by the source's write path) and reads its
    media from its store (`app_media.open_stream`), a stop of that read ending as
    `_source_stopped` says. Answers the job's state, the end `_transcribe` counts and the
    backend of the route the run read; a run whose job was deleted (`JobGone`, from the run
    or from the save that ends it) is counted cut here, under that backend."""
    backend = "none"
    try:
        if int(job["attempts"]) >= settings.knowledge_ingest_max_attempts:
            return await _exhausted(job), "failed", backend
        busy_for = _busy_for(job)  # from the wait the job was taken after
        job = await _save(
            job,
            state="processing",
            stage=ingestions.TRANSCRIBE,
            attempts=int(job["attempts"]) + 1,
            error_code="",
            error_message="",
        )
        booking = _Booking(run=int(job["version"]))
        started = time.monotonic()
        route: media.MediaCapabilities | None = None
        max_s: int | None = None
        # Read once: the bound the call is held to is the one a too_long end names.
        setting_s = settings.knowledge_stt_max_media_seconds
        try:
            if _source_ref(job) is None:  # a source's copy is judged by its own write path
                await _refuse_early(job)  # the review and the org's room, before any spend
            if (held := dependency_holds.service_held(route_of(job))) is not None:
                # Another run of this process found the route's transcriber down: no call.
                wait = await _route_down_wait(job, to_naive_utc(held.until))
                return await _wait(job, wait), "waiting", backend
            try:
                route = await extractors.media_route(str(job["format"]), job["content_type"])
            except ExtractorUnavailable as e:
                wait = await _route_down_wait(job, await _route_unread_until(e))
                return await _wait(job, wait), "waiting", backend
            if route is None:
                raise JobFailed("no_extractor", media.CODE_TEXT["no_extractor"])
            backend = route.backend
            size, stored = await app_media.media_size(job)
            w = await app_media.admit(job, route, size=size, lease_s=JOB_LEASE_S)
            if w is not None:
                return await _wait(job, w), "waiting", backend
            max_s = media.effective_max_seconds(setting_s, route)
            upload, by, seconds, job = await _media_call(
                job, route, max_s, stored, started, booking
            )
            return await _hand_on(job, upload, by, seconds), "transcribed", backend
        except ExtractorBusy as e:  # the transcriber's slots are taken: no failure of the call
            busy = app_media.Wait(
                media.Waits.EXTRACTOR_BUSY, _now() + timedelta(seconds=e.retry_after_s)
            )
            return await _wait(job, busy), "waiting", backend
        except FormatUnavailable:  # the route stopped declaring the format since it was read
            failed = JobFailed("no_extractor", media.CODE_TEXT["no_extractor"])
            return (*_failure_end(await _after_failure(job, failed)), backend)
        except ExtractionFailed as e:  # too_long, no_speech, corrupt, format_mismatch, ...
            if e.code == "too_long" and max_s is not None and route is not None:
                text = media.too_long_text(max_s, setting_s, route)
                failed = JobFailed(e.code, text, bound=max_s)
            else:  # Loom's text of a code it names, else the transcriber's own bounded message;
                # a too_large here met the transcriber's own byte bound, which stores no bound
                failed = JobFailed(e.code, media.CODE_TEXT.get(e.code) or str(e))
            state = await _after_failure(_bounded(job, failed.bound), failed)
            return (*_failure_end(state), backend)
        except JobFailed as e:  # stt_unpriced, too_large past the bound `admit` or `held` read
            return (*_failure_end(await _after_failure(_bounded(job, e.bound), e)), backend)
        except _SOURCE_STOPS as e:  # a source media job's read of its store
            return (*await _source_stopped(job, e, busy_for), backend)
        except Exception as e:  # noqa: BLE001 — every failure ends in a job state (`_after_failure`)
            # A hold gives the attempt back unless the run sent its call (`_Booking`).
            refund = not booking.sent
            return (*_failure_end(await _after_failure(job, e, refund=refund)), backend)
    except JobGone:
        metrics.record_stt_job(state="cut", backend=backend)
        raise


# What stops a source media job's read of its source or its media, before or during its call.
_SOURCE_STOPS = (
    media_sources.Deferred,
    media_sources.SourceBusy,
    media_sources.SourceMediaGone,
    VendorError,
    SourceReadFailed,
    SourceSizeMismatch,
)


async def _source_stopped(
    job: dict[str, Any], e: Exception, busy_for: timedelta
) -> tuple[str, str]:
    """The state and end of a source media job whose read of its source or its store
    stopped on `e`: a budget refusal or a store 429 (`Deferred`) waits `rate_limited`, and
    a source paused or held by its environment tier, or a credential checkout that did not
    answer (`SourceBusy`), `source_busy` for `busy_for` (`_busy_for`), no failure; a source
    gone, or an item gone, trashed or at another revision, cancels it `source_changed`;
    any other read ends as `_source_failed` says."""
    if isinstance(e, media_sources.Deferred):
        until = _now() + timedelta(seconds=e.retry_after_s)
        return await _wait(job, app_media.Wait(media.Waits.RATE_LIMITED, until)), "waiting"
    if isinstance(e, media_sources.SourceBusy):
        busy = app_media.Wait(media.Waits.SOURCE_BUSY, _now() + busy_for)
        return await _wait(job, busy), "waiting"
    if isinstance(e, media_sources.SourceMediaGone):
        return _failure_end(
            await _end(job, "cancelled", "source_changed", media.SOURCE_CHANGED_TEXT)
        )
    return _failure_end(await _source_failed(job, e))


async def _source_failed(job: dict[str, Any], e: Exception) -> str:
    """The state a failed read of a job's media leaves it in, `e` as raised or as the
    extraction wraps its stream's failure (`SourceReadFailed`): a source item past
    knowledge_stt_max_media_bytes (`TooLarge`, as its stream opened or from its body)
    fails `too_large` with that bound, a credential the store refused fails
    `credential_invalid`, and any other read (no answer, an error answer, a body short of
    its length, an upload's store) is tried again (`_retry_or_fail`)."""
    cause: BaseException | None = e
    while cause is not None and not isinstance(cause, VendorError):
        cause = cause.__cause__
    if isinstance(cause, TooLarge):
        bound = settings.knowledge_stt_max_media_bytes
        text = media.too_large_text(None, bound, source=True)
        return await _after_failure(_bounded(job, bound), JobFailed("too_large", text, bound=bound))
    if isinstance(cause, CredentialRefused):
        return await _end(job, "failed", "credential_invalid", media.CREDENTIAL_INVALID_TEXT)
    return await _retry_or_fail(job, e)


# ---- Hidden-text recheck (`knowledge.ingest recheck_hidden`) ----

# What a recheck run that raised counts as in `loom.knowledge.hidden_recheck`: a changed
# text or revision by its code, else the state `_after_failure` left the job in. A job back
# to pending, or whose insert may yet land, runs again (`retried`); one whose row landed is
# `published`; a failed or cancelled one counts as itself.
_RECHECK_FAILED = {"text_changed": "text_changed", "revision_conflict": "conflict"}
_RECHECK_SETTLED = {
    "pending": "retried",
    "processing": "retried",
    "ready": "published",
    "partial": "published",
}


def _raised_outcome(e: Exception, state: str) -> str:
    if isinstance(e, JobFailed) and e.code in _RECHECK_FAILED:
        return _RECHECK_FAILED[e.code]
    return _RECHECK_SETTLED.get(state, state)


def _is_recheck(job: dict[str, Any]) -> bool:
    return json.loads(job["options"] or "{}").get("recheck_hidden") is True


@dataclass(frozen=True)
class _Recheck:
    """What a recheck read and extracted, for its publish."""

    live: DocumentRow  # the live row whose text the extraction matched
    rendered: hidden_text.Rendered
    checked: bool  # whether the extraction checked for hidden text
    artifact: Artifact
    artifact_sha256: str  # '' for a synced document, whose artifact is not stored
    # The pages a source's write quoted after the item's text, kept as they are.
    unfurled: unfurl.Sections | None = None


async def _rechecked(job: dict[str, Any]) -> _Recheck:
    """The live document's original extracted again and rendered as its text was: as
    extracted when that is the stored text (one the screen left as it was, or one stored
    before the screen), else screened as the write that stored it screened it
    (`_screened_again`). A copy that quotes pages after its text is compared by the
    item's own text, which its original holds alone (`Sections.item_text`), and keeps
    its pages. JobFailed `revision_conflict` when the revision is no longer the one asked
    for, and `text_changed` when the text differs from it (nothing is published either
    way)."""
    from server.knowledge.domain import convert
    from server.knowledge.store import blobs

    artifact, _ = await _extract(job)
    blocks = json.loads(job["options"])["rendering"] == "blocks"
    rendered = render_text(artifact) if blocks else convert.artifact_markdown(artifact)
    # not served: the live row a recheck compares its extraction with
    live = await documents_repo.get_one(job["org"], job["namespace"], job["source_uri"])
    if live is None or live.revision != int(job["expected_revision"]):
        raise JobFailed("revision_conflict", "the document changed before it was re-checked")
    sections = unfurl.Sections.from_json(live.unfurl_json, live.content)
    own = sections.item_text(live.content) if sections is not None else live.content
    if rendered.content != own:
        artifact, rendered = await _screened_again(live, artifact, rendered, blocks=blocks)
    # Exactly, not by `content_sha256`, which folds whitespace and NFKC forms: the spans are
    # offsets into this text, and on a text that differs they would mark the wrong words.
    if rendered.content != own:
        raise JobFailed(
            "text_changed",
            f"the extracted text differs from revision {live.revision}; nothing was published",
        )
    # The screen's passages stay hidden as the write stored them: its spans on the live
    # row, cut per block with each block's format, which the extraction does not mark.
    checked = artifact.attrs.get("hidden_checked") is True
    kept = [sp for sp in hidden_text.row_spans(live) if sp.reason in hidden_text.SCREEN_REASONS]
    if kept:
        marks = screening.combined(
            hidden_text.HiddenMarks(rendered.spans, checked), kept, live.content
        )
        rendered = replace(rendered, spans=marks.spans if marks else ())
    sha = ""
    if blocks:  # an ingested document serves its artifact
        await _current(job)  # a deleted job stores no extracted text
        sha = await blobs.put(
            job["org"], job["namespace"], artifact.to_json(), uploader=str(job["user_id"])
        )
    return _Recheck(live, rendered, checked, artifact, sha, sections)


async def _screened_again(
    live: DocumentRow, artifact: Artifact, rendered: hidden_text.Rendered, *, blocks: bool
) -> tuple[Artifact, hidden_text.Rendered]:
    """`artifact`, an extraction of `live`'s original rendered as `rendered`, screened as
    the write that stored its text screened it: an ingested file's blocks one by one
    before the render (`screening.screen_artifact`), a synced file's Markdown as one text
    with its hidden passages carried onto the screened text. Under the policy of the
    source its tags name, its allow patterns and the decisions on its values
    (`screening.owner_policy`, an internal rewrite of stored text), so a text the screen
    changed (a tag character removed, a released value kept) reads as stored."""
    org, ns, uri = live.org, live.namespace, live.source_uri
    policy = await screening.owner_policy(org, ns, live.tags)
    if blocks:
        artifact, _ = await screening.screen_artifact(org, ns, uri, artifact, policy)
        return artifact, render_text(artifact)
    s = await screening.screen_text(
        org=org,
        namespace=ns,
        source_uri=uri,
        content=rendered.content,
        title="",
        description="",
        policy=policy,
    )
    carried = s.remapped(hidden_text.HiddenMarks(rendered.spans, checked=False))
    return artifact, hidden_text.Rendered(s.content, carried.spans if carried else (), {})


async def _run_recheck(job: dict[str, Any], lease: Any) -> str:
    """A hidden-text recheck: the live revision published again, its text unchanged, with
    the passages its original hid marked (`_publish_recheck`)."""
    try:
        r = await _rechecked(job)
        job = await _save(
            job,
            format=r.artifact.format,
            artifact_sha256=r.artifact_sha256,
            coverage=json.dumps(r.artifact.coverage.to_dict(), sort_keys=True),
            warnings=list(r.artifact.warnings),
        )
        chunks, rechunked = await _publish_recheck(job, r, lease)
    except Exception as e:  # noqa: BLE001 — every failure ends in a job state (`_after_failure`)
        # JobGone and LeaseLost propagate uncounted: the job was deleted or is another run's.
        state = await _after_failure(job, e)
        metrics.record_hidden_recheck(outcome=_raised_outcome(e, state))
        return state
    metrics.record_hidden_recheck(outcome="reflagged" if rechunked else "checked")
    await _save(
        job,
        state="ready",
        stage="",
        revision=r.live.revision,
        chunks=chunks,
        error_code="",
        error_message="",
        failure_class="",
    )
    log.info(
        "knowledge_ingest: %s/%s %s rechecked for hidden text at revision %d (%d passages)",
        job["org"],
        job["namespace"],
        job["source_uri"],
        r.live.revision,
        len(r.rendered.spans),
    )
    return "ready"


async def _recut_rows(
    job: dict[str, Any], r: _Recheck, *, version: int, keys: KeyProfile | None
) -> tuple[list[ChunkInsertRow], str, str]:
    """A synced document's chunks cut again with its new hidden passages apart, so no
    context or section path names a heading the original hid, and the pages a source's
    write quoted after its text apart, their chunks external text as its write stored
    them (`writes.chunk_text`): a turn-mapped document's windows snapped to its map's
    turns, each one's stored vector reused when its embedding input is unchanged, the
    rest embedded, and each keyed again by the key outputs of the profile that keys the
    row's chunks (`keys`, `key_outputs.keyed`), the new passages giving none. Each
    chunk's author kind is its turns', else the document's, once a write of the same
    text would decide kinds (`writes._plan`): every live process stores them, or the head
    holds one; '' before. Returns the rows, the content class their windows were sized by
    and the `keys` digest they were keyed under (`key_outputs.Keyed.digest`)."""
    from server.embedding import get_embedder
    from server.knowledge.app import key_outputs
    from server.knowledge.app.writes import embedding_texts, plan_text, with_held
    from server.knowledge.store import chunks as chunks_repo

    live, embedder = r.live, get_embedder()
    turn_map = (await discussion_writes.head_maps([live])).get(live.source_uri)
    shape = replace(window_settings.stored_shape(dict(live)), turns=turn_spans(turn_map))
    chunks = await plan_text(
        live.content,
        what="the document",
        marks=hidden_text.HiddenMarks(r.rendered.spans, r.checked),
        shape=shape,
        counter=embedder,
        unfurled=r.unfurled,
    )
    keyed = await key_outputs.keyed(
        keys,
        tags=live.tags,
        title=live.title,
        content=live.content,
        metadata=json_object(live.metadata),
        chunks=chunks,
        spans=r.rendered.spans,
    )
    chunks = keyed.chunks
    ranges = [(c.char_start, c.char_start + len(c.text)) for c in chunks]
    marks = hidden_text.chunk_marks(ranges, r.rendered.spans, live.hidden_visible)
    held = {i for i, m in enumerate(marks) if m.reason == hidden_text.HELD}
    inputs = [t for i, t in enumerate(embedding_texts(chunks)) if i not in held]
    vectors, _ = await _vectors(job, inputs, embedder, live=True)
    refine = bool(live.author_kind) or await fleet_at_cached(ifc.PROVENANCE_MIGRATION)
    rows = chunks_repo.build_chunk_rows(
        org=live.org,
        namespace=live.namespace,
        source_uri=live.source_uri,
        title=live.title,
        chunks=chunks,
        hidden=marks,
        contexts=[c.context for c in chunks],
        embeddings=with_held(vectors, len(chunks), held),
        tags=list(live.tags),
        metadata=live.metadata,
        doc_version=version,
        revision=live.revision,
        doc_format=live.format,
        embedding_model=embedder.model_name,
        embedding_dim=embedder.dim,
        now=datetime.now(UTC).replace(tzinfo=None),
        author={c: str(getattr(live, c)) for c in datasets_repo.AUTHOR},
        author_kinds=(
            provenance.chunk_author_kinds(ranges, turn_map, live.author_kind) if refine else None
        ),
        head=live,
        unfurl=unfurl.marks_for(r.unfurled, ranges),
    )
    return rows, chunks[0].content_class, keyed.digest


async def _rechunk_or_reflag(
    job: dict[str, Any], r: _Recheck, version: int
) -> tuple[int, bool, str, str | None]:
    """The revision's chunks for the recheck's row at `version`: cut again when the new
    passages change the section split of a synced document's text (`shape_changed`),
    show a passage of a text whose row keeps the sync as its author under a profile with
    a key output, or change at all where its chunks hold keys, else copied with their
    hidden flags set from the new passages when any changes; the item's profile is read
    only for a cut or a passage shown. The chunk count, whether chunks were written at
    `version`, the content class of the windows cut again ('' when none was), and the
    `keys` digest they were keyed under (None when none was cut again: copied chunks
    keep their keys)."""
    from server.knowledge.store import chunks as chunks_repo

    # not served: the chunks' text is only located in the live text the extraction matched
    live = r.live
    org, ns, uri = live.org, live.namespace, live.source_uri
    old_ranges = hidden_text.row_ranges(live)  # with the quoted pages, which stay apart
    quoted = r.unfurled.ranges() if r.unfurled is not None else ()
    new_ranges = sorted({*((sp.start, sp.end) for sp in r.rendered.spans), *quoted})
    # An ingested document's chunks follow its blocks, which a hidden passage never
    # opens, and hold no key of a key output.
    changed = not live.format and set(new_ranges) != set(old_ranges)
    if changed and hidden_text.shape_changed(live.content, old_ranges, new_ranges):
        return await _recut(job, r, version, await _key_profile(live))
    stored = await chunks_repo.revision_chunks(
        org, ns, uri, revision=live.revision, upto_version=live.version, content=True
    )
    # A copy keeps its chunks' keys, which a write gave them under the item's profile: a
    # passage hidden only now may hold a key its chunks hold, and one shown again a match
    # the write gave no key. Only then is the profile read.
    keyed = changed and any(c.keyed for c in stored)
    shown = changed and not set(old_ranges) <= set(new_ranges)
    if keyed or shown:
        profile = await _key_profile(live)
        if keyed or profile is not None:
            return await _recut(job, r, version, profile)
    marks = hidden_text.chunk_marks(
        hidden_text.locate(live.content, [c.content for c in stored]),
        r.rendered.spans,
        live.hidden_visible,
    )
    if all(
        (m.reason, m.passage, m.hidden) == (c.reason, c.passage, c.hidden)
        for m, c in zip(marks, stored, strict=True)
    ):
        return len(stored), False, "", None
    flags = chunks_repo.ChunkFlags(
        idx=tuple(c.chunk_idx for c in stored),
        reason=tuple(m.reason for m in marks),
        passage=tuple(m.passage for m in marks),
        hidden=tuple(m.hidden for m in marks),
    )
    await _save_version(job, version, live.version)
    if not await chunk_writes.copy_revision(
        org,
        ns,
        uri,
        revision=live.revision,
        upto_version=live.version,
        to_namespace=ns,
        to_version=version,
        to_revision=live.revision,
        flags=flags,
    ):
        raise BackendUnavailableError(
            "the re-marked chunks did not all land", operation="knowledge.ingest"
        )
    return len(stored), True, "", None


async def _key_profile(live: DocumentRow) -> KeyProfile | None:
    """The profile whose key outputs key `live`'s chunks (`key_outputs.key_profile`);
    None, with no read, for a row whose author is not the sync."""
    from server.knowledge.app import key_outputs

    return await key_outputs.key_profile(
        live.org, live.namespace, actor=live.actor, source_uri=live.source_uri, tags=live.tags
    )


async def _recut(
    job: dict[str, Any], r: _Recheck, version: int, keys: KeyProfile | None
) -> tuple[int, bool, str, str]:
    """The recheck's chunks cut again at `version` and keyed by `keys` (`_recut_rows`)
    and inserted, as `_rechunk_or_reflag` answers."""
    rows, recut, digest = await _recut_rows(job, r, version=version, keys=keys)
    # Recorded before the insert, so a run that stops after it is retired.
    await _save_version(job, version, r.live.version)
    await chunk_writes.insert_chunks(rows)
    return len(rows), True, recut, digest


def _recheck_row(
    job: dict[str, Any], r: _Recheck, head: DocumentRow, version: int
) -> DocumentInsertRow:
    """The recheck's row over `head`: its text, revision and writer kept, the passages the
    original hid marked, and for an ingested document the new artifact."""
    artifact = r.artifact
    extracted: dict[str, Any] = (
        {
            "artifact_sha256": r.artifact_sha256,
            "parser": f"{artifact.parser}/{artifact.parser_version}",
            "coverage": json.dumps(artifact.coverage.to_dict(), sort_keys=True),
        }
        if r.artifact_sha256
        else {}
    )
    return documents_repo.build_document_row(
        head,
        version=version,
        ingestion_id=job["ingestion_id"],
        hidden_checked=int(r.checked),
        hidden_json=hidden_text.spans_json(r.rendered.spans, checked=r.checked),
        **extracted,
    )


async def _head_to_recheck(live: DocumentRow) -> DocumentRow:
    """The source's head, read under its claim and judged for the recheck's route;
    JobFailed `revision_conflict` when it moved since `live` was read."""
    org, ns, uri = live.org, live.namespace, live.source_uri
    heads = await source_claims.heads_under_claim(org, ns, {uri: live})
    head = heads.rows[uri]
    if uri in heads.moved or head is None or head.superseded_at is not None:
        raise JobFailed("revision_conflict", "the document changed while it was re-checked")
    await document_rules.judge(
        "internal:recheck-hidden",
        org=org,
        namespace=ns,
        uri=uri,
        actor=RECHECK_HIDDEN_ACTOR,
        prior=head,
    )
    return head


async def _publish_recheck(job: dict[str, Any], r: _Recheck, lease: Any) -> tuple[int, bool]:
    """The recheck's row over the live head, under the source's claim, after its chunks
    (`_rechunk_or_reflag`); JobFailed `revision_conflict` when the head moved since it was
    read. Returns the chunk count and whether chunks were written. Failures are settled
    as `_publish`'s are."""
    org, ns, uri = job["org"], job["namespace"], job["source_uri"]
    if await _cancelled(job):
        raise JobFailed("cancelled", "cancelled before it was published")
    await _retire_unpublished(job)  # an earlier run's half-done publish
    live = r.live
    version = documents_repo.version_past(live.version)
    chunks, rechunked, recut, keys = await _rechunk_or_reflag(job, r, version)
    if not lease.held:  # another worker may have taken the job: it publishes, not this run
        raise LeaseLost(f"knowledge-ingest:{job['ingestion_id']}")
    in_flight = published = carried = False
    try:
        async with source_claims.holding_source(org, ns, uri):
            if await _cancelled(job):
                raise JobFailed("cancelled", "cancelled before it was published")
            head = await _head_to_recheck(live)
            row = _recheck_row(job, r, head, version)
            # The row keeps the head's text, and so its hash: the suites' read admits it.
            admission = await document_gate.admit(org, ns, [(uri, row["content_sha256"])])
            if head.format:  # an ingested document's tables keep serving
                await datasets.carry(org, ns, uri, head.version, version)
                carried = True
            effects = WriteContext.stored(
                row,
                route="knowledge.ingest",
                actor=RECHECK_HIDDEN_ACTOR,
                prior=head,
                keys_digest=keys,
            )
            await _current(job)  # a deleted job writes no document row
            in_flight = True
            try:
                landed = await _insert_document(row, head, admission, rechunked=rechunked)
            except OlderNotRetired:  # the row is in: the publish stands, and its effects
                in_flight, published = False, True
                metrics.record_knowledge_windows(recut, chunks)
                await document_effects.after_publish(effects)
                raise
            in_flight, published = False, True
            metrics.record_knowledge_windows(recut, chunks)
            if landed:
                await document_effects.after_publish(effects)
    except asyncio.CancelledError:
        if in_flight:
            lease.let_expire()
        raise
    except Exception as e:
        if in_flight and isinstance(e, _TRANSIENT) and _may_have_landed(e):
            lease.let_expire()
            raise _InsertUncertain(e) from e
        if published:
            raise _AfterRow(live.revision, OlderNotRetired.unwrap(e)) from e
        if carried:  # shielded: a cancelled run's cleanup still runs
            await asyncio.shield(datasets_repo.forget(org, ns, [uri], only=version))
        raise
    return chunks, rechunked


async def take_and_run(job: dict[str, Any], *, lane: Lane = Lane.INGEST) -> str | None:
    """Run `job` under its lease, renewed, after reading it again under the
    lease: None when another worker holds it, it is no longer open, it is not of the
    caller's `lane` (a worker never runs the other lane's job, so a lagging replica's row
    sends no media through the ingest queue), it waits behind an earlier open job of its
    source (`_take`), it was deleted while it ran, or the lease was lost (the job
    is another worker's then, or its row is gone). A run whose job row is gone, at a
    read, a save, its dataset catalog write or the one read after a lost lease, deletes
    the chunk version it saved as its own clock stamp and sent no document row for
    (`_drop_unsent`). A job in a mirror runs whole, its lease included, inside the
    private scope (`private_sync.scope`)."""
    private = is_mirror_name(str(job["namespace"]))
    with private_sync.scope() if private else contextlib.nullcontext():
        return await _take_and_run(job, lane)


async def _take_and_run(job: dict[str, Any], lane: Lane) -> str | None:
    taken = await _take(job)
    if taken is None:
        return None
    lease, row = taken
    reset = _RUN_TOKEN.set(None if row is None else lease.token)
    unsent = _UNSENT.set(None)
    try:
        async with lease.renewed():
            current = row if row is not None else await _read(job)
            if current is None or current["state"] not in OPEN_STATES:
                return None
            if media.in_transcribe_lane(current) != (lane is Lane.TRANSCRIBE):
                return None
            # A due row read from a lagging replica can name a job that has since been put
            # back to wait out a retry delay: it is not due yet. Only a due time moved past
            # the row's counts, so a fresh job whose writer's clock runs ahead of this one
            # is not held back.
            now = datetime.now(UTC).replace(tzinfo=None)
            if current["state"] == "pending" and current["next_attempt_at"] > max(
                now, job["next_attempt_at"]
            ):
                return None
            # Its own publish first: a published revision stays published, even
            # if a cancel came after it.
            if (revision := await _own_publish(current)) is not None:
                return await _finish_published(current, revision, counted=False)
            if await _overtaken(current):
                return await _end(
                    current,
                    "failed",
                    "revision_conflict",
                    "a later write of this source landed after this job began to publish",
                )
            if await _cancelled(current):
                return await _end(
                    current, "cancelled", "cancelled", "cancelled before it was published"
                )
            return await run(current, lease)
    except JobGone:
        await _deleted(job)
        return None
    except LeaseLost:
        # A renewal that finds no row loses the lease too: the job is read once to tell.
        if await _gone(job):
            await _deleted(job)
        else:
            log.warning("knowledge_ingest: lost the lease of job %s", job["ingestion_id"])
        return None
    finally:
        _UNSENT.reset(unsent)
        _RUN_TOKEN.reset(reset)


async def _take(job: dict[str, Any]) -> tuple[leases.Lease, dict[str, Any] | None] | None:
    """The lease a run of `job` holds it under, and the job as the take read it when
    Postgres holds it (None: the run reads it under the lease, `_read`); None when another
    run holds it, or it is gone, expired, ended or waits behind an earlier open job of its
    source.

    Under ClickHouse alone the lease is the deployment-wide one on the job's id. Under the
    Postgres authority the job is taken there (`pg_jobs.take`: its row's token and
    `lease_until`, no Keeper statement), and its saves carry the take's token; a job
    Postgres does not hold is not run, whatever ClickHouse holds of it."""
    if not pg.enabled():
        lease = await leases.take(ingest_jobs.lease_name(job["ingestion_id"]), ttl_s=JOB_LEASE_S)
        return None if lease is None else (lease, None)
    key = (job["org"], job["namespace"], job["ingestion_id"])
    held = await pg_jobs.get(*key)
    if held is None or held["state"] not in OPEN_STATES:
        return None
    if held["updated_at"] < datetime.now(UTC).replace(tzinfo=None) - pg_jobs.TTL:
        return None  # expired: `pg_jobs.expire` deletes it
    if await pg_jobs.earlier_open(held):
        return None
    taken = await pg_jobs.take(*key, ttl_s=JOB_LEASE_S)
    return None if taken is None else (taken, taken.row)


async def _read(job: dict[str, Any]) -> dict[str, Any] | None:
    """Under the ClickHouse authority, the job read again under the lease on its id; None
    when it is gone."""
    # Sequentially consistent: the run that held the lease before may have just ended
    # the job on another replica, and the worker takes the next job at once.
    with sequential_reads():
        return await ingestions.get_ingestion(job["org"], job["namespace"], job["ingestion_id"])
