"""Archive imports of chat sources (docs/architecture/document-sources.md#archive-import):
the fleet gate every writer of an import job passes first, and
`knowledge.source.import_archive`, which records a dry run as a job, confirms its preview,
cancels one, or counts and then undoes what one wrote.

Every refusal comes before anything is written, in this order: the fleet gate, the mode,
the source's kind, the caller's upload parts (scope, uploader and expiry), the export's
size, then, under the org's claim and the namespace's sources lease, the source's one
open job and the org's job cap. A confirm names the source and the preview's hash, and
is checked under the same claim and lease. An undo names an ended job: its dry run counts
the documents the job wrote that still carry it and stores the count with a hash, and its
confirm names the source and that hash, which one count at the dry run's as_of must give
again, before it is checked under the claim and the lease. The source's sync turns
preview a recorded job, import a confirmed one and undo one (`archive_leg`); the failed
imports of the namespaces a caller administers are among `ops.incidents`' failing sources
(`failed_in`, `administered`).
"""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import hmac
import json
import logging
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Final, Literal, NoReturn
from uuid import UUID

from server.auth import machines
from server.core import ch, leases, pg
from server.core.datetimes import iso_utc_ms, naive_utc_now, utc_now
from server.core.errors import (
    ImportInProgressError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    SourceReplacedError,
    ValidationError,
)
from server.knowledge.api.models_archive_import import (
    ArchiveChannelCountOut,
    ArchiveCountsOut,
    ArchiveUndoOut,
    KnowledgeSourceArchiveImport,
    KnowledgeSourceImportArchiveInput,
    KnowledgeSourceImportArchiveOutput,
)
from server.knowledge.app import address_copies, document_rules, source_controls, sources
from server.knowledge.domain.archive_jobs import (
    ARCHIVE_IMPORT_MIGRATION,
    ENDED,
    SOURCE_REMOVED,
    STOPPABLE,
    UNDOING,
    DecisionRow,
    JobRow,
    JobView,
    UndoCounts,
    effective_state,
    is_active,
    is_open,
    last_change,
    new_job_id,
    undo_documents,
    undo_values,
)
from server.knowledge.domain.slack_archive import (
    ARCHIVE_KINDS,
    BY_CHANNEL_MAX,
    MAX_ARCHIVE_PARTS,
    TOO_LARGE_REMEDY,
    ArchiveCounts,
    gib,
    job_prefix,
)
from server.knowledge.domain.source_controls import (
    PREVIEW_TTL,
    bucket_of,
    digest_head,
    utc_instant,
)
from server.knowledge.domain.sources import (
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    home,
    json_object,
    normalize_name,
    shown,
)
from server.knowledge.store import archive_imports, ingestions, pg_uploads
from server.knowledge.store import sources as sources_store
from server.memory.app.provenance import writer_actor
from server.memory.domain.trust import fold_principal
from server.observability import audit
from server.settings import settings

log = logging.getLogger(__name__)

# The modes this build serves, in the order a refusal names them.
SERVED_MODES: Final = ("dry_run", "confirm", "cancel_job", "undo_job")
_MODE_TEXT = (
    "an archive import has no default mode: send dry_run with upload_ids to preview one, "
    "confirm with preview_sha256 to start a previewed one, cancel_job to stop one, or "
    "undo_job with dry_run to count what one wrote, then with confirm and that "
    "preview_sha256 to remove it"
)
_STALE = (
    "the archive import preview expired or no longer matches; run the dry run again and "
    "confirm its preview_sha256"
)
_UNDO_STALE = (
    "the undo preview expired or no longer matches; run the undo dry run again and confirm "
    "its preview_sha256"
)
# not a setting: publication to ClickHouse runs within seconds of a write
PUBLICATION_RETRY_S: Final = 30
# The org's claim, which serializes the cap check and a new job's insert across the org's
# namespaces.
ORG_CLAIM_TTL_S: Final = 30.0  # not a setting: a bound on a few reads and three inserts
# not a setting: a dry run waits for the org's claim as long as for the sources lease
ORG_CLAIM_WAIT_S: Final = 5.0
BUSY_RETRY_S: Final = 60  # not a setting: a hint, and an import job runs for minutes to hours
# Jobs of a source read to find its open one: a source holds one open job at a time, and
# an older one is history.
JOBS_READ: Final = 20
# Jobs `knowledge.source.inspect` lists, of the JOBS_READ newest.
INSPECT_JOBS: Final = 5
# The failed imports of an org read for `ops.incidents`, newest first, and how long one
# read, or one that failed, serves the org's callers; the admin filter runs per caller.
FAILING_READ: Final = 100  # not a setting: an org fails few imports within a week
FAILING_TTL_S: Final = 30.0  # not a setting: a polled ops.incidents reads twice a minute


