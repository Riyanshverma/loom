"""The rule that reads an archive import job's state from its job row and the decisions
people made on it (`server.knowledge.domain.archive_jobs`): the decisions the worker has
not acted on, the stall rule, a source's removal, a state a later build writes, and which
states count toward the caps and keep their upload parts from the sweep; and the fleet gate
every writer of a job passes first (`server.knowledge.app.archive_import`)."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.auth import machines
from server.core import instances
from server.core.errors import OverloadedError
from server.knowledge.app import archive_import
from server.knowledge.domain import archive_jobs as aj
from server.knowledge.domain.archive_jobs import DecisionRow, JobRow, JobView

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
SID = "11111111-2222-4333-8444-555555555555"


def _job(state: str, *, moved: timedelta = timedelta(hours=1), **over: Any) -> JobRow:
    return JobRow(
        org="acme",
        namespace="eng",
        source_name="eng-chat",
        source_id=SID,
        job_id="ai_" + "0" * 24,
        state=state,
        created_at=NOW - moved - timedelta(minutes=5),
        changed_at=NOW - moved,
        **over,
    )


def _decision(kind: str, *, ago: timedelta = timedelta(minutes=30), **over: Any) -> DecisionRow:
    return DecisionRow(
        org="acme",
        namespace="eng",
        source_name="eng-chat",
        source_id=SID,
        job_id="ai_" + "0" * 24,
        row_kind=kind,
        decided_by="user:ana",
        created_at=NOW - ago,
        **over,
    )


def _view(job: JobRow, *decisions: DecisionRow) -> JobView:
    return JobView(job, {d.row_kind: d for d in decisions})


def _checkpoint(**fields: str) -> str:
    return json.dumps(fields)


STALE = aj.JOB_STALL + timedelta(minutes=1)
LATER = NOW + timedelta(hours=1)
EARLIER = NOW - timedelta(hours=1)


def test_the_fleet_gate_names_the_migration_that_creates_the_table() -> None:
    """Fails when a renumbered migration leaves the gate waiting on another file."""
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    creates = re.compile(r"CREATE TABLE IF NOT EXISTS loom\.knowledge_source_archive_imports\b")
    files = [f.name for f in sorted(migrations.glob("*.sql")) if creates.search(f.read_text())]
    assert files == [f"{aj.ARCHIVE_IMPORT_MIGRATION:03d}_knowledge_source_archive_imports.sql"]


CASES: list[tuple[str, JobView, str]] = [
    ("a running job", _view(_job("running")), "running"),
    ("a previewed job before its expiry", _view(_job("previewed", expires_at=LATER)), "previewed"),
    ("a previewed job past its expiry", _view(_job("previewed", expires_at=EARLIER)), "expired"),
    (
        "a previewed job with a confirm",
        _view(_job("previewed", expires_at=EARLIER), _decision("confirm")),
        "queued",
    ),
    (
        "a previewed job a person cancelled",
        _view(_job("previewed", expires_at=LATER), _decision("cancel")),
        "cancelled",
    ),
    (
        "a previewed job a newer dry run superseded",
        _view(_job("previewed", expires_at=LATER), _decision("cancel", reason="superseded")),
        "superseded",
    ),
    (
        "a confirmed job cancelled before the worker took it up",
        _view(_job("previewed"), _decision("confirm"), _decision("cancel")),
        "cancelled",
    ),
    ("a refused job, whatever follows", _view(_job("refused"), _decision("undo")), "refused"),
    ("a running job a person cancelled", _view(_job("running"), _decision("cancel")), "cancelling"),
    (
        "a previewing job a person cancelled",
        _view(_job("previewing"), _decision("cancel")),
        "cancelling",
    ),
    (
        "a running job of a removed source",
        _view(_job("running"), _decision("cancel", reason=aj.SOURCE_REMOVED)),
        "cancelled",
    ),
    (
        "a previewing job of a removed source",
        _view(_job("previewing"), _decision("cancel", reason=aj.SOURCE_REMOVED)),
        "cancelled",
    ),
    ("an undoing job a person cancelled", _view(_job("undoing"), _decision("cancel")), "undoing"),
    (
        "a done job with an undo never taken up",
        _view(_job("done"), _decision("undo")),
        "undo_queued",
    ),
    (
        "an undone job whose undo was taken up",
        _view(
            _job(
                "undone", checkpoint=_checkpoint(undo_of=(NOW - timedelta(minutes=30)).isoformat())
            ),
            _decision("undo", ago=timedelta(minutes=30)),
        ),
        "undone",
    ),
    (
        "an undone job with an undo newer than the one taken up",
        _view(
            _job("undone", checkpoint=_checkpoint(undo_of=(NOW - timedelta(hours=2)).isoformat())),
            _decision("undo", ago=timedelta(minutes=30)),
        ),
        "undo_queued",
    ),
    ("a state a later build writes", _view(_job("paused_v9")), "paused_v9"),
    ("a stalled running job", _view(_job("running", moved=STALE)), "stalled"),
    ("a stalled state a later build writes", _view(_job("paused_v9", moved=STALE)), "stalled"),
    (
        "a stalled running job with a fresh undo dry run and cancel",
        _view(
            _job("running", moved=STALE),
            _decision("undo_preview"),
            _decision("cancel"),
        ),
        "stalled",
    ),
    (
        "a stale job row a fresh confirm moved",
        _view(_job("previewed", moved=STALE), _decision("confirm")),
        "queued",
    ),
    ("an ended job, however old", _view(_job("done", moved=STALE)), "done"),
]


@pytest.mark.parametrize(("view", "want"), [c[1:] for c in CASES], ids=[c[0] for c in CASES])
def test_the_effective_state(view: JobView, want: str) -> None:
    assert aj.effective_state(view, NOW) == want


@pytest.mark.parametrize(
    ("view", "want"),
    [c[1:] for c in CASES if c[2] != "stalled"],
    ids=[c[0] for c in CASES if c[2] != "stalled"],
)
def test_the_live_state_is_the_effective_state_of_a_job_that_did_not_stall(
    view: JobView, want: str
) -> None:
    assert aj.live_state(view, NOW) == want


STALLED: list[tuple[str, JobView, str]] = [
    ("a stalled previewing job", _view(_job("previewing", moved=STALE)), "previewing"),
    ("a stalled running job", _view(_job("running", moved=STALE)), "running"),
    (
        "a stalled confirmed preview",
        _view(_job("previewed", moved=STALE), _decision("confirm", ago=STALE)),
        "queued",
    ),
    (
        "a stalled cancel of a run",
        _view(_job("running", moved=STALE), _decision("cancel")),
        "cancelling",
    ),
    (
        "a stalled undo of a done job",
        _view(_job("done", moved=STALE), _decision("undo", ago=STALE)),
        "undo_queued",
    ),
    ("a stalled undo under way", _view(_job("undoing", moved=STALE)), "undoing"),
    ("a stalled state a later build writes", _view(_job("paused_v9", moved=STALE)), "paused_v9"),
]


@pytest.mark.parametrize(("view", "before"), [c[1:] for c in STALLED], ids=[c[0] for c in STALLED])
def test_the_live_state_of_a_stalled_job_is_the_state_it_stalled_from(
    view: JobView, before: str
) -> None:
    assert aj.effective_state(view, NOW) == "stalled"
    assert aj.live_state(view, NOW) == before


def _removed(job: JobRow, *decisions: DecisionRow) -> JobView:
    """`job` with `decisions` and the cancel a removal of its source writes, as old as the job."""
    ago = NOW - job.changed_at
    return _view(job, *decisions, _decision("cancel", ago=ago, reason=aj.SOURCE_REMOVED))


REMOVED: list[tuple[str, JobView, str]] = [
    (
        f"{name}, {age}",
        _removed(_job(state, moved=moved, **job), *(_decision(k, ago=moved) for k in kinds)),
        want,
    )
    for age, moved in (("fresh", timedelta(hours=1)), ("stale", STALE))
    for name, state, job, kinds, want in [
        ("a done job with a pending undo", "done", {}, ("undo",), "done"),
        ("a cancelled job with a pending undo", "cancelled", {}, ("undo",), "cancelled"),
        (
            "an undo of a done job",
            "undoing",
            {"checkpoint": _checkpoint(undo_from="done")},
            (),
            "done",
        ),
        ("an undo that names no ended state", "undoing", {}, (), "cancelled"),
    ]
]


@pytest.mark.parametrize(("view", "want"), [c[1:] for c in REMOVED], ids=[c[0] for c in REMOVED])
def test_a_source_s_removal_ends_an_undo_at_once_and_frees_the_caps(
    view: JobView, want: str
) -> None:
    """Fails when a removed source's undo waits out the stall or counts toward a cap: no
    turn of the source runs again."""
    state = aj.effective_state(view, NOW)
    assert state == aj.live_state(view, NOW) == want
    assert not aj.is_active(state) and not aj.is_open(state)


def test_a_user_erasure_s_rewrite_of_a_finished_undo_keeps_the_job_undone() -> None:
    """Fails when the undo rule reads the decision's version or its name: the erasure
    rewrites the row with a new version and no `decided_by`, and keeps `created_at`."""
    taken = NOW - timedelta(minutes=30)
    job = _job("undone", checkpoint=_checkpoint(undo_of=taken.isoformat()))
    undo = _decision("undo", ago=timedelta(minutes=30))
    blanked = replace(undo, decided_by="")
    assert aj.effective_state(_view(job, blanked), NOW) == "undone"


def test_an_unreadable_undo_mark_counts_every_undo_as_pending() -> None:
    job = _job("done", checkpoint=_checkpoint(undo_of="not a time"))
    assert aj.effective_state(_view(job, _decision("undo")), NOW) == "undo_queued"
    assert not aj.undo_pending(_view(job))


def test_an_undo_dry_run_or_a_cancel_never_moves_a_job() -> None:
    job = _job("running", moved=STALE)
    view = _view(job, _decision("undo_preview"), _decision("cancel"))
    assert aj.last_change(view) == job.changed_at
    confirmed = _view(job, _decision("confirm", ago=timedelta(minutes=2)))
    assert aj.last_change(confirmed) == NOW - timedelta(minutes=2)


def test_the_open_states_are_the_active_ones_and_cancelling() -> None:
    assert aj.OPEN - aj.ACTIVE == {"cancelling"}
    assert aj.ACTIVE <= aj.KNOWN and aj.HOLDING <= aj.KNOWN and aj.STALLS <= aj.KNOWN
    assert aj.ENDED <= set(aj.JOB_STATES)
    assert aj.UNDOING <= aj.ACTIVE and aj.UNDOING <= aj.STALLS and not aj.UNDOING & aj.ENDED
    assert set(aj.DECISION_KINDS) < set(aj.ROW_KINDS)
    assert {s for s in aj.KNOWN if aj.is_active(s)} == aj.ACTIVE
    assert {s for s in aj.KNOWN if aj.is_open(s)} == aj.OPEN


def test_a_state_a_later_build_writes_is_active_and_open_until_it_stalls() -> None:
    """Fails when the caps fail open while two builds serve: a later build's job counts
    toward the org's cap and keeps its source from taking another."""
    fresh = aj.effective_state(_view(_job("paused_v9")), NOW)
    stalled = aj.effective_state(_view(_job("paused_v9", moved=STALE)), NOW)
    assert aj.is_active(fresh) and aj.is_open(fresh)
    assert not aj.is_active(stalled) and not aj.is_open(stalled)


