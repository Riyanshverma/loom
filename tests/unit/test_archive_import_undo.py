"""The undo modes of knowledge.source.import_archive against in-memory stores: a dry run
counts the documents a job wrote that still carry it in one read bounded by its export's
address prefix and stores the count with its hash; a confirm checks the source's name and
the stored hash before it counts once more, then queues the undo under the org's claim and
the sources lease. Every refusal writes nothing, and a cancel never stops an undo."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, timedelta
from typing import Any

import pydantic
import pytest

from server.auth import authz
from server.auth.authz import Role
from server.auth.jwt import AuthInfo
from server.core.errors import (
    ImportInProgressError,
    LoomServerError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
    classified,
    handler_failure_detail,
)
from server.knowledge.api.models_archive_import import KnowledgeSourceImportArchiveInput
from server.knowledge.app import archive_import, sources
from server.knowledge.domain.archive_jobs import (
    JOB_STALL,
    DecisionRow,
    JobRow,
    effective_state,
    undo_values,
)
from server.knowledge.domain.slack import day_address, thread_address
from server.knowledge.domain.slack_archive import job_prefix
from server.knowledge.domain.source_controls import PREVIEW_TTL, bucket_of, preview_sha256
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, source_tag
from server.knowledge.store import documents
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import arg_check
from tests.unit.archive_jobs_fake import FakeCopy
from tests.unit.slack_fake import TEAM
from tests.unit.test_knowledge_source_import_archive import (
    FOLDED,
    NAME,
    NOW,
    NS,
    ORG,
    OTHER,
    SID,
    STARTS,
    World,
    _call,
    _decision,
    _input,
    _job,
    _refused,
)
from tests.unit.test_knowledge_source_import_archive import w as w  # the fixture
from tests.unit.test_knowledge_sources import no_grant_reads as no_grant_reads  # the fixture

PREFIX = job_prefix(TEAM)
TAG = source_tag(NAME)
UNKNOWN = "ai_" + "0" * 24


def _done(w: World, **over: Any) -> JobRow:
    """A job that imported the workspace's export and ended done."""
    return w.jobs.seed(_job("done", team_id=TEAM, **over))


def _write(w: World, job: JobRow, *uris: str) -> list[str]:
    for uri in uris:
        w.jobs.copies[uri] = FakeCopy(job.job_id)
    return sorted(uris)


def _addresses(n: int, channel: str = "C0000001") -> list[str]:
    return [day_address(TEAM, channel, date(2026, 3, 1) + timedelta(days=i)) for i in range(n)]


def _hash(job: JobRow, uris: list[str]) -> str:
    return preview_sha256(undo_values(job.job_id, SID), bucket_of(NOW), uris)


async def _previewed_undo(w: World, job: JobRow) -> str:
    """The job's undo dry run; the hash a confirm sends."""
    out = await _call(undo_job=job.job_id, dry_run=True)
    assert out.job.undo is not None
    w.jobs.inserts.clear()
    w.jobs.copy_reads.clear()
    w.audits.clear()
    w.order.clear()
    return out.job.undo.preview_sha256


def _said(e: LoomServerError) -> dict[str, Any]:
    """A refusal's fields, but the hash every 409 carries."""
    return {k: v for k, v in e.extra.items() if k != "current_sha256"}


async def _undo(w: World, job: JobRow, sha: str, **over: Any) -> Any:
    return await _call(**{"undo_job": job.job_id, "confirm": NAME, "preview_sha256": sha, **over})


# ---- the dry run --------------------------------------------------------------------------