async def require_fleet() -> None:
    """503 `rollout_incomplete` until every live process runs the archive import table's
    migration (docs/architecture/rolling-upgrades.md): a build before it would sweep an
    open job's upload parts and retire an imported copy the chat API no longer returns. An
    unread fleet refuses too. The op checks first, before it writes anything, so the
    refusal is resendable on an op that is not idempotent too (`retryable`)."""
    if not await machines.fleet_at(ch.get_client(), ARCHIVE_IMPORT_MIGRATION):
        raise OverloadedError(
            machines.ROLLOUT_INCOMPLETE,
            retry_after_s=30,
            reason="rollout_incomplete",
            retryable=True,
        )


async def handle_import_archive(
    input: KnowledgeSourceImportArchiveInput,
) -> KnowledgeSourceImportArchiveOutput:
    with ch.query_tag("knowledge.archive_import.op"):
        # The gate first: a client's empty probe learns a rollout before it uploads.
        await require_fleet()
        mode = mode_of(input)
        if mode == "probe":
            await _probe(input.org)
        src = await sources._source_or_404(input.org, input.namespace, input.name)
        sources._require_served(src)
        if src.kind not in ARCHIVE_KINDS:
            raise ValidationError(
                f"source {shown(src.name)} is a {src.kind} source; only a chat source imports "
                "its platform's workspace export",
                code="ARCHIVE_KIND_UNSUPPORTED",
            )
        handler = {
            "dry_run": _dry_run,
            "confirm": _confirm,
            "cancel": _cancel,
            "undo_dry_run": _undo_preview,
            "undo_confirm": _undo_confirm,
        }[mode]
        return await handler(input, src)


Mode = Literal["dry_run", "confirm", "cancel", "probe", "undo_dry_run", "undo_confirm"]


def mode_of(input: KnowledgeSourceImportArchiveInput) -> Mode:
    """The one mode `input` asks for; `probe` for a dry run with no `upload_ids`, which a
    client sends to learn the limits before it uploads. Either of `confirm` and
    `preview_sha256` asks for a confirm, of the undo when `undo_job` is sent."""
    confirming = bool(input.confirm or input.preview_sha256)
    if input.undo_job:
        return _undo_mode(input, confirming=confirming)
    sent = [
        m
        for m, on in (
            ("dry_run", input.dry_run),
            ("confirm", confirming),
            ("cancel_job", input.cancel_job),
        )
        if on
    ]
    if len(sent) > 1:
        raise _conflict(f"send one mode per request: {' and '.join(sent)} were sent together")
    if sent and sent[0] != "dry_run":
        if input.upload_ids or input.channels or input.since or input.until:
            alone = "confirm and preview_sha256 are" if confirming else "cancel_job is"
            raise _conflict(f"{alone} sent alone")
    if input.dry_run:
        return "dry_run" if input.upload_ids else "probe"
    if not sent:
        raise ValidationError(_MODE_TEXT, code="MODE_REQUIRED", modes=list(SERVED_MODES))
    return "confirm" if confirming else "cancel"


def _undo_mode(
    input: KnowledgeSourceImportArchiveInput, *, confirming: bool
) -> Literal["undo_dry_run", "undo_confirm"]:
    if input.cancel_job or input.upload_ids or input.channels or input.since or input.until:
        raise _conflict("undo_job goes with dry_run, or with confirm and preview_sha256, alone")
    if input.dry_run and confirming:
        raise _conflict("send one mode per request: dry_run and confirm were sent together")
    if input.dry_run:
        return "undo_dry_run"
    if confirming:
        return "undo_confirm"
    raise ValidationError(_MODE_TEXT, code="MODE_REQUIRED", modes=list(SERVED_MODES))


def _conflict(message: str) -> ValidationError:
    return ValidationError(message, code="MODES_CONFLICT", modes=list(SERVED_MODES))


async def _probe(org: str) -> NoReturn:
    """The empty dry run: 503 `busy` when the org is at its job cap, else 422
    MODE_REQUIRED with the limits, so a client learns both before it uploads anything. One
    read, no write; the dry run checks the cap again under the org's claim."""
    _refuse_cap(await archive_imports.active_in_org(org), utc_now())
    raise ValidationError(
        "a dry run needs upload_ids",
        code="MODE_REQUIRED",
        modes=list(SERVED_MODES),
        max_bytes=settings.knowledge_source_archive_max_bytes,
        max_parts=MAX_ARCHIVE_PARTS,
    )