@pytest.mark.parametrize(
    ("state", "held"),
    [
        ("previewing", True),
        ("previewed", True),
        ("queued", True),
        ("running", True),
        ("cancelling", True),
        ("paused_v9", True),
        ("stalled", False),
        ("expired", False),
        ("superseded", False),
        ("refused", False),
        ("done", False),
        ("undo_queued", False),
        ("undoing", False),
        ("undone", False),
        ("cancelled", False),
        ("failed", False),
    ],
)
def test_which_states_hold_their_upload_parts(state: str, held: bool) -> None:
    assert aj.holds_parts(state) is held


def test_an_undo_s_figures_read_back_from_the_job_s_counts() -> None:
    figures = aj.UndoCounts(documents=5, removed=3, held=1, rewritten=1, outcome="undone")
    assert aj.UndoCounts.of({"documents": 9, "undo": figures.to_json()}) == figures
    assert aj.UndoCounts.of({"documents": 9}) is None
    # A figure that is no whole number, or an outcome that is no text, reads as none.
    bad = {
        "undo": {"documents": "5", "removed": True, "held": 1.5, "rewritten": None, "outcome": 1}
    }
    assert aj.UndoCounts.of(bad) == aj.UndoCounts()


@pytest.mark.parametrize(
    ("documents", "removed", "held", "rewritten"), [(5, 3, 1, 1), (5, 5, 0, 0), (2, 2, 1, 0)]
)
def test_what_an_undo_neither_removed_nor_found_held_was_rewritten(
    documents: int, removed: int, held: int, rewritten: int
) -> None:
    assert aj.undo_balance(documents, removed, held) == rewritten