async def test_a_dry_run_counts_the_job_s_live_copies_and_stores_their_hash(w: World) -> None:
    job = _done(w)
    uris = _write(w, job, *_addresses(3), thread_address(TEAM, "C0000002", "1772355600.000100"))
    w.jobs.copies[f"{PREFIX}C0000001/day/2026-04-01"] = FakeCopy("ai_" + "e" * 24)  # another's
    w.jobs.copies[f"{PREFIX}C0000001/day/2026-04-02"] = FakeCopy("")  # live sync's
    w.jobs.copies[uris[0]].revision = 3  # a revision the job wrote again counts once

    out = await _call(undo_job=job.job_id, dry_run=True)

    sha = _hash(job, uris)
    assert out.job.undo is not None
    assert (out.job.undo.documents, out.job.undo.preview_sha256) == (4, sha)
    assert out.job.undo.expires_at == (NOW + PREVIEW_TTL).isoformat()
    assert (out.job.state, out.starts_after) == ("done", "")
    # One aggregate, bounded by the export's prefix and the source's tag; no lease, no turn.
    assert w.jobs.copy_reads == [("undo_figures", NS, PREFIX, TAG, job.job_id)]
    assert w.order == ["fleet", "source"]
    stored = w.jobs.of(job.job_id).decisions["undo_preview"]
    assert (stored.decided_by, stored.preview_sha256, stored.expires_at) == (
        FOLDED,
        sha,
        NOW + PREVIEW_TTL,
    )
    assert w.jobs.inserts == [("undo_preview", job.job_id)]
    ((event, kw),) = w.audits
    assert event == "knowledge.source.archive_import.undo_preview"
    assert kw["subject"] == {
        "source_name": NAME,
        "job_id": job.job_id,
        "documents": 4,
        "preview_sha256": sha,
    }


async def test_the_hash_covers_the_job_the_source_and_the_addresses_in_byte_order(
    w: World,
) -> None:
    job = _done(w)
    # A non-ASCII address, and one that starts another.
    uris = _write(w, job, f"{PREFIX}C0000001/é", f"{PREFIX}C0000001/a", f"{PREFIX}C0000001/ab")

    out = await _call(undo_job=job.job_id, dry_run=True)

    assert out.job.undo is not None and out.job.undo.preview_sha256 == _hash(job, uris)
    other_source = preview_sha256(undo_values(job.job_id, str(uuid.uuid4())), bucket_of(NOW), uris)
    assert out.job.undo.preview_sha256 != other_source


async def test_a_dry_run_that_counts_nothing_stores_no_hash_and_replaces_the_older_one(
    w: World,
) -> None:
    job = _done(w)
    uris = _write(w, job, *_addresses(2))
    sha = await _previewed_undo(w, job)
    for uri in uris:
        w.jobs.copies[uri] = FakeCopy("")  # live sync rewrote both

    out = await _call(undo_job=job.job_id, dry_run=True)

    assert out.job.undo is not None
    assert out.job.undo.model_dump(include={"documents", "preview_sha256", "expires_at"}) == {
        "documents": 0,
        "preview_sha256": "",
        "expires_at": "",
    }
    stored = w.jobs.of(job.job_id).decisions["undo_preview"]
    assert (stored.preview_sha256, stored.expires_at) == ("", None)
    # The older hash no longer matches anything stored.
    e = await _refused(undo_job=job.job_id, confirm=NAME, preview_sha256=sha)
    assert isinstance(e, PreconditionFailedError) and _said(e) == {"reason": "preview_stale"}


async def test_a_dry_run_after_an_undo_offers_its_hash_even_when_it_is_the_same(
    w: World,
) -> None:
    """An undo a hold kept every copy from ends within the dry run's time bucket: a new dry
    run over the same addresses gives the same hash, decided after that undo, so the view
    offers it and a confirm of it queues a new undo."""
    job = _done(w)
    _write(w, job, *_addresses(3))
    sha = await _previewed_undo(w, job)
    await _undo(w, job, sha)
    first = w.jobs.of(job.job_id).decisions["undo"]
    held = {"documents": 3, "undo": {"documents": 3, "removed": 0, "held": 3, "rewritten": 0}}
    w.jobs.seed(
        _job(
            "undone",
            job_id=job.job_id,
            team_id=TEAM,
            counts=json.dumps(held),
            checkpoint=json.dumps({"undo_of": first.created_at.isoformat()}),
        )
    )

    again = await _call(undo_job=job.job_id, dry_run=True)

    offered = {"preview_sha256": sha, "expires_at": (NOW + PREVIEW_TTL).isoformat()}
    assert again.job.undo is not None
    assert again.job.undo.model_dump(include=set(offered)) == offered
    shown = archive_import.view(w.jobs.of(job.job_id), NOW).undo
    assert shown is not None and shown.model_dump(include=set(offered)) == offered

    out = await _undo(w, job, sha)

    assert out.job.state == "undo_queued"
    assert w.jobs.of(job.job_id).decisions["undo"].created_at > first.created_at


# ---- the confirm --------------------------------------------------------------------------