async def _dry_run(
    input: KnowledgeSourceImportArchiveInput, src: KnowledgeSource
) -> KnowledgeSourceImportArchiveOutput:
    actor = writer_actor()
    parts = await _parts(src, input.upload_ids)
    total = sum(int(p["size"]) for p in parts)
    limit = settings.knowledge_source_archive_max_bytes
    if total > limit:
        raise ValidationError(
            f"the export's parts hold {gib(total)} GiB, over the {gib(limit)} GiB this server "
            f"takes; {TOO_LARGE_REMEDY}",
            code="ARCHIVE_TOO_LARGE",
            archive_bytes=total,
            max_bytes=limit,
        )
    async with _under_claim(src) as (fresh, now, jobs):
        _refuse_open(fresh, jobs, now)
        _refuse_cap(await archive_imports.active_in_org(fresh.org), now)
        # A newer dry run replaces a preview nobody confirmed.
        superseded = [v.job for v in jobs if effective_state(v, now) == "previewed"]
        for old in superseded:
            await archive_imports.insert_decision(
                _decision(old, "cancel", actor, now, reason="superseded")
            )
        job = _new_job(fresh, input, parts, total, now)
        preview = _decision(job, "preview", actor, now)
        await archive_imports.insert_job(job)
        await archive_imports.insert_decision(preview)
        starts_after = await sources.ask_turn(fresh)
    await audit.emit(
        "knowledge.source.archive_import.preview",
        org=fresh.org,
        namespace=fresh.namespace,
        actor=actor,
        subject={
            "source_name": fresh.name,
            "job_id": job.job_id,
            "parts": len(parts),
            "archive_bytes": total,
            "channels": len(input.channels),
            "superseded": [j.job_id for j in superseded],
        },
    )
    log.info("archive import %s/%s: job %s dry_run", fresh.namespace, fresh.name, job.job_id)
    return KnowledgeSourceImportArchiveOutput(
        name=fresh.name,
        job=view(JobView(job, {"preview": preview}), now),
        starts_after=starts_after,
    )


async def _confirm(
    input: KnowledgeSourceImportArchiveInput, src: KnowledgeSource
) -> KnowledgeSourceImportArchiveOutput:
    """Start the source's previewed job whose hash the caller sends: a `confirm` decision
    and a turn. The name is checked first, then the hash against the newest previewed job
    (an expired, superseded or cancelled preview is none); a confirm of the hash already
    written answers that job again. Checked again under the org's claim and the sources
    lease, where the job's start counts toward the org's cap."""
    actor = writer_actor()
    jobs = await jobs_of(src)
    now = utc_instant(utc_now())
    if normalize_name(input.confirm) != src.name:
        raise ValidationError(
            f"Type the source's name ({shown(src.name)}) in `confirm` to import this archive.",
            code="CONFIRM_REQUIRED",
            **_job_detail(_previewed(jobs, now) or _newest(jobs), now),
        )
    if (repeat := _confirmed(jobs, input.preview_sha256)) is not None:
        return _repeat(src, repeat, now)
    _require_preview(jobs, input.preview_sha256, now)
    async with _under_claim(src) as (fresh, now, jobs):
        if (repeat := _confirmed(jobs, input.preview_sha256)) is not None:
            return _repeat(fresh, repeat, now)  # a confirm sent twice at once
        target = _require_preview(jobs, input.preview_sha256, now)
        _refuse_open(fresh, (v for v in jobs if v is not target), now)
        _refuse_cap(await archive_imports.active_in_org(fresh.org), now)
        confirm = _decision(target.job, "confirm", actor, now, sha256=input.preview_sha256)
        await archive_imports.insert_decision(confirm)
        starts_after = await sources.ask_turn(fresh)
    preview = ArchiveCounts.from_json(target.job.preview)
    await audit.emit(
        "knowledge.source.archive_import.confirm",
        org=fresh.org,
        namespace=fresh.namespace,
        actor=actor,
        subject={
            "source_name": fresh.name,
            "job_id": target.job.job_id,
            "documents": preview.documents,
            "messages": preview.messages,
        },
    )
    log.info("archive import %s/%s: job %s confirm", fresh.namespace, fresh.name, target.job.job_id)
    confirmed = JobView(target.job, {**target.decisions, "confirm": confirm})
    return KnowledgeSourceImportArchiveOutput(
        name=fresh.name, job=view(confirmed, now), starts_after=starts_after
    )


@contextlib.asynccontextmanager
async def _under_claim(
    src: KnowledgeSource,
) -> AsyncIterator[tuple[KnowledgeSource, datetime, list[JobView]]]:
    """The org's claim, then the namespace's sources lease, the order every writer of a job
    takes them; under both, the source read again, the time and its jobs."""
    async with leases.holding(
        f"knowledge_archive_import:{src.org}",
        ttl_s=ORG_CLAIM_TTL_S,
        wait_s=ORG_CLAIM_WAIT_S,
        settle_writes=True,
    ) as mine:
        if not mine:
            raise _busy("another archive import of this org is being recorded")
        async with sources.sources_lease(src.org, src.namespace):
            fresh = await _fresh(src)
            now = utc_instant(utc_now())
            yield fresh, now, await jobs_of(fresh)


def _repeat(
    src: KnowledgeSource, found: JobView, now: datetime
) -> KnowledgeSourceImportArchiveOutput:
    """A confirm already written, answered again: no row, no turn and no audit."""
    return KnowledgeSourceImportArchiveOutput(name=src.name, job=view(found, now), starts_after="")


def _previewed(jobs: Sequence[JobView], now: datetime) -> JobView | None:
    """The newest job reading `previewed`: one a confirm may start."""
    return next((v for v in jobs if effective_state(v, now) == "previewed"), None)