def test_an_undo_s_count_is_the_one_its_preview_stored() -> None:
    counted = replace(_decision("undo_preview"), preview='{"as_of": "x", "documents": 4}')
    assert aj.undo_documents(counted) == 4
    assert aj.undo_documents(_decision("undo")) == 0
    assert aj.undo_values("ai_1", "s1") == {
        "op": "archive_undo",
        "job_id": "ai_1",
        "source_id": "s1",
    }


def test_a_new_job_id_has_the_job_id_shape() -> None:
    ids = {aj.new_job_id() for _ in range(20)}
    assert len(ids) == 20 and all(aj.JOB_ID.fullmatch(i) for i in ids)


def _fleet(monkeypatch: pytest.MonkeyPatch, *versions: int, error: bool = False) -> None:
    async def read_live(ch: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        assert all_deployments
        if error:
            raise RuntimeError("unreachable")
        return [{"schema_version": v} for v in versions]

    monkeypatch.setattr(archive_import.ch, "get_client", lambda: object())
    monkeypatch.setattr(instances, "read_live", read_live)


@pytest.mark.parametrize(
    "fleet",
    [(aj.ARCHIVE_IMPORT_MIGRATION, aj.ARCHIVE_IMPORT_MIGRATION - 1), (), None],
    ids=["a replica one migration behind", "no live replica", "an unread fleet"],
)
def test_the_gate_refuses_until_every_live_replica_runs_the_migration(
    monkeypatch: pytest.MonkeyPatch, fleet: tuple[int, ...] | None
) -> None:
    _fleet(monkeypatch, *(fleet or ()), error=fleet is None)
    with pytest.raises(OverloadedError) as refused:
        asyncio.run(archive_import.require_fleet())
    assert refused.value.extra == {
        "retry_after_s": 30,
        "reason": "rollout_incomplete",
        "retryable": True,
    }
    assert refused.value.message == machines.ROLLOUT_INCOMPLETE


def test_the_gate_passes_once_every_live_replica_runs_the_migration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fleet(monkeypatch, aj.ARCHIVE_IMPORT_MIGRATION, aj.ARCHIVE_IMPORT_MIGRATION + 3)
    asyncio.run(archive_import.require_fleet())