async def test_a_confirm_queues_the_undo_under_the_org_s_claim_and_the_sources_lease(
    w: World,
) -> None:
    job = _done(w)
    _write(w, job, *_addresses(3))
    sha = await _previewed_undo(w, job)

    out = await _undo(w, job, sha)

    assert (out.job.state, out.job.undone_by, out.starts_after) == ("undo_queued", FOLDED, STARTS)
    assert out.job.undo is not None
    # The hash is spent: the answer offers no confirm of it again.
    assert (out.job.undo.documents, out.job.undo.preview_sha256) == (3, "")
    assert w.order == [
        "fleet",
        "source",
        f"claim knowledge_archive_import:{ORG}",
        f"lease {ORG}/{NS}",
        "source",
        "turn",
    ]
    # One count, at the stored preview's as_of.
    assert [r[0] for r in w.jobs.copy_reads] == ["undo_figures"]
    assert w.jobs.inserts == [("undo", job.job_id)]
    undo = w.jobs.of(job.job_id).decisions["undo"]
    stored = w.jobs.of(job.job_id).decisions["undo_preview"]
    assert (undo.decided_sha256, undo.preview, undo.created_at) == (sha, stored.preview, NOW)
    assert effective_state(w.jobs.of(job.job_id), NOW) == "undo_queued"
    ((event, kw),) = w.audits
    assert event == "knowledge.source.archive_import.undo"
    assert kw["subject"] == {
        "source_name": NAME,
        "job_id": job.job_id,
        "documents": 3,
        "preview_sha256": sha,
    }


async def test_a_confirm_sent_again_answers_the_undo_it_queued_and_writes_nothing(
    w: World,
) -> None:
    job = _done(w)
    _write(w, job, *_addresses(2))
    sha = await _previewed_undo(w, job)
    first = await _undo(w, job, sha)
    w.jobs.inserts.clear()
    w.audits.clear()
    w.order.clear()
    w.jobs.copy_reads.clear()

    again = await _undo(w, job, sha)

    assert again.job == first.job and again.starts_after == ""
    assert not w.jobs.inserts and not w.audits and not w.jobs.copy_reads
    assert not any(s.startswith(("claim", "lease")) for s in w.order)