def _newest(jobs: Sequence[JobView]) -> JobView | None:
    return jobs[0] if jobs else None


def _confirmed(jobs: Sequence[JobView], sha256: str) -> JobView | None:
    """The job a confirm of `sha256` already started; an empty hash matches none."""
    for found in jobs:
        confirm = found.decisions.get("confirm")
        if sha256 and confirm is not None and hmac.compare_digest(confirm.decided_sha256, sha256):
            return found
    return None


def _require_preview(jobs: Sequence[JobView], sha256: str, now: datetime) -> JobView:
    """The newest previewed job when its hash is `sha256`, else 409 `preview_stale` with
    the job the caller would see now. An empty hash is stale, never a match."""
    target = _previewed(jobs, now)
    if target is None or not sha256 or not hmac.compare_digest(sha256, target.job.preview_sha256):
        raise PreconditionFailedError(
            _STALE, reason="preview_stale", **_job_detail(target or _newest(jobs), now)
        )
    return target


def _job_detail(found: JobView | None, now: datetime) -> dict[str, Any]:
    """A refusal's `job`: the job as the op answers it, with its current counts."""
    return {"job": view(found, now).model_dump(mode="json")} if found is not None else {}


async def _cancel(
    input: KnowledgeSourceImportArchiveInput, src: KnowledgeSource
) -> KnowledgeSourceImportArchiveOutput:
    async with sources.sources_lease(src.org, src.namespace):
        fresh = await _fresh(src)
        found = await _job_of(fresh, input.cancel_job)
        now = utc_instant(utc_now())
        state = effective_state(found, now)
        # Before the answer for a job that stops nothing: the undo of a cancelled import
        # still carries that import's cancel.
        if state in UNDOING:
            raise PreconditionFailedError(
                "an undo cannot be stopped; wait for it to end, then import the archive "
                "again to bring its documents back",
                reason="undo_not_cancellable",
                job_id=found.job.job_id,
            )
        if state not in STOPPABLE:  # ended, or already stopping: nothing to stop
            return KnowledgeSourceImportArchiveOutput(
                name=fresh.name, job=view(found, now), starts_after=""
            )
        actor = writer_actor()
        cancel = _decision(found.job, "cancel", actor, now, reason="cancelled")
        await archive_imports.insert_decision(cancel)
        # A previewed or queued job reads cancelled at once; a previewing or running job
        # stops at its next member, in the turn asked for here.
        starts_after = ""
        if state in ("previewing", "running"):
            starts_after = await sources.ask_turn(fresh)
    await audit.emit(
        "knowledge.source.archive_import.cancel",
        org=fresh.org,
        namespace=fresh.namespace,
        actor=actor,
        subject={"source_name": fresh.name, "job_id": found.job.job_id, "state": state},
    )
    log.info("archive import %s/%s: job %s cancel", fresh.namespace, fresh.name, input.cancel_job)
    cancelled = JobView(found.job, {**found.decisions, "cancel": cancel})
    return KnowledgeSourceImportArchiveOutput(
        name=fresh.name, job=view(cancelled, now), starts_after=starts_after
    )


async def _undo_preview(
    input: KnowledgeSourceImportArchiveInput, src: KnowledgeSource
) -> KnowledgeSourceImportArchiveOutput:
    """Count the documents an undo of the job would remove now and store the count, with
    the hash a confirm sends back within PREVIEW_TTL. Every dry run stores its row, a zero
    count with no hash included, so it replaces the job's older one; the answer holds this
    call's figures."""
    found = await _job_of(src, input.undo_job)
    await _require_undoable(src, found)
    now = utc_instant(utc_now())
    as_of = bucket_of(now)
    n, sha = await _undo_figures(src, found.job, as_of)
    actor = writer_actor()
    counted = replace(
        _decision(found.job, "undo_preview", actor, _after_undo(found, now)),
        preview=json.dumps({"as_of": iso_utc_ms(as_of), "documents": n}, sort_keys=True),
        preview_sha256=sha if n else "",  # nothing to remove: no hash to confirm
        expires_at=now + PREVIEW_TTL if n else None,
    )
    await archive_imports.insert_decision(counted)
    await audit.emit(
        "knowledge.source.archive_import.undo_preview",
        org=src.org,
        namespace=src.namespace,
        actor=actor,
        subject={
            "source_name": src.name,
            "job_id": found.job.job_id,
            "documents": n,
            "preview_sha256": counted.preview_sha256,
        },
    )
    log.info("archive import %s/%s: job %s undo dry_run", src.namespace, src.name, input.undo_job)
    previewed = JobView(found.job, {**found.decisions, "undo_preview": counted})
    return KnowledgeSourceImportArchiveOutput(
        name=src.name, job=view(previewed, now), starts_after=""
    )


async def _undo_confirm(
    input: KnowledgeSourceImportArchiveInput, src: KnowledgeSource
) -> KnowledgeSourceImportArchiveOutput:
    """Start the undo of the job whose undo preview the caller confirms: the source's name
    first, and a confirm of the hash an undo already took answers the job again, as an
    import's repeated confirm does; then the job's state and the stored preview's hash and
    expiry, with nothing counted; then one count at the preview's as_of, which must give
    the same hash. Checked again under the org's claim and the sources lease, with no
    count, where the undo counts toward the org's cap."""
    found = await _job_of(src, input.undo_job)
    stored = found.decisions.get("undo_preview")
    if normalize_name(input.confirm) != src.name:
        counted = {"undo": {"documents": undo_documents(stored)}} if stored else {}
        raise ValidationError(
            f"Type the source's name ({shown(src.name)}) in `confirm` to remove these documents.",
            code="CONFIRM_REQUIRED",
            **counted,
        )
    now = utc_instant(utc_now())
    if _taken_by_undo(found, input.preview_sha256):
        return _repeat(src, found, now)
    await _require_undoable(src, found)
    _, as_of = _stored_preview(found, input.preview_sha256, now)
    n, sha = await _undo_figures(src, found.job, as_of)
    if not n:
        raise PreconditionFailedError(
            f"No document of job {found.job.job_id} is left to remove: each one was "
            "rewritten or removed since.",
            reason="nothing_to_undo",
            job_id=found.job.job_id,
        )
    if not hmac.compare_digest(sha, input.preview_sha256):
        raise PreconditionFailedError(_UNDO_STALE, reason="preview_stale", undo={"documents": n})
    actor = writer_actor()
    async with _under_claim(src) as (fresh, now, jobs):
        found = await _job_of(fresh, input.undo_job)
        if _taken_by_undo(found, input.preview_sha256):
            return _repeat(fresh, found, now)  # a confirm sent twice at once
        await _require_undoable(fresh, found, check_publication=False)
        stored, _ = _stored_preview(found, input.preview_sha256, now)
        _refuse_open(fresh, (v for v in jobs if v.job.job_id != found.job.job_id), now)
        _refuse_cap(await archive_imports.active_in_org(fresh.org), now)
        # After the job's last undo, and at or after the preview it takes (`_taken`).
        at = max(_after_undo(found, now), stored.created_at)
        undo = replace(
            _decision(found.job, "undo", actor, at, sha256=input.preview_sha256),
            preview=stored.preview,
        )
        await archive_imports.insert_decision(undo)
        starts_after = await sources.ask_turn(fresh)
    await audit.emit(
        "knowledge.source.archive_import.undo",
        org=fresh.org,
        namespace=fresh.namespace,
        actor=actor,
        subject={
            "source_name": fresh.name,
            "job_id": found.job.job_id,
            "documents": n,
            "preview_sha256": input.preview_sha256,
        },
    )
    log.info("archive import %s/%s: job %s undo", fresh.namespace, fresh.name, input.undo_job)
    queued = JobView(found.job, {**found.decisions, "undo": undo})
    return KnowledgeSourceImportArchiveOutput(
        name=fresh.name, job=view(queued, now), starts_after=starts_after
    )


async def _job_of(src: KnowledgeSource, job_id: str) -> JobView:
    """The source's job `job_id`, else the one answer for an unknown or foreign job."""
    found = await archive_imports.job(src.org, src.namespace, src.name, job_id)
    if found is None or found.job.source_id != src.source_id:
        raise no_job(job_id, src)
    return found


async def _require_undoable(
    src: KnowledgeSource, found: JobView, *, check_publication: bool = True
) -> None:
    """Refuse an undo of `found` now: 409 while it is open or stalled, or while it still
    reads as its preview's outcome (previewed, expired, superseded or refused), and, with
    `check_publication`, 503 while a document under its addresses still owes its
    publication. A job that ended may be undone, one that wrote nothing too. A caller asks
    with `check_publication` before it counts or writes anything, so that refusal is
    resendable on an op that is not idempotent too (`retryable`)."""
    job_id = found.job.job_id
    now = utc_instant(utc_now())
    _refuse_open(src, (found,), now)
    state = effective_state(found, now)
    if state == "stalled":
        raise PreconditionFailedError(
            f"Job {job_id} stopped without progress. The source's next sync turn ends it; "
            "undo it then.",
            reason="job_stalled",
            job_id=job_id,
        )
    if state not in ENDED:
        raise PreconditionFailedError(
            f"Job {job_id} imported nothing: it ended {state}. Only a confirmed import can be "
            "undone.",
            reason="not_imported",
            job_id=job_id,
        )
    if check_publication and not await publication_settled(src, found.job.team_id):
        raise OverloadedError(
            "Documents of this source are still being published. Try again in "
            f"{PUBLICATION_RETRY_S} seconds.",
            retry_after_s=PUBLICATION_RETRY_S,
            reason="publication_pending",
            retryable=True,
        )