async def test_a_confirm_sent_twice_at_once_writes_one_undo(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _done(w)
    _write(w, job, *_addresses(2))
    sha = await _previewed_undo(w, job)
    stored = w.jobs.of(job.job_id).decisions["undo_preview"]
    other = replace(_decision(job, "undo"), created_at=NOW, decided_sha256=sha)

    @asynccontextmanager
    async def sources_lease(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        # The other request's undo landed while this one waited for the lease.
        w.jobs.seed(job, replace(other, preview=stored.preview))
        yield

    monkeypatch.setattr(sources, "sources_lease", sources_lease)

    out = await _undo(w, job, sha)

    assert (out.job.state, out.job.undone_by, out.starts_after) == ("undo_queued", OTHER, "")
    assert not w.jobs.inserts and not w.audits and not w.turns()


async def test_a_confirm_without_the_source_s_name_counts_nothing(w: World) -> None:
    job = _done(w)
    _write(w, job, *_addresses(2))
    sha = await _previewed_undo(w, job)

    e = await _refused(undo_job=job.job_id, confirm="other", preview_sha256=sha)

    assert isinstance(e, ValidationError)
    assert e.extra == {"code": "CONFIRM_REQUIRED", "undo": {"documents": 2}}
    assert NAME in e.message
    assert not w.jobs.copy_reads and not w.jobs.inserts and not w.audits

    fresh = _done(w)  # no undo dry run: no count to show
    e = await _refused(undo_job=fresh.job_id, preview_sha256=sha)
    assert isinstance(e, ValidationError) and e.extra == {"code": "CONFIRM_REQUIRED"}


@pytest.mark.parametrize("case", ["no_dry_run", "other_hash", "expired"])
async def test_a_confirm_of_a_missing_other_or_expired_hash_counts_nothing(
    w: World, case: str
) -> None:
    job = _done(w)
    _write(w, job, *_addresses(2))
    sha = "ab" * 32
    if case != "no_dry_run":
        sha = await _previewed_undo(w, job)
    if case == "other_hash":
        sha = "cd" * 32
    if case == "expired":
        stored = w.jobs.of(job.job_id).decisions["undo_preview"]
        w.jobs.seed(w.jobs.of(job.job_id).job, _moved(stored, -PREVIEW_TTL))

    e = await _refused(undo_job=job.job_id, confirm=NAME, preview_sha256=sha)

    assert isinstance(e, PreconditionFailedError) and _said(e) == {"reason": "preview_stale"}
    assert "undo dry run again" in e.message
    assert not w.jobs.copy_reads and not w.jobs.inserts


async def test_a_copy_rewritten_since_the_dry_run_answers_stale_with_the_new_count(
    w: World,
) -> None:
    job = _done(w)
    uris = _write(w, job, *_addresses(3))
    sha = await _previewed_undo(w, job)
    w.jobs.copies[uris[1]] = FakeCopy("")

    e = await _refused(undo_job=job.job_id, confirm=NAME, preview_sha256=sha)

    assert isinstance(e, PreconditionFailedError)
    assert _said(e) == {"reason": "preview_stale", "undo": {"documents": 2}}
    assert not w.jobs.inserts and not w.audits


async def test_a_confirm_once_every_copy_moved_on_has_nothing_to_undo(w: World) -> None:
    job = _done(w)
    uris = _write(w, job, *_addresses(2))
    sha = await _previewed_undo(w, job)
    for uri in uris:
        w.jobs.copies[uri].removed_at = NOW

    e = await _refused(undo_job=job.job_id, confirm=NAME, preview_sha256=sha)

    assert isinstance(e, PreconditionFailedError)
    assert _said(e) == {"reason": "nothing_to_undo", "job_id": job.job_id}
    assert not w.jobs.inserts


async def test_an_undo_after_a_restored_one_is_decided_after_it(w: World) -> None:
    job = _done(w)
    _write(w, job, *_addresses(2))
    # An undo the worker took up and gave back, decided on a clock ahead of this one.
    ahead = NOW + timedelta(seconds=5)
    old = replace(_decision(job, "undo"), created_at=ahead)
    w.jobs.seed(
        _job("done", team_id=TEAM, job_id=job.job_id, checkpoint=f'{{"undo_of": "{ahead}"}}'),
        old,
    )
    sha = await _previewed_undo(w, job)

    out = await _undo(w, job, sha)

    undo = w.jobs.of(job.job_id).decisions["undo"]
    assert undo.created_at == ahead + timedelta(milliseconds=1)
    assert out.job.state == "undo_queued"


async def test_the_org_s_cap_counts_open_jobs_and_not_ended_ones(w: World) -> None:
    job = _done(w)
    _write(w, job, *_addresses(1))
    w.jobs.seed(_job("cancelled", ns="ops", name="ops-chat"))
    w.jobs.seed(_job("undone", ns="sales", name="sales-chat"))
    sha = await _previewed_undo(w, job)
    w.jobs.seed(_job("running", ns="ops", name="ops-chat"))
    w.jobs.seed(_job("undoing", ns="sales", name="sales-chat"))

    e = await _refused(undo_job=job.job_id, confirm=NAME, preview_sha256=sha)

    assert isinstance(e, OverloadedError) and e.extra == {"retry_after_s": 60, "reason": "busy"}
    assert not w.jobs.inserts


async def test_a_confirm_while_the_org_s_claim_is_held_answers_busy(w: World) -> None:
    job = _done(w)
    _write(w, job, *_addresses(1))
    sha = await _previewed_undo(w, job)
    w.claim_free = False

    e = await _refused(undo_job=job.job_id, confirm=NAME, preview_sha256=sha)

    assert isinstance(e, OverloadedError) and e.extra["reason"] == "busy"
    assert not w.jobs.inserts


async def test_another_open_job_of_the_source_refuses_the_undo(w: World) -> None:
    job = _done(w)
    _write(w, job, *_addresses(1))
    sha = await _previewed_undo(w, job)
    other = w.jobs.seed(_job("running", moved=timedelta(minutes=5)))

    e = await _refused(undo_job=job.job_id, confirm=NAME, preview_sha256=sha)

    assert isinstance(e, ImportInProgressError) and e.extra["job_id"] == other.job_id
    assert not w.jobs.inserts


# ---- what an undo may follow ----------------------------------------------------------------


@pytest.mark.parametrize("state", ["done", "cancelled", "failed", "undone"])
async def test_an_ended_job_may_be_undone(w: World, state: str) -> None:
    job = w.jobs.seed(_job(state, team_id=TEAM))
    _write(w, job, *_addresses(1))

    out = await _call(undo_job=job.job_id, dry_run=True)

    assert out.job.undo is not None and out.job.undo.documents == 1


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("state", ["running", "previewing", "undoing"])
async def test_an_open_job_answers_in_progress(w: World, state: str, dry_run: bool) -> None:
    job = w.jobs.seed(_job(state, team_id=TEAM))
    mode = {"dry_run": True} if dry_run else {"confirm": NAME, "preview_sha256": "ab" * 32}

    e = await _refused(undo_job=job.job_id, **mode)

    assert isinstance(e, ImportInProgressError) and e.extra["state"] == state
    assert not w.jobs.copy_reads and not w.jobs.inserts


async def test_a_stalled_job_is_undone_once_the_next_turn_ends_it(w: World) -> None:
    job = w.jobs.seed(_job("running", team_id=TEAM, moved=JOB_STALL + timedelta(hours=1)))

    e = await _refused(undo_job=job.job_id, dry_run=True)

    assert isinstance(e, PreconditionFailedError)
    assert _said(e) == {"reason": "job_stalled", "job_id": job.job_id}
    assert "next sync turn" in e.message


def _preview_ended(expires: timedelta) -> JobRow:
    return _job("previewed", expires_at=NOW + expires, preview_sha256="ab" * 32)


# Each state of a job whose preview never led to an import, as its rows hold it.
NEVER_IMPORTED: dict[str, Any] = {
    "previewed": lambda: (_preview_ended(timedelta(hours=1)),),
    "expired": lambda: (_preview_ended(-timedelta(hours=1)),),
    "superseded": lambda: (
        job := _preview_ended(timedelta(hours=1)),
        _decision(job, "cancel", reason="superseded"),
    ),
    "refused": lambda: (_job("refused"),),
}


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("state", sorted(NEVER_IMPORTED))
async def test_a_job_that_never_ran_an_import_cannot_be_undone(
    w: World, state: str, dry_run: bool
) -> None:
    job = w.jobs.seed(*NEVER_IMPORTED[state]())
    assert effective_state(w.jobs.of(job.job_id), NOW) == state
    mode = {"dry_run": True} if dry_run else {"confirm": NAME, "preview_sha256": "ab" * 32}

    e = await _refused(undo_job=job.job_id, **mode)

    assert isinstance(e, PreconditionFailedError)
    assert _said(e) == {"reason": "not_imported", "job_id": job.job_id}
    assert f"it ended {state}" in e.message
    assert not w.jobs.copy_reads and not w.jobs.inserts


async def test_an_unknown_or_foreign_job_reads_as_a_cancel_s_unknown_one(w: World) -> None:
    other_source = w.jobs.seed(_job("done", name="ops-chat", team_id=TEAM))
    other_namespace = w.jobs.seed(_job("done", ns="ops", team_id=TEAM))
    earlier = w.jobs.seed(_job("done", source_id=str(uuid.uuid4()), team_id=TEAM))

    for job_id in (other_source.job_id, other_namespace.job_id, earlier.job_id, UNKNOWN):
        undo = await _refused(undo_job=job_id, dry_run=True)
        cancel = await _refused(cancel_job=job_id)
        assert isinstance(undo, NotFoundError)
        assert undo.to_detail() == cancel.to_detail()
    assert not w.jobs.copy_reads and not w.jobs.inserts


@pytest.mark.parametrize("dry_run", [True, False])
async def test_an_owed_publication_answers_retry_before_anything_is_counted(
    w: World, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    """Fails when the op, which is not idempotent, answers an undo's dry run or confirm
    that waits on a publication as a call that may have written (`retryable: false`), or
    when the refused call counts, takes a claim, or writes a decision or an audit row. The
    body is built as HTTP builds it."""
    job = _done(w)
    _write(w, job, *_addresses(1))
    if dry_run:
        mode: dict[str, Any] = {"dry_run": True}
    else:
        mode = {"confirm": NAME, "preview_sha256": await _previewed_undo(w, job)}
    asked: list[tuple[Any, ...]] = []

    async def copies_owed(*args: Any, **kw: Any) -> list[str]:
        asked.append((*args, kw))
        return [f"{PREFIX}C0000001/day/2026-03-01"]

    monkeypatch.setattr(documents, "copies_owed", copies_owed)

    e = await _refused(undo_job=job.job_id, **mode)

    assert isinstance(e, OverloadedError) and e.status_code == 503
    assert e.extra == {"retry_after_s": 30, "reason": "publication_pending", "retryable": True}
    op = OPERATIONS_BY_NAME["knowledge.source.import_archive"]
    body = classified(handler_failure_detail(e.to_detail(), 503, op.idempotent), 503)
    assert (op.idempotent, body["code"]) == (False, "OVERLOADED")
    assert (body["reason"], body["retryable"]) == ("publication_pending", True)
    # The reason has no row of its own: the body names the wait and no step.
    assert (body["retry_after_s"], body.get("next_step")) == (30, None)
    assert asked == [(ORG, NS, PREFIX, SYNC_WORKER_ACTOR, "", 1, {"tombstones": True})]
    assert not w.jobs.copy_reads and not w.jobs.inserts and not w.audits
    assert w.order == ["fleet", "source"]


# ---- the modes and a cancel ------------------------------------------------------------------


@pytest.mark.parametrize(
    "over",
    [
        {"dry_run": True, "cancel_job": UNKNOWN},
        {"dry_run": True, "upload_ids": [uuid.uuid4()]},
        {"dry_run": True, "channels": ["C0000001"]},
        {"confirm": NAME, "preview_sha256": "ab" * 32, "since": NOW},
        {"dry_run": True, "confirm": NAME},
        {"dry_run": True, "preview_sha256": "ab" * 32},
    ],
)
def test_an_undo_goes_with_its_own_fields_alone(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as caught:
        archive_import.mode_of(_input(undo_job=UNKNOWN, **over))
    assert caught.value.to_detail()["code"] == "MODES_CONFLICT"


def test_an_undo_names_its_mode() -> None:
    assert archive_import.mode_of(_input(undo_job=UNKNOWN, dry_run=True)) == "undo_dry_run"
    assert archive_import.mode_of(_input(undo_job=UNKNOWN, confirm=NAME)) == "undo_confirm"
    with pytest.raises(ValidationError) as caught:
        archive_import.mode_of(_input(undo_job=UNKNOWN))
    assert caught.value.to_detail()["code"] == "MODE_REQUIRED"
    assert "undo_job" in caught.value.message


def _auth(role: Role) -> AuthInfo:
    subject = f"{role.name.lower()}@{ORG}"
    return AuthInfo(subject, ORG, (NS,), (role,), is_service_account=False)


async def test_a_writer_may_not_undo_and_a_viewer_s_inspect_shows_no_undo(
    w: World, no_grant_reads: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both undo modes are modes of the op, whose admin role is checked before either runs,
    so a writer may neither count nor confirm an undo. Inspect lists the jobs, and with them
    their undo figures, to the namespace's admins alone."""
    op = OPERATIONS_BY_NAME["knowledge.source.import_archive"]
    for mode in ({"dry_run": True}, {"confirm": NAME, "preview_sha256": "ab" * 32}):
        assert isinstance(_input(undo_job=UNKNOWN, **mode), op.input_model)
    await authz.check_authorized(_auth(Role.ADMIN), op.required_role, ORG, NS)
    for role in (Role.WRITER, Role.VIEWER):
        with pytest.raises(PermissionError):
            await authz.check_authorized(_auth(role), op.required_role, ORG, NS)

    job = _done(w)
    _write(w, job, *_addresses(1))
    await _previewed_undo(w, job)
    admin = False

    async def row_in_scope(org: str, namespace: str, role: Role, **_: Any) -> bool:
        return admin or role < Role.ADMIN

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)

    def inspect() -> Any:
        return sources._archive_imports(w.src, sources._WorkerViewer(sources._Caller()))

    assert await inspect() == []
    admin = True
    (listed,) = await inspect()
    assert listed.job_id == job.job_id and listed.undo is not None


@pytest.mark.parametrize("state", ["undo_queued", "undoing"])
async def test_a_cancel_never_stops_an_undo(w: World, state: str) -> None:
    job = (
        w.jobs.seed(_job("undoing"))
        if state == "undoing"
        # The undo of a cancelled import still carries that import's cancel.
        else w.jobs.seed(
            (done := _job("cancelled")), _decision(done, "cancel"), _decision(done, "undo")
        )
    )

    e = await _refused(cancel_job=job.job_id)

    assert isinstance(e, PreconditionFailedError)
    assert _said(e) == {"reason": "undo_not_cancellable", "job_id": job.job_id}
    assert not w.jobs.inserts and not w.audits and not w.turns()


# ---- a build without the undo ------------------------------------------------------------------


def _without_undo() -> type[pydantic.BaseModel]:
    """The op's input model as a build with the op but not the undo has it."""
    fields: dict[str, Any] = {
        name: (f.annotation, f)
        for name, f in KnowledgeSourceImportArchiveInput.model_fields.items()
        if name != "undo_job"
    }
    return pydantic.create_model("WithoutUndo", **fields)


@pytest.mark.parametrize("confirming", [False, True])
async def test_a_build_without_the_undo_serves_it_as_another_mode_and_writes_nothing(
    w: World, confirming: bool
) -> None:
    """`undo_job` is close to no field such a build has, so its transport serves the call
    with the key in `ignored_args` and its model drops it. What is left asks for a mode it
    serves, which this build's handler answers as it does: the undo's dry run is the empty
    probe, 422 MODE_REQUIRED with the limits, and its confirm an import confirm that no
    previewed job matches, 409 `preview_stale` with the source's newest job."""
    job = _done(w)
    _write(w, job, *_addresses(2))
    sha = await _previewed_undo(w, job)
    mode: dict[str, Any] = {"confirm": NAME, "preview_sha256": sha} if confirming else {}
    body = {"org": ORG, "namespace": NS, "name": NAME, "undo_job": job.job_id, **mode}
    body["dry_run"] = not confirming
    older = replace(
        OPERATIONS_BY_NAME["knowledge.source.import_archive"], input_model=_without_undo()
    )
    block = arg_check.ignored_block(older, body)
    assert block == {"ignored_args": ["undo_job"]}
    assert arg_check.refusal(older, block) is None

    read = older.input_model.model_validate(body).model_dump()
    with pytest.raises(LoomServerError) as caught:
        await archive_import.handle_import_archive(KnowledgeSourceImportArchiveInput(**read))

    e = caught.value
    if confirming:
        assert isinstance(e, PreconditionFailedError) and e.extra["reason"] == "preview_stale"
        assert e.extra["job"]["job_id"] == job.job_id
    else:
        assert isinstance(e, ValidationError) and _said(e)["code"] == "MODE_REQUIRED"
        assert e.extra["max_bytes"] > 0
    assert not w.jobs.inserts and not w.audits and not w.turns()


# ---- the job's view ----------------------------------------------------------------------------


async def test_the_view_shows_the_last_undo_s_figures_and_who_decided_it(w: World) -> None:
    job = _done(w)
    (uri,) = _write(w, job, *_addresses(1))
    sha = await _previewed_undo(w, job)
    await _undo(w, job, sha)
    undone = {"documents": 1, "removed": 1, "held": 0, "rewritten": 0, "outcome": "undone"}
    w.jobs.seed(
        _job(
            "undone",
            job_id=job.job_id,
            team_id=TEAM,
            counts=json.dumps({"documents": 1, "undo": undone}),
            checkpoint=f'{{"undo_of": "{NOW.isoformat()}"}}',
        )
    )

    shown = archive_import.view(w.jobs.of(job.job_id), NOW)

    assert (shown.state, shown.undone_by) == ("undone", FOLDED)
    assert shown.undo is not None
    assert shown.undo.model_dump() == {
        "documents": 1,
        "confirmed": 1,
        "removed": 1,
        "held": 0,
        "rewritten": 0,
        "outcome": "undone",
        "preview_sha256": "",
        "expires_at": "",
    }
    assert archive_import.view(w.jobs.of(_done(w).job_id), NOW).undo is None
    # A user erasure blanks who decided the undo: the view names nobody.
    key = (ORG, NS, NAME, job.job_id)
    w.jobs.decisions[key]["undo"] = replace(w.jobs.decisions[key]["undo"], decided_by="")
    assert archive_import.view(w.jobs.of(job.job_id), NOW).undone_by == ""

    # A dry run after the undo counts again; the undo's own count stays with its figures.
    w.jobs.copies[uri].removed_at = NOW
    again = (await _call(undo_job=job.job_id, dry_run=True)).job.undo
    assert again is not None
    assert again.model_dump(include={"documents", "confirmed", "removed", "outcome"}) == {
        "documents": 0,
        "confirmed": 1,
        "removed": 1,
        "outcome": "undone",
    }


def _moved(row: DecisionRow, by: timedelta) -> DecisionRow:
    assert row.expires_at is not None
    return replace(row, expires_at=row.expires_at + by)