async def publication_settled(src: KnowledgeSource, team_id: str) -> bool:
    """Whether no document the sync worker wrote under the address prefix of `team_id`'s
    export, live or tombstone, still owes its publication to ClickHouse (none does under
    the ClickHouse authority), so ClickHouse holds each address of a job at its newest
    version. Bounded by the prefix: another source's owed documents never hold it back."""
    ns, _ = home(src)
    return not await address_copies.owed(src.org, ns, job_prefix(team_id), SYNC_WORKER_ACTOR)


async def _undo_figures(src: KnowledgeSource, job: JobRow, as_of: datetime) -> tuple[int, str]:
    """The documents an undo of `job` would remove now and their preview hash at `as_of`,
    in one aggregate."""
    ns, tag = home(src)
    head = digest_head(undo_values(job.job_id, job.source_id), as_of)
    return await archive_imports.undo_figures(
        src.org, ns, job_prefix(job.team_id), tag, job.job_id, head
    )


def _stored_preview(found: JobView, sha256: str, now: datetime) -> tuple[DecisionRow, datetime]:
    """The job's undo preview and its as_of when its hash is `sha256` and has not expired;
    else 409 `preview_stale` with no count. A dry run that counted nothing stored no hash,
    which no confirm matches."""
    stored = found.decisions.get("undo_preview")
    if (
        stored is not None
        and stored.preview_sha256
        and stored.expires_at is not None
        and stored.expires_at > now
        and hmac.compare_digest(stored.preview_sha256, sha256)
    ):
        as_of = json_object(stored.preview).get("as_of")
        try:
            return stored, utc_instant(datetime.fromisoformat(str(as_of)))
        except ValueError:
            pass
    raise PreconditionFailedError(_UNDO_STALE, reason="preview_stale")


def _taken(found: JobView) -> DecisionRow | None:
    """The undo that took the job's newest undo preview: decided at or after it, with its
    hash. None while the preview's hash waits on a confirm."""
    counted, undo = found.decisions.get("undo_preview"), found.decisions.get("undo")
    if counted is None or undo is None or undo.created_at < counted.created_at:
        return None
    return undo if undo.decided_sha256 == counted.preview_sha256 else None


def _taken_by_undo(found: JobView, sha256: str) -> bool:
    """Whether an undo already took `sha256`, the job's newest undo preview's hash: a
    confirm sent again, or twice at once."""
    taken = _taken(found)
    return taken is not None and hmac.compare_digest(taken.decided_sha256, sha256)


def _after_undo(found: JobView, now: datetime) -> datetime:
    """When an undo dry run or confirm of the job is decided: after the job's last undo,
    even from a replica whose clock lags. A new dry run's hash then never reads as taken
    by that undo (`_taken`), and the worker reads a new undo as one it has not taken up."""
    last = found.decisions.get("undo")
    return max(now, last.created_at + timedelta(milliseconds=1)) if last is not None else now


async def _parts(src: KnowledgeSource, upload_ids: Sequence[UUID]) -> list[Mapping[str, Any]]:
    """The upload rows of `upload_ids`, in their order, read at once: each must be the
    caller's, in the source's namespace and unexpired, as an ingest checks its upload."""
    wanted = [str(u) for u in upload_ids]
    if pg.enabled():
        found = await pg_uploads.get_many(src.org, src.namespace, wanted)
    else:
        # The uploads' replica wrote the rows; this call may land on another one.
        with ch.own_write_reads():
            found = await ingestions.get_uploads(src.org, src.namespace, wanted)
    actor = document_rules.review_actor()
    now = naive_utc_now()  # both stores answer naive UTC
    parts: list[Mapping[str, Any]] = []
    for i, upload_id in enumerate(wanted):
        row = found.get(upload_id)
        # Another writer's upload, or one of another namespace, is not found either.
        if row is None or row["actor"] != actor:
            raise NotFoundError("no upload of this id in the namespace", index=i)
        if row["expires_at"] <= now:
            raise PreconditionFailedError("the upload expired; upload the file again", index=i)
        parts.append(row)
    return parts


async def _fresh(src: KnowledgeSource) -> KnowledgeSource:
    """The source read again under the sources lease: a call meant for the source it read
    must not act on another added under the name meanwhile."""
    with ch.sequential_reads():
        fresh = await sources._source_or_404(src.org, src.namespace, src.name)
    if fresh.source_id != src.source_id:
        raise SourceReplacedError(
            f"source {shown(src.name)} was removed and added again; send the call again for "
            "the current source"
        )
    return fresh


async def jobs_of(src: KnowledgeSource) -> list[JobView]:
    """The source's JOBS_READ newest jobs, leaving out those of an earlier source of the
    name."""
    jobs = await archive_imports.jobs_of(src.org, src.namespace, src.name, limit=JOBS_READ)
    return [v for v in jobs if v.job.source_id == src.source_id]


def _refuse_open(src: KnowledgeSource, jobs: Iterable[JobView], now: datetime) -> None:
    """409 IMPORT_IN_PROGRESS while the source holds an open job: one job at a time."""
    for found in jobs:
        state = effective_state(found, now)
        if is_open(state):
            # A cancel stops a previewing, queued or running job, and nothing else.
            step = "stop it with cancel_job, or wait for it to end"
            raise ImportInProgressError(
                f"source {shown(src.name)} has archive import job {found.job.job_id} {state}; "
                + (step if state in STOPPABLE else "wait for it to end"),
                job_id=found.job.job_id,
                state=state,
            )


def _refuse_cap(jobs: Iterable[JobView], now: datetime) -> None:
    """503 `busy` while the org runs its limit of jobs. A state this build does not know
    counts, so the cap fails closed while two builds serve."""
    limit = settings.knowledge_source_archive_jobs_max_per_org
    if sum(is_active(effective_state(v, now)) for v in jobs) >= limit:
        raise _busy(
            f"this org already runs {limit} archive import jobs, its limit "
            "(knowledge_source_archive_jobs_max_per_org)"
        )


def _busy(why: str) -> OverloadedError:
    return OverloadedError(
        f"{why}; try again once one ends", retry_after_s=BUSY_RETRY_S, reason="busy"
    )


def no_job(job_id: str, src: KnowledgeSource) -> NotFoundError:
    """The one answer for a job that is unknown, another source's, or out of the caller's
    scope: the same text and body for each."""
    return NotFoundError(f"no archive import job {job_id} on source {shown(src.name)}")


def _new_job(
    src: KnowledgeSource,
    input: KnowledgeSourceImportArchiveInput,
    parts: Sequence[Mapping[str, Any]],
    total: int,
    now: datetime,
) -> JobRow:
    """A previewing job. It has no expiry: its parts were checked unexpired just now, and
    from its insert on the job holds them; the preview's expiry is set when it ends."""
    return JobRow(
        org=src.org,
        namespace=src.namespace,
        source_name=src.name,
        source_id=src.source_id,
        job_id=new_job_id(),
        state="previewing",
        created_at=now,
        changed_at=now,
        upload_ids=tuple(str(p["upload_id"]) for p in parts),
        part_sha256=tuple(str(p["sha256"]) for p in parts),
        archive_bytes=total,
        channels=tuple(input.channels),
        since=utc_instant(input.since) if input.since else None,
        until=utc_instant(input.until) if input.until else None,
    )


def _decision(
    job: JobRow, kind: str, actor: str, now: datetime, *, reason: str = "", sha256: str = ""
) -> DecisionRow:
    # Folded as the store writes it, so an answer names the decider as inspect does.
    return DecisionRow(
        org=job.org,
        namespace=job.namespace,
        source_name=job.source_name,
        source_id=job.source_id,
        job_id=job.job_id,
        row_kind=kind,
        decided_by=fold_principal(actor),
        created_at=now,
        decided_sha256=sha256,
        reason=reason,
    )


async def end_jobs(src: KnowledgeSource) -> None:
    """Write a `source_removed` cancel on every open or previewed job of a removed source.
    No turn of a removed source runs again, so the cancel ends a job in a state this build
    knows at once (`archive_jobs.live_state`): it leaves the caps and frees its parts. A
    job in a later build's state is ended by that build, or stalls. The caller holds the
    sources lease."""
    now = utc_instant(utc_now())
    actor = writer_actor()
    for found in await jobs_of(src):
        state = effective_state(found, now)
        if state == "previewed" or is_open(state):
            await archive_imports.insert_decision(
                _decision(found.job, "cancel", actor, now, reason=SOURCE_REMOVED)
            )


async def jobs_for_inspect(src: KnowledgeSource) -> list[KnowledgeSourceArchiveImport]:
    """The source's jobs as inspect lists them, newest first. Of the JOBS_READ newest, which
    `_refuse_open` reads too, the open one, a preview waiting for its confirm and those that
    moved last (`last_change`), INSPECT_JOBS in all: an older job an undo moves stays listed
    while the undo blocks a new import and once it ends, so whoever follows it reads how it
    ended, and undos of older jobs never push out a preview that can still be confirmed."""
    now = utc_now()
    found = await jobs_of(src)

    def rank(v: JobView) -> tuple[bool, datetime]:
        state = effective_state(v, now)
        return is_open(state) or state == "previewed", last_change(v)

    listed = {v.job.job_id for v in heapq.nlargest(INSPECT_JOBS, found, key=rank)}
    return [view(v, now) for v in found if v.job.job_id in listed]


def view(found: JobView, now: datetime) -> KnowledgeSourceArchiveImport:
    """A job as the op and inspect answer it."""
    job, decisions = found.job, found.decisions
    counts = ArchiveCounts.from_json(job.counts)
    previewed = bool(job.preview_sha256)
    confirm = decisions.get("confirm")
    changed = counts.extra.get("changed_channels")
    return KnowledgeSourceArchiveImport(
        job_id=job.job_id,
        state=effective_state(found, now),
        error=job.error,
        error_reason=str(counts.extra.get("error_reason") or ""),
        paused_reason=job.paused_reason,
        requested_by=_decided_by(decisions, "preview"),
        confirmed_by=_decided_by(decisions, "confirm"),
        cancelled_by=_decided_by(decisions, "cancel"),
        undone_by=_decided_by(decisions, "undo"),
        created_at=sources._iso(job.created_at),
        confirmed_at=sources._iso(confirm.created_at) if confirm is not None else "",
        started_at=sources._iso(job.started_at),
        ended_at=sources._iso(job.ended_at),
        preview=_counts_out(ArchiveCounts.from_json(job.preview)) if previewed else None,
        preview_sha256=job.preview_sha256,
        preview_expires_at=sources._iso(job.expires_at) if previewed else "",
        counts=_counts_out(counts),
        changed_channels=[str(c) for c in changed] if isinstance(changed, list) else [],
        undo=_undo_out(found, counts, now),
    )


def _undo_out(found: JobView, counts: ArchiveCounts, now: datetime) -> ArchiveUndoOut | None:
    """The newest undo dry run's count, with its hash while a confirm may still send it,
    and the last undo's count, figures and outcome; None before the job's first undo dry
    run."""
    counted = found.decisions.get("undo_preview")
    if counted is None:
        return None
    ran = UndoCounts.of(counts.extra) or UndoCounts()
    expires = counted.expires_at
    open_ = (
        bool(counted.preview_sha256)
        and _taken(found) is None
        and expires is not None
        and expires > now
    )
    return ArchiveUndoOut(
        documents=undo_documents(counted),
        confirmed=ran.documents,
        removed=ran.removed,
        held=ran.held,
        rewritten=ran.rewritten,
        outcome=ran.outcome,
        preview_sha256=counted.preview_sha256 if open_ else "",
        expires_at=sources._iso(expires) if open_ else "",
    )


def _decided_by(decisions: Mapping[str, DecisionRow], kind: str) -> str:
    found = decisions.get(kind)
    return found.decided_by if found is not None else ""


def _counts_out(counts: ArchiveCounts) -> ArchiveCountsOut:
    """`counts` on the wire: the channels with the most messages, then the most day files
    never read, at most BY_CHANNEL_MAX of them."""
    shown_channels = heapq.nsmallest(
        BY_CHANNEL_MAX,
        counts.by_channel.items(),
        key=lambda kv: (-kv[1].messages, -kv[1].days, kv[0]),
    )
    return ArchiveCountsOut(
        channels_found=counts.channels_found,
        channels_importable=counts.channels_importable,
        messages=counts.messages,
        threads=counts.threads,
        documents=counts.documents,
        documents_held_live=counts.documents_held_live,
        days_total=counts.days_total,
        days_read=counts.days_read,
        skipped=dict(counts.skipped),
        not_read=dict(counts.not_read),
        by_channel=[
            ArchiveChannelCountOut(
                channel_id=channel_id,
                name=c.name,
                reason=c.reason,
                live_status=c.live_status,
                messages=c.messages,
                documents=c.documents,
                days=c.days,
            )
            for channel_id, c in shown_channels
        ],
        channels_omitted=len(counts.by_channel) - len(shown_channels),
        oldest_at=counts.oldest_at,
        newest_at=counts.newest_at,
    )


async def failed_in(org: str) -> list[dict[str, str]]:
    """The org's sources whose latest import failed within a week with no later decision
    on them ({namespace, name}), the newest failure first, at most FAILING_READ. A removed
    source, an earlier source of the name or a deactivated namespace raises no incident:
    the registry, for each source's address alone (`selectable_sources_in`), and the
    namespace directory are each read once, from the storage authority that holds them.
    `ops.incidents` holds the answer per org for FAILING_TTL_S, a failed read too."""
    with ch.query_tag("knowledge.archive_import.failing"):
        rows = await archive_imports.failing(org, limit=FAILING_READ)
        spaces = sorted({r["namespace"] for r in rows})
        inactive, active = await asyncio.gather(
            sources_store.inactive_namespaces([(org, ns) for ns in spaces]),
            sources_store.selectable_sources_in(org, spaces),
        )
    current = {(s.namespace, s.name, s.source_id) for s in active}
    return [
        {"namespace": r["namespace"], "name": r["name"]}
        for r in rows
        if (r["namespace"], r["name"], r["source_id"]) in current
        and (org, r["namespace"]) not in inactive
    ]


async def administered(org: str, rows: Sequence[Mapping[str, str]]) -> list[dict[str, str]]:
    """`rows` of `failed_in` in the namespaces the caller administers, as `ops.incidents`
    lists a failing source ({namespace, name, status}): inspect shows a source's jobs to
    its namespace's admins alone. One admin check per namespace, for each caller; an
    unread grant counts as not admin."""
    spaces = sorted({r["namespace"] for r in rows})
    admin = dict(
        zip(
            spaces,
            await asyncio.gather(*(source_controls.is_admin(org, ns) for ns in spaces)),
            strict=True,
        )
    )
    return [
        {"namespace": r["namespace"], "name": r["name"], "status": "archive_import_failed"}
        for r in rows
        if admin[r["namespace"]]
    ]
