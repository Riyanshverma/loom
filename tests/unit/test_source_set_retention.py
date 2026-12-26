"""knowledge.source.set_retention against in-memory stores: a dry run counts and hashes and
writes nothing, a deleting change needs the source's name and a live hash and then waits
an hour, a lengthening is in force at once, a cancel restores the values before, and what
runs while the sources lease is held is the short list of keyed statements 7.1 counts."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth import machines, reach
from server.auth.authz import Role
from server.core import ch
from server.core.errors import (
    BadConfigError,
    HoldsUnreadableError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_sources import KnowledgeSourceSetRetentionInput
from server.knowledge.app import document_removals, legal_holds, source_controls
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import store_check as check
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.source_controls import (
    SOURCE_BACKFILL_MIGRATION,
    SOURCE_CONTROLS_MIGRATION,
    Item,
    Thread,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import source_controls as store
from server.knowledge.store import source_governance as gov_store
from server.knowledge.store import source_rules as rules_store
from server.knowledge.store import sources as sources_store
from server.knowledge.store import store_check as check_store
from server.knowledge.store.store_check import StoredCheck
from server.memory.app import decision_lineage
from server.settings import settings

NOW = datetime(2026, 12, 13, 13, 2, tzinfo=UTC)
SID = "11111111-2222-4333-8444-555555555555"
ORG, NS, NAME = "acme", "legal", "board-calls"
ADMIN = "human:ana@acme.com"
# A recording config that reads people's meetings.
SCOPED = {"provider": "zoom", "scope": "users", "users": ["ada@example.com"]}


@dataclass
class World:
    src: KnowledgeSource
    now: datetime = NOW
    controls: list[dict[str, Any]] = field(default_factory=list)  # every version written
    changes: list[dict[str, Any]] = field(default_factory=list)
    items: list[Item] = field(default_factory=list)
    threads: list[Thread] = field(default_factory=list)  # a chat source's stored threads
    held: HeldSet | None = None  # None: unreadable
    fleet: bool = True
    change_no: int = 0
    sync: dict[str, str] = field(default_factory=dict)
    unsettled: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)  # the governance row's counts
    candidates: list[tuple[str, list[str]]] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)
    check_row: StoredCheck | None = None  # the source's store check row
    store: list[Removal] = field(default_factory=list)  # `store_deleted` records
    live: set[str] | None = None  # live copies of the source; None: every address
    documents: int = 0  # what `count_documents` answers
    leased: bool = False
    leases: int = 0
    statements: list[str] = field(default_factory=list)  # every statement sent
    in_lease: list[list[str]] = field(default_factory=list)  # those of each lease hold

    def sent(self, what: str) -> None:
        self.statements.append(what)
        if self.leased:
            self.in_lease[-1].append(what)

    def newest(self, rows: Sequence[dict[str, Any]], key: str) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            if r[key] not in out or r["version"] >= out[r[key]]["version"]:
                out[r[key]] = r
        return out

    def writes(self) -> int:
        return sum(s.startswith("insert") for s in self.statements)

    def check(self) -> check.CheckState:
        row = self.check_row
        return check.CheckState() if row is None else check.decode(*row, source_id=SID)

    def put_check(self, state: check.CheckState) -> None:
        self.check_row = StoredCheck(SID, check.encode(state))

    def done_check(self, *missing: str, check_id: str = "sc_1", days_ago: float = 1) -> None:
        """A done check that found `missing` deleted at the store, with their candidates."""
        end = self.now - timedelta(days=days_ago)
        self.put_check(
            check.CheckState(
                state="done",
                check_id=check_id,
                checked=len(missing) + 1,
                total=len(missing) + 1,
                missing_at_store=len(missing),
                started_at=end - timedelta(hours=1),
                finished_at=end,
            )
        )
        for uri in missing:
            self.store.append(
                Removal(
                    removal_id=f"r-{check_id}-{uri}",
                    kind="privacy",
                    cause="store_deleted",
                    state="candidate",
                    source_name=NAME,
                    item_type="meeting_transcript",
                    item_time=NOW - timedelta(days=90),
                    hold_ids=(),
                    pass_id="",
                    source_uri=uri,
                    address_sha256=hashlib.sha256(uri.encode()).hexdigest(),
                    change_id=check_id,
                )
            )

    def store_states(self, change_id: str) -> dict[str, str]:
        return {r.source_uri: r.state for r in self.store if r.change_id == change_id}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(KnowledgeSource(org=ORG, namespace=NS, name=NAME, kind="recording", source_id=SID))
    w.held = HeldSet({}, {})

    async def source_or_404(org: str, namespace: str, name: str) -> KnowledgeSource:
        w.sent("source")
        if name != w.src.name:
            raise NotFoundError("no source", reason="source_not_found")
        return w.src

    @asynccontextmanager
    async def sources_lease(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        assert not w.leased
        w.leased, w.leases = True, w.leases + 1
        w.in_lease.append([])
        try:
            yield
        finally:
            w.leased = False

    async def read_controls(org: str, ns: str, names: Sequence[str]) -> dict[str, Any]:
        w.sent("read controls")
        return {n: r for n, r in w.newest(w.controls, "source_name").items() if n in names}

    async def read_changes(org: str, ns: str, names: Sequence[str], **kw: Any) -> list[Any]:
        w.sent("read changes")
        states = kw.get("states")
        return [r for r in w.newest(w.changes, "change_id").values() if r["state"] in states]

    async def controls_next_version(org: str, ns: str, name: str) -> int:
        w.sent("controls version")
        return len(w.controls) + 1

    async def insert_controls(rows: list[dict[str, Any]]) -> None:
        w.sent("insert controls")
        w.controls += rows

    async def next_change_no(org: str, ns: str) -> int:
        w.sent("change number")
        w.change_no += 1
        return w.change_no

    async def change_next_version(org: str, ns: str, name: str, change_id: str) -> int:
        w.sent("change version")
        return len(w.changes) + 1

    async def insert_changes(rows: list[dict[str, Any]]) -> None:
        w.sent("insert change")
        w.changes += rows

    async def plan_items(org: str, ns: str, tag: str, **kw: Any) -> tuple[list[Item], int]:
        w.sent("plan items")
        cutoff = kw["cutoff"]
        past = [i for i in w.items if i.item_time is not None and i.item_time < cutoff]
        return past, sum(i.item_time is None for i in w.items)

    async def plan_threads(org: str, ns: str, tag: str, **kw: Any) -> list[Thread]:
        w.sent("plan threads")
        found = [
            t
            for t in w.threads
            if t.first_at < kw["first_before"] and t.item_time >= kw["last_from"]
        ]
        return sorted(found, key=lambda t: t.uri)

    async def counts(*_: Any, **__: Any) -> gov_store.Counts:
        w.sent("counts")
        return gov_store.Counts(0, 0, 0)

    async def update_state(org: str, ns: str, name: str, **kw: Any) -> dict[str, Any]:
        w.sent("read governance row")
        w.sent("insert governance row")
        delta = kw["delta"]
        w.unsettled += [i for i in delta.add_unsettled if i not in w.unsettled]
        w.counts |= dict(delta.counts or {})
        return {}

    async def read_state(src: KnowledgeSource) -> dict[str, str]:
        w.sent("read sync state")
        return dict(w.sync)

    async def update_sync(src: KnowledgeSource, state: dict[str, str], changes: Any) -> None:
        w.sent("insert sync state")
        detail = json.loads(state.get("detail") or "{}") | changes
        w.sync = {**state, "detail": json.dumps(detail)}

    async def held_set(org: str, ns: str) -> HeldSet:
        if w.held is None:
            raise HoldsUnreadable("down")
        return w.held

    async def removal_effects(org: str, ns: str, uris: list[str]) -> dict[str, tuple[int, int]]:
        w.sent("removal effects")
        return {u: (1, 0) for u in uris}

    async def fleet_at(client: Any, migration: int) -> bool:
        return w.fleet

    async def record_candidates(org: str, ns: str, uris: list[str], **kw: Any) -> None:
        w.candidates.append((kw["change_id"], list(uris)))

    async def cancel_candidates(org: str, ns: str, change_id: str) -> None:
        w.cancelled.append(change_id)
        w.store = [
            replace(r, state="cancelled")
            if r.change_id == change_id and r.state == "candidate"
            else r
            for r in w.store
        ]

    async def read_checks(org: str, ns: str, names: Sequence[str]) -> dict[str, StoredCheck]:
        w.sent("read check")
        return {NAME: w.check_row} if w.check_row is not None and NAME in names else {}

    async def write_checks(org: str, ns: str, rows: dict[str, StoredCheck]) -> None:
        w.sent("insert check")
        w.check_row = rows[NAME]

    async def count_documents(org: str, ns: str, tag: str) -> int:
        w.sent("count documents")
        return w.documents

    async def copies_named(org: str, ns: str, uris: list[str], **_: Any) -> dict[str, Any]:
        w.sent("copies named")
        return {u: ("d", "") for u in uris if w.live is None or u in w.live}

    async def removals_where(org: str, ns: str, *, limit: int, **kw: Any) -> list[Removal]:
        w.sent("removals where")
        after = kw.get("after", ("", ""))
        found = sorted(
            (
                r
                for r in w.store
                if r.state == kw["state"]
                and all(
                    getattr(r, k) == kw[k]
                    for k in ("cause", "change_id", "source_name")
                    if kw.get(k)
                )
                and (r.address_sha256, r.removal_id) > after
            ),
            key=lambda r: (r.address_sha256, r.removal_id),
        )
        return found[:limit]

    async def namespace_retention(org: str, ns: str) -> tuple[int, str]:
        return 0, ""

    for target, name, fn in [
        (source_ops, "_source_or_404", source_or_404),
        (source_ops, "sources_lease", sources_lease),
        (source_ops, "_read_state", read_state),
        (source_ops, "_update_state", update_sync),
        (store, "read_controls", read_controls),
        (store, "read_changes", read_changes),
        (store, "controls_next_version", controls_next_version),
        (store, "insert_controls", insert_controls),
        (store, "next_change_no", next_change_no),
        (store, "change_next_version", change_next_version),
        (store, "insert_changes", insert_changes),
        (gov_store, "plan_items", plan_items),
        (gov_store, "plan_threads", plan_threads),
        (gov_store, "counts", counts),
        (gov_store, "update_state", update_state),
        (legal_holds, "held_set", held_set),
        (decision_lineage, "removal_effects", removal_effects),
        (machines, "fleet_at", fleet_at),
        (ch, "get_client", lambda: None),
        (document_removals, "record_candidates", record_candidates),
        (document_removals, "cancel_candidates", cancel_candidates),
        (document_removals, "removals_where", removals_where),
        (check_store, "read_checks", read_checks),
        (check_store, "write_checks", write_checks),
        (sources_store, "count_documents", count_documents),
        (sources_store, "copies_named", copies_named),
        (settings, "knowledge_source_sync_enabled", True),
        (source_controls, "namespace_retention", namespace_retention),
        (source_controls, "writer_actor", lambda: ADMIN),
        (source_controls, "utc_now", lambda: w.now),
    ]:
        monkeypatch.setattr(target, name, fn)
    return w


def _transcripts(w: World, *days_old: float) -> None:
    w.items = [
        Item(f"zoom://rec/{n}", NOW - timedelta(days=d), "meeting_transcript")
        for n, d in enumerate(days_old)
    ]


def call(**kw: Any) -> Any:
    body = KnowledgeSourceSetRetentionInput(org=ORG, namespace=NS, name=NAME, **kw)
    return asyncio.run(source_controls.handle_knowledge_source_set_retention(body))


def _confirmed(w: World, days: int = 30) -> Any:
    digest = call(retention_days=days, dry_run=True).would_delete.preview_sha256
    return call(retention_days=days, confirm=NAME, preview_sha256=digest)


def test_a_dry_run_counts_and_hashes_and_writes_nothing(world: World) -> None:
    _transcripts(world, 40, 31, 2)
    out = call(retention_days=30, dry_run=True)
    would = out.would_delete
    assert would.documents == 2 and would.by_type.meeting_transcript == 2
    assert len(would.preview_sha256) == 64 and would.decisions_deleted == 2
    assert out.retention_days == 0 and not out.changed
    assert world.writes() == 0 and world.leases == 0


def test_a_deleting_change_without_confirm_answers_the_counts_and_no_hash(world: World) -> None:
    _transcripts(world, 40)
    with pytest.raises(ValidationError) as e:
        call(retention_days=30)
    assert e.value.extra["code"] == "CONFIRM_REQUIRED"
    assert e.value.extra["would_delete"]["documents"] == 1
    assert e.value.extra["would_delete"]["preview_sha256"] == ""
    assert world.writes() == 0


def test_a_hash_from_before_a_document_was_added_is_stale(world: World) -> None:
    _transcripts(world, 40)
    digest = call(retention_days=30, dry_run=True).would_delete.preview_sha256
    _transcripts(world, 40, 35)
    with pytest.raises(PreconditionFailedError) as e:
        call(retention_days=30, confirm=NAME, preview_sha256=digest)
    assert e.value.extra["reason"] == "preview_stale"
    assert e.value.extra["would_delete"]["documents"] == 2
    assert world.writes() == 0


def test_a_confirm_within_the_hour_opens_a_pending_change(world: World) -> None:
    _transcripts(world, 40, 31)
    digest = call(retention_days=30, dry_run=True).would_delete.preview_sha256
    world.now = NOW + timedelta(minutes=50)
    out = call(retention_days=30, confirm=NAME, preview_sha256=digest)
    change = out.pending_change
    assert out.changed and change.id == "pc_1" and change.documents == 2
    assert out.retention_days == 0  # the controls change when the hour is over
    assert world.candidates == [("pc_1", ["zoom://rec/0", "zoom://rec/1"])]


def test_a_hash_past_its_hour_is_stale(world: World) -> None:
    _transcripts(world, 40)
    digest = call(retention_days=30, dry_run=True).would_delete.preview_sha256
    world.now = NOW + timedelta(minutes=61)
    with pytest.raises(PreconditionFailedError) as e:
        call(retention_days=30, confirm=NAME, preview_sha256=digest)
    assert e.value.extra["reason"] == "preview_stale"


def test_a_change_while_one_is_pending_is_refused_dry_run_too(world: World) -> None:
    _transcripts(world, 40)
    _confirmed(world)
    for dry_run in (False, True):
        with pytest.raises(PreconditionFailedError) as e:
            call(retention_days=20, dry_run=dry_run)
        assert e.value.extra["reason"] == "change_pending"
        assert e.value.extra["pending_change"]["id"] == "pc_1"


def test_lengthening_is_in_force_at_once_with_the_values_before(world: World) -> None:
    out = call(retention_days=365)
    assert out.changed and out.retention_days == 365 and out.previous.retention_days == 0
    _transcripts(world, 40)
    out = call(retention_days=400)
    assert out.retention_days == 400 and out.previous.retention_days == 365


def test_a_cancel_restores_and_cancels_the_candidates(world: World) -> None:
    _transcripts(world, 40)
    _confirmed(world)
    out = call(cancel_pending="pc_1")
    assert out.changed and out.restored == "Retention goes back to none."
    assert world.cancelled == ["pc_1"] and world.unsettled == ["pc_1"]
    state = world.newest(world.changes, "change_id")["pc_1"]["state"]
    assert state == "cancelled"
    assert call(cancel_pending="pc_1").changed  # a retry cancels the candidates again
    assert world.cancelled == ["pc_1", "pc_1"]


def test_an_applied_change_cannot_be_cancelled(world: World) -> None:
    _transcripts(world, 40)
    _confirmed(world)
    row = dict(world.newest(world.changes, "change_id")["pc_1"])
    world.changes.append(row | {"state": "applied", "version": row["version"] + 1})
    with pytest.raises(PreconditionFailedError) as e:
        call(cancel_pending="pc_1")
    assert e.value.extra["reason"] == "change_applied"


def test_an_unknown_change_id_is_not_found(world: World) -> None:
    with pytest.raises(NotFoundError) as e:
        call(cancel_pending="pc_9")
    assert e.value.extra["reason"] == "change_not_found"


def test_cancel_pending_goes_alone(world: World) -> None:
    with pytest.raises(ValidationError):
        call(cancel_pending="pc_1", retention_days=30)


def test_a_fleet_behind_refuses_a_write_but_not_a_dry_run(world: World) -> None:
    world.fleet = False
    assert not call(retention_days=30, dry_run=True).changed
    with pytest.raises(OverloadedError) as e:
        call(retention_days=30)
    assert e.value.extra["retry_after_s"] == 30
    assert world.writes() == 0


def test_github_retention_names_every_document_and_waits_for_the_build_that_applies_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.domain.source_controls import GITHUB_RETENTION_MIGRATION

    world.src = KnowledgeSource(org=ORG, namespace=NS, name=NAME, kind="github", source_id=SID)
    with pytest.raises(BadConfigError) as e:
        call(retention_days=365, dry_run=True)
    assert e.value.extra["reason"] == "scope_required"
    asked: list[int] = []
    behind = {GITHUB_RETENTION_MIGRATION}

    async def fleet_at(client: Any, migration: int) -> bool:
        asked.append(migration)
        return migration not in behind

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    # A preview needs no fleet; the write waits for every replica to apply it.
    assert not call(retention_days=365, retention_scope="all", dry_run=True).changed
    with pytest.raises(OverloadedError):
        call(retention_days=365, retention_scope="all")
    assert world.writes() == 0 and asked[-1] == GITHUB_RETENTION_MIGRATION
    behind.clear()
    out = call(retention_days=365, retention_scope="all")
    assert out.changed and out.retention_days == 365 and world.writes() > 0


def test_an_unreadable_held_set_refuses(world: World) -> None:
    world.held = None
    with pytest.raises(HoldsUnreadableError):
        call(retention_days=30, dry_run=True)


def test_a_mirrored_source_takes_no_retention(world: World) -> None:
    world.src = KnowledgeSource(
        org=ORG, namespace=NS, name=NAME, kind="gdrive", source_id=SID, access="mirrored"
    )
    with pytest.raises(BadConfigError) as e:
        call(retention_days=30, dry_run=True)
    assert e.value.extra["reason"] == "not_governable"


def test_a_slack_source_takes_retention(world: World) -> None:
    world.src = KnowledgeSource(org=ORG, namespace=NS, name=NAME, kind="slack", source_id=SID)
    assert call(retention_days=30, dry_run=True).retention_days == 0
    assert call(retention_days=30).retention_days == 30


def _assigned(w: World, access: str = "namespace") -> None:
    """A source assigned to a worker subject, its copies in the namespace or a mirror."""
    w.src = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name=NAME,
        kind="mcp",
        source_id=SID,
        credential_mode="worker",
        worker_subject="sa:fleet:scout",
        access=access,
    )


def _stored_window(w: World) -> Any:
    return w.newest(w.controls, "source_name")[NAME]["backfill_days"]


def test_an_assigned_source_takes_a_window_at_once_and_backfill_all_clears_it(
    world: World,
) -> None:
    """Fails when a window is not written, waits for a preview, loses its value before in
    `previous`, or `backfill_all` keeps it."""
    _assigned(world)
    out = call(backfill_days=365)
    assert out.changed and out.backfill_days == 365 and out.retention_days == 0
    assert out.previous is not None and out.previous.backfill_days is None
    assert _stored_window(world) == 365
    out = call(retention_days=30)
    assert (out.retention_days, out.backfill_days) == (30, 365)
    assert out.previous.backfill_days == 365
    out = call(backfill_all=True)
    assert out.backfill_days is None and _stored_window(world) is None
    assert not call(backfill_all=True).changed


def test_a_window_beside_a_deleting_change_is_in_force_at_once(world: World) -> None:
    """Fails when the window waits the retention change's hour, or the controls written
    beside the pending change carry the new retention."""
    _assigned(world)
    world.items = [Item("mcp://doc/1", NOW - timedelta(days=40), "other_document")]
    digest = call(retention_days=30, backfill_days=0, dry_run=True).would_delete.preview_sha256
    out = call(retention_days=30, backfill_days=0, confirm=NAME, preview_sha256=digest)
    assert out.pending_change is not None
    assert (out.retention_days, out.backfill_days) == (0, 0)
    stored = world.newest(world.controls, "source_name")[NAME]
    assert (stored["retention_days"], stored["backfill_days"]) == (0, 0)
    assert out.previous is not None and out.previous.backfill_days is None
    body = KnowledgeSourceSetRetentionInput(
        org=ORG, namespace=NS, name=NAME, retention_days=30, backfill_days=0
    )
    subject = source_controls.set_retention_audit_subject(body, out.model_dump(mode="json"))
    assert subject["action"] == "pending"
    assert subject["before"]["backfill_days"] is None
    assert (subject["after"]["retention_days"], subject["after"]["backfill_days"]) == (30, 0)


def test_a_window_alone_is_in_force_at_once_while_a_retention_change_waits(
    world: World,
) -> None:
    """Fails when a save that changes only the window is refused while a retention change
    waits its hour, reads a plan, touches the pending change or writes its retention,
    answers no change waiting, or is audited as a pending change; or when a dry run of it
    is refused, writes or answers no change waiting. A save of the window beside the
    retention in force is audited as set too."""
    _assigned(world)
    world.items = [Item("mcp://doc/1", NOW - timedelta(days=40), "other_document")]
    change = _confirmed(world).pending_change
    assert change is not None
    writes = world.writes()
    preview = call(backfill_days=10, dry_run=True)
    assert (preview.changed, preview.backfill_days, preview.would_delete) == (False, None, None)
    assert preview.pending_change is not None and preview.pending_change.id == change.id
    assert world.writes() == writes
    world.statements.clear()
    leases = world.leases
    out = call(backfill_days=10)
    assert (out.changed, out.retention_days, out.backfill_days) == (True, 0, 10)
    assert out.pending_change is not None and out.pending_change.id == change.id
    assert out.previous is not None and out.previous.backfill_days is None
    assert "plan items" not in world.statements and world.leases == leases + 1
    stored = world.newest(world.controls, "source_name")[NAME]
    assert (stored["retention_days"], stored["backfill_days"]) == (0, 10)
    assert world.newest(world.changes, "change_id")[change.id]["state"] == "pending"
    for asked in ({"backfill_days": 10}, {"backfill_days": 10, "retention_days": 0}):
        body = KnowledgeSourceSetRetentionInput(org=ORG, namespace=NS, name=NAME, **asked)
        subject = source_controls.set_retention_audit_subject(body, out.model_dump(mode="json"))
        assert (subject["action"], subject["change_id"], subject["documents"]) == ("set", "", 0)
        assert (subject["after"]["retention_days"], subject["after"]["backfill_days"]) == (0, 10)
    out = call(backfill_days=20, retention_days=0)
    assert out.pending_change is not None and out.pending_change.id == change.id
    assert (out.changed, out.backfill_days) == (True, 20)


def test_a_source_that_stops_taking_retention_cancels_its_pending_change(world: World) -> None:
    """Fails when the pending change of an assigned source switched to a mirror stays
    pending, where no view shows it and no cancel reaches it and a switch back applies
    it, or when its id does not join `unsettled`, which leaves its candidates open; or
    when a source with no pending change gets a write."""
    _assigned(world)
    world.items = [Item("mcp://doc/1", NOW - timedelta(days=40), "other_document")]
    change = _confirmed(world).pending_change
    assert change is not None
    asyncio.run(source_controls.cancel_pending_retention(world.src))
    assert world.newest(world.changes, "change_id")[change.id]["state"] == "cancelled"
    assert world.unsettled == [change.id]
    writes = world.writes()
    asyncio.run(source_controls.cancel_pending_retention(world.src))
    assert world.writes() == writes


def test_a_switch_to_a_mirror_before_the_lease_refuses_the_save(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a save planned on an assigned source that switched to a mirror before
    the lease opens a change or writes the window: a switch that found no change to
    cancel writes nothing the fingerprint sees, no view shows the change, no cancel
    reaches it and a switch back applies it."""
    _assigned(world)
    world.items = [Item("mcp://doc/1", NOW - timedelta(days=40), "other_document")]
    digest = call(retention_days=30, dry_run=True).would_delete.preview_sha256
    lease = source_ops.sources_lease

    @asynccontextmanager
    async def switched(org: str, namespace: str, **kw: Any) -> AsyncIterator[None]:
        _assigned(world, access="mirrored")
        async with lease(org, namespace, **kw):
            yield

    monkeypatch.setattr(source_ops, "sources_lease", switched)
    for body in (
        {"retention_days": 30, "confirm": NAME, "preview_sha256": digest},
        {"backfill_days": 10},
    ):
        _assigned(world)
        with pytest.raises(BadConfigError) as e:
            call(**body)
        assert e.value.extra["reason"] == "not_governable"
    assert world.leases == 2 and world.changes == [] and world.controls == []


def test_a_window_save_over_a_row_that_stopped_decoding_under_the_lease_writes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a window-only save whose controls row no longer decodes under the lease
    writes the values of the first read back: they would restore a retention changed in
    between, which the next pass deletes by."""
    _assigned(world)
    call(retention_days=365, backfill_days=30)
    lease = source_ops.sources_lease

    @asynccontextmanager
    async def rewritten(org: str, namespace: str, **kw: Any) -> AsyncIterator[None]:
        later = source_controls.defaults("mcp", SID)
        row = store.controls_row(world.src, later, "", actor="x", version=len(world.controls) + 1)
        world.controls.append(row | {"retention_scope": "every"})
        async with lease(org, namespace, **kw):
            yield

    monkeypatch.setattr(source_ops, "sources_lease", rewritten)
    writes = world.writes()
    with pytest.raises(PreconditionFailedError) as e:
        call(backfill_days=10)
    assert e.value.extra["reason"] == "preview_stale"
    assert world.writes() == writes
    stored = world.newest(world.controls, "source_name")[NAME]
    assert (stored["retention_scope"], stored["backfill_days"]) == ("every", None)


def test_a_save_without_the_retention_over_a_row_that_does_not_decode_writes_nothing(
    world: World,
) -> None:
    """Fails when a save that sends no retention, such as the window or the scope alone,
    to a source whose controls row does not decode writes the defaults beside it: they
    would clear the retention, scope and secret policy the row holds. A save that sends
    the retention too rewrites the row. A `follow_store` save sends none either
    (`test_turning_it_on_or_off_over_an_unreadable_row_writes_nothing`)."""
    _assigned(world)
    unreadable = store.controls_row(
        world.src, source_controls.defaults("mcp", SID), "", actor="x", version=1
    )
    world.controls.append(unreadable | {"retention_scope": "every"})
    writes = world.writes()
    for body in (
        {},
        {"dry_run": True},
        {"backfill_days": 30},
        {"backfill_all": True},
        {"backfill_days": 30, "dry_run": True},
        {"retention_scope": "all"},
        {"retention_scope": "all", "dry_run": True},
    ):
        with pytest.raises(PreconditionFailedError) as e:
            call(**body)
        assert e.value.extra["reason"] == "retention_unreadable"
    assert world.writes() == writes
    out = call(retention_days=0, backfill_days=30)
    assert out.changed and out.backfill_days == 30 and not out.retention_unreadable


def test_a_window_needs_a_source_assigned_to_a_worker(world: World) -> None:
    """Fails when a source that applies no window takes one, an assigned source takes the
    discussions scope, a mirrored one takes retention, or both window fields go."""
    with pytest.raises(BadConfigError) as e:
        call(backfill_days=30, dry_run=True)
    assert e.value.extra["reason"] == "backfill_not_supported"
    _assigned(world)
    with pytest.raises(BadConfigError) as e:
        call(retention_days=30, retention_scope="discussions", dry_run=True)
    assert e.value.extra["reason"] == "retention_scope_not_supported"
    _assigned(world, access="mirrored")
    with pytest.raises(BadConfigError) as e:
        call(backfill_days=30, dry_run=True)
    assert e.value.extra["reason"] == "not_governable"
    with pytest.raises(ValueError, match="not both"):
        KnowledgeSourceSetRetentionInput(
            org=ORG, namespace=NS, name=NAME, backfill_days=30, backfill_all=True
        )


def test_an_assigned_source_waits_for_the_window_migration(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when retention on an assigned source is written while a process that reads
    no window serves, or a served source waits for it."""
    asked: list[int] = []

    async def fleet_at(client: Any, migration: int) -> bool:
        asked.append(migration)
        return migration < SOURCE_BACKFILL_MIGRATION

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    assert call(retention_days=30).retention_days == 30
    world.controls.clear()
    _assigned(world)
    assert call(retention_days=30, dry_run=True).retention_days == 0
    with pytest.raises(OverloadedError) as e:
        call(backfill_days=30)
    assert e.value.extra["reason"] == "rollout_incomplete"
    assert asked == [SOURCE_CONTROLS_MIGRATION, SOURCE_BACKFILL_MIGRATION]
    assert world.controls == []


def _views(w: World, monkeypatch: pytest.MonkeyPatch, *sources: KnowledgeSource) -> Any:
    async def none(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    async def no_rules(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr(gov_store, "read_states", none)
    monkeypatch.setattr(rules_store, "read_active", no_rules)
    monkeypatch.setattr(sources_store, "read_states", none)
    return asyncio.run(source_controls.governance_views(ORG, NS, list(sources), admin=True))


def test_an_assigned_sources_view_reads_back_its_window(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when list and inspect leave out an assigned source's window or retention,
    draw it rules, answer a key for a source with no window, or give a mirrored one a
    view."""
    _assigned(world)
    call(backfill_days=0)
    view = _views(world, monkeypatch, world.src)[NAME]
    assert view.fields()["backfill_days"] == 0 and view.fields()["retention_scope"] == "all"
    assert view.rules is None and view.rule_counts == {}
    call(backfill_days=365)
    assert _views(world, monkeypatch, world.src)[NAME].fields()["backfill_days"] == 365
    call(backfill_all=True)
    assert "backfill_days" not in _views(world, monkeypatch, world.src)[NAME].fields()
    slack = KnowledgeSource(org=ORG, namespace=NS, name="team-chat", kind="slack", source_id=SID)
    assert "backfill_days" not in _views(world, monkeypatch, slack)["team-chat"].fields()
    _assigned(world, access="mirrored")
    assert _views(world, monkeypatch, world.src) == {}


def _chat(w: World, *spans: tuple[float, float], tags: tuple[str, ...] = ()) -> None:
    """A chat source with threads whose first and last messages are `spans` days old, each
    tagged with `tags` beside its own source's tag."""
    w.src = KnowledgeSource(org=ORG, namespace=NS, name=NAME, kind="slack", source_id=SID)
    w.threads = [
        Thread(
            f"slack://T0123ABCD/C0123ABCD/17{n}",
            NOW - timedelta(days=a),
            NOW - timedelta(days=b),
            (f"source:{NAME}", *tags),
        )
        for n, (a, b) in enumerate(spans)
    ]


def test_a_dry_run_counts_the_chat_threads_that_lose_older_messages(world: World) -> None:
    _chat(world, (40, 2), (45, 1), (20, 1))
    would = call(retention_days=30, dry_run=True).would_delete
    assert (would.shortened, would.shortened_on_hold, would.documents) == (2, 0, 0)
    # A held thread loses them once the hold ends: counted apart, not as deleted.
    world.held = HeldSet({}, {world.threads[0].uri: (7,)})
    would = call(retention_days=30, dry_run=True).would_delete
    assert (would.shortened, would.shortened_on_hold, would.documents_on_hold) == (1, 1, 0)
    # So is one tagged with another source a hold covers, as the governance pass tests it.
    _chat(world, (40, 2), (45, 1), tags=("source:board-chat",))
    world.held = HeldSet({"board-chat": (8,)}, {})
    would = call(retention_days=30, dry_run=True).would_delete
    assert (would.shortened, would.shortened_on_hold) == (0, 2)


def test_a_change_that_only_shortens_threads_takes_the_confirm_and_the_pending_hour(
    world: World,
) -> None:
    """Fails when a change that cuts messages for good, with every earlier version, is in
    force at once, with no typed confirm and no hour in which Cancel stops it."""
    _chat(world, (40, 2))
    with pytest.raises(ValidationError) as e:
        call(retention_days=30)
    assert e.value.extra["code"] == "CONFIRM_REQUIRED"
    assert "these messages" in str(e.value)
    assert e.value.extra["would_delete"]["shortened"] == 1
    assert world.writes() == 0
    out = _confirmed(world)
    change = out.pending_change
    assert out.changed and change.id == "pc_1" and change.documents == 0
    assert out.retention_days == 0  # the controls change when the hour is over
    assert world.candidates == []  # no document is deleted: no candidate record
    assert call(cancel_pending="pc_1").restored == "Retention goes back to none."


def test_a_change_that_shortens_only_held_threads_takes_the_confirm(world: World) -> None:
    """Fails when a cut that falls on held threads alone is in force at once, so the
    threads lose their older messages at the hold's release with nobody having seen or
    confirmed it."""
    _chat(world, (40, 2), tags=("source:board-chat",))
    world.held = HeldSet({"board-chat": (8,)}, {})
    with pytest.raises(ValidationError) as e:
        call(retention_days=30)
    assert e.value.extra["code"] == "CONFIRM_REQUIRED"
    assert e.value.extra["would_delete"]["shortened_on_hold"] == 1
    out = _confirmed(world)
    assert out.changed and out.pending_change.documents == 0


def test_a_shorter_retention_counts_only_what_it_cuts_and_a_longer_none(world: World) -> None:
    _chat(world, (25, 1))
    assert call(retention_days=30).retention_days == 30  # cuts nothing: at once
    _chat(world, (40, 2), (25, 1))
    assert call(retention_days=20, dry_run=True).would_delete.shortened == 2
    assert call(retention_days=365, dry_run=True).would_delete.shortened == 0


def test_a_hash_from_before_a_thread_came_to_straddle_the_cut_off_is_stale(world: World) -> None:
    _chat(world, (40, 2))
    world.items = [
        Item("slack://T0123ABCD/C0123ABCD/old", NOW - timedelta(days=40), "slack_thread")
    ]
    digest = call(retention_days=30, dry_run=True).would_delete.preview_sha256
    _chat(world, (40, 2), (35, 1))
    with pytest.raises(PreconditionFailedError) as e:
        call(retention_days=30, confirm=NAME, preview_sha256=digest)
    assert e.value.extra["reason"] == "preview_stale"
    assert e.value.extra["would_delete"]["shortened"] == 2
    fresh = call(retention_days=30, dry_run=True).would_delete.preview_sha256
    assert call(retention_days=30, confirm=NAME, preview_sha256=fresh).changed


def _unreadable(w: World) -> None:
    """A controls row of the live source id that does not decode, and its block."""
    w.controls.append(
        store.controls_row(
            w.src, source_controls.defaults("recording", SID), "", actor="x", version=1
        )
        | {"retention_scope": "every"}
    )
    w.sync = {"detail": json.dumps({"blocked": ["retention_unreadable"]})}


def test_an_unreadable_controls_row_is_rewritten_by_a_call_that_deletes_nothing(
    world: World,
) -> None:
    _unreadable(world)
    assert call(retention_days=30, dry_run=True).retention_unreadable
    out = call(retention_days=365)
    assert out.retention_days == 365 and not out.retention_unreadable


# ---- under the sources lease (7.1) ----


def test_a_confirm_that_deletes_nothing_holds_the_lease_for_seven_statements(
    world: World,
) -> None:
    world.sync = {"detail": json.dumps({"blocked": ["retention_unreadable"]})}
    call(retention_days=365)
    held = world.in_lease[0]
    assert held == [
        "source",
        "read controls",
        "read changes",
        "controls version",
        "insert controls",
        "read sync state",
        "insert sync state",
    ]
    assert json.loads(world.sync["detail"])["blocked"] == []


def test_a_confirm_over_an_unreadable_row_that_opens_a_change_holds_it_for_ten(
    world: World,
) -> None:
    world.controls.append(
        store.controls_row(
            world.src, source_controls.defaults("recording", SID), "", actor="x", version=1
        )
        | {"retention_days": -1}
    )
    world.sync = {"detail": json.dumps({"blocked": ["retention_unreadable"]})}
    _transcripts(world, 40)
    _confirmed(world)
    (held,) = world.in_lease[:1]
    assert len(held) == 10
    assert "plan items" not in held and "removal effects" not in held


def test_a_confirm_over_a_readable_row_that_opens_a_change_holds_it_for_eight(
    world: World,
) -> None:
    world.sync = {"detail": json.dumps({"blocked": ["retention_unreadable"]})}
    _transcripts(world, 40)
    _confirmed(world)
    (held,) = world.in_lease[:1]
    assert len(held) == 8 and "insert controls" not in held


def test_a_cancel_holds_the_lease_for_seven_statements(world: World) -> None:
    _transcripts(world, 40)
    _confirmed(world)
    before = len(world.in_lease)
    call(cancel_pending="pc_1")
    assert len(world.in_lease[before]) == 7


def test_a_dry_run_never_takes_the_lease(world: World) -> None:
    _transcripts(world, 40)
    call(retention_days=30, dry_run=True)
    assert world.leases == 0


# ---- the store check and follow-the-store ----


def _follow_confirmed(w: World) -> Any:
    digest = call(follow_store=True, dry_run=True).would_delete.preview_sha256
    return call(follow_store=True, confirm=NAME, preview_sha256=digest)


def _following(w: World) -> None:
    """Controls of the live source id with follow-the-store on."""
    controls = replace(source_controls.defaults("recording", SID), follow_store=True)
    w.controls.append(store.controls_row(w.src, controls, "", actor="x", version=1))


def test_starting_a_check_holds_the_lease_for_five_statements(world: World) -> None:
    world.documents = 1030
    out = call(start_store_check=True)
    assert out.changed and out.store_check.state == "running"
    assert (out.store_check.checked, out.store_check.total) == (0, 1030)
    assert world.in_lease == [
        ["source", "read controls", "read changes", "read check", "insert check"]
    ]
    assert "count documents" not in world.in_lease[0]
    assert world.check().check_id.startswith("sc_") and world.check().started_at == NOW


def test_a_running_check_is_answered_as_it_is(world: World) -> None:
    call(start_store_check=True)
    first = world.check()
    out = call(start_store_check=True)
    assert not out.changed and out.store_check.state == "running"
    assert world.check() == first and world.leases == 1


def test_a_new_check_names_the_one_it_replaces_for_its_first_slice_to_cancel(
    world: World,
) -> None:
    world.done_check("zoom://rec/1", check_id="sc_old")
    call(start_store_check=True)
    assert world.check().check_id != "sc_old" and world.check().replaces == "sc_old"
    assert world.cancelled == [] and world.store_states("sc_old") == {"zoom://rec/1": "candidate"}


def test_a_source_that_follows_the_store_takes_no_check(world: World) -> None:
    """Its sweeps ask Zoom; a check's candidates would hide their addresses from the
    follow sweeps, and governance never removes them."""
    world.done_check("zoom://rec/1", days_ago=8)
    _following(world)
    before = world.check_row
    with pytest.raises(BadConfigError) as e:
        call(start_store_check=True)
    assert e.value.extra["reason"] == "follow_store_on"
    assert world.check_row == before and world.leases == 0 and world.cancelled == []


def test_follow_store_turned_on_meanwhile_refuses_the_start_under_the_lease(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = source_controls.read_state
    reads = 0

    async def read_state(src: KnowledgeSource) -> source_controls.SourceState:
        nonlocal reads
        reads += 1
        if reads == 2:  # the re-read under the lease
            _following(world)
        return await real(src)

    monkeypatch.setattr(source_controls, "read_state", read_state)
    with pytest.raises(BadConfigError) as e:
        call(start_store_check=True)
    assert e.value.extra["reason"] == "follow_store_on" and world.check_row is None


def test_start_store_check_goes_alone_on_recording_sources_while_sync_runs(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValidationError):
        call(start_store_check=True, retention_days=30)
    world.src = KnowledgeSource(org=ORG, namespace=NS, name=NAME, kind="gdrive", source_id=SID)
    with pytest.raises(BadConfigError) as e:
        call(start_store_check=True)
    assert e.value.extra["reason"] == "store_check_kind"
    world.src = replace(world.src, kind="recording")
    monkeypatch.setattr(settings, "knowledge_source_sync_enabled", False)
    with pytest.raises(BadConfigError) as e:
        call(start_store_check=True)
    assert e.value.extra["reason"] == "sync_off"
    assert str(e.value).startswith("Loom cannot ask Zoom while source syncing is off")
    assert world.check_row is None and world.leases == 0


def test_start_store_check_waits_for_the_fleet(world: World) -> None:
    world.fleet = False
    with pytest.raises(OverloadedError):
        call(start_store_check=True)
    assert world.check_row is None


def test_follow_store_without_a_done_check_starts_nothing(world: World) -> None:
    out = call(follow_store=True, dry_run=True)
    assert out.store_check.state == "none" and out.would_delete is None
    assert not out.changed and world.check_row is None and world.writes() == 0
    with pytest.raises(PreconditionFailedError) as e:
        call(follow_store=True)
    assert e.value.extra["reason"] == "store_check_required"
    assert str(e.value) == "Loom needs a finished Zoom check first."
    assert e.value.extra["store_check"]["state"] == "none"


def test_a_stale_check_is_required_again(world: World) -> None:
    world.done_check("zoom://rec/1", days_ago=8)
    assert call(follow_store=True, dry_run=True).store_check.state == "stale"
    with pytest.raises(PreconditionFailedError) as e:
        call(follow_store=True)
    assert e.value.extra["store_check"]["state"] == "stale"


def test_a_done_check_previews_its_live_candidates_and_a_confirm_waits_an_hour(
    world: World,
) -> None:
    world.done_check("zoom://rec/1", "zoom://rec/2", "zoom://rec/3")
    world.live = {"zoom://rec/1", "zoom://rec/2"}  # the third is gone already
    out = call(follow_store=True, dry_run=True)
    would = out.would_delete
    assert would.documents == 2 and len(would.preview_sha256) == 64
    assert would.store_check.state == "done" and out.store_check.missing_at_store == 3
    assert not out.follow_store and world.writes() == 0
    confirmed = call(follow_store=True, confirm=NAME, preview_sha256=would.preview_sha256)
    change = confirmed.pending_change
    assert confirmed.changed and change.id == "pc_1" and change.documents == 2
    assert not confirmed.follow_store  # on when the hour is over
    row = world.newest(world.changes, "change_id")["pc_1"]
    assert row["cause"] == "store_check"
    assert json.loads(row["next"]) == {"follow_store": True, "check_id": "sc_1"}
    assert json.loads(row["previous"]) == {"follow_store": False}
    assert world.candidates == []  # the check wrote them


def test_a_done_check_that_found_nothing_turns_it_on_at_once(world: World) -> None:
    world.done_check()
    out = call(follow_store=True, dry_run=True)
    assert out.would_delete.documents == 0
    out = call(follow_store=True)
    assert out.changed and out.follow_store and out.previous.follow_store is False
    assert world.changes == []


# Fails when turning it on at once leaves the check's candidates open: no change settles
# them, so their records hide those addresses from every later follow sweep.
def test_turning_it_on_at_once_settles_the_candidates_of_copies_gone_already(
    world: World,
) -> None:
    world.done_check("zoom://rec/1")
    world.live = set()  # deleted in Loom since the check
    assert call(follow_store=True, dry_run=True).would_delete.documents == 0
    out = call(follow_store=True)
    assert out.changed and out.follow_store and world.changes == []
    assert world.unsettled == ["sc_1"] and world.cancelled == ["sc_1"]
    assert world.store_states("sc_1") == {"zoom://rec/1": "cancelled"}
    (held,) = world.in_lease[:1]  # 10 with a block to clear
    assert len(held) == 9 and held.index("insert governance row") < held.index("insert controls")


# Fails when a check started on a source added again under a removed one's name writes
# over that row's ids, whose candidates then stay open.
def test_a_check_started_over_a_removed_sources_row_cancels_its_candidates_first(
    world: World,
) -> None:
    gone = "11111111-2222-4333-8444-000000000099"
    left = check.CheckState(state="done", check_id="sc_old", replaces="sc_older")
    world.check_row = StoredCheck(gone, check.encode(left))
    out = call(start_store_check=True)
    assert out.changed and out.store_check.state == "running"
    assert world.cancelled == [check.follow_change_id(gone), "sc_old", "sc_older"]
    assert world.check().replaces == "" and world.check_row.source_id == SID


def test_a_recording_source_that_reads_people_checks_and_follows_the_store(
    world: World,
) -> None:
    """Its check and its sync ask Zoom for each listed person's recordings, so it takes the
    check and the switch as a source of meeting ids does."""
    world.src = replace(world.src, config=SCOPED)
    out = call(start_store_check=True)
    assert out.changed and out.store_check.state == "running"
    world.done_check()
    out = call(follow_store=True)
    assert out.changed and out.follow_store


def test_a_move_to_people_meanwhile_still_turns_following_on_under_the_lease(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An update that moved the source to people's meetings after this call read it lands
    first under the sources lease, and following turns on all the same."""
    world.done_check()
    real = source_ops._source_or_404
    reads = 0

    async def source_or_404(org: str, namespace: str, name: str) -> KnowledgeSource:
        nonlocal reads
        reads += 1
        if reads == 2:  # the re-read under the lease
            world.src = replace(world.src, config=SCOPED)
        return await real(org, namespace, name)

    monkeypatch.setattr(source_ops, "_source_or_404", source_or_404)
    out = call(follow_store=True)
    assert out.changed and out.follow_store and reads == 2


def test_follow_store_names_its_product_on_kinds_that_always_follow(world: World) -> None:
    world.src = KnowledgeSource(org=ORG, namespace=NS, name=NAME, kind="gdrive", source_id=SID)
    for follow in (True, False):
        with pytest.raises(BadConfigError) as e:
            call(follow_store=follow, dry_run=True)
        assert e.value.extra["reason"] == "follow_store_fixed"
        assert str(e.value).startswith("Documents deleted in Google Drive are always removed")
    with pytest.raises(BadConfigError):
        call(follow_store=False)
    assert world.writes() == 0 and world.cancelled == []


def test_follow_store_goes_in_a_save_of_its_own(world: World) -> None:
    with pytest.raises(BadConfigError) as e:
        call(follow_store=True, retention_days=30, dry_run=True)
    assert e.value.extra["reason"] == "one_change"
    assert str(e.value) == "Turn on deleting what Zoom deleted in a save of its own."


def test_a_pending_store_check_change_refuses_a_new_check(world: World) -> None:
    world.done_check("zoom://rec/1")
    _follow_confirmed(world)
    before = world.check_row
    with pytest.raises(PreconditionFailedError) as e:
        call(start_store_check=True)
    assert e.value.extra["reason"] == "change_pending"
    assert e.value.extra["pending_change"]["id"] == "pc_1"
    assert world.check_row == before and world.cancelled == []
    call(cancel_pending="pc_1")
    assert call(start_store_check=True).store_check.state == "running"
    assert world.cancelled == ["pc_1"] and world.check().replaces == "sc_1"


def test_cancelling_a_pending_store_check_change_keeps_the_checks_candidates(
    world: World,
) -> None:
    world.done_check("zoom://rec/1", "zoom://rec/2")
    before = call(follow_store=True, dry_run=True).would_delete
    _follow_confirmed(world)
    out = call(cancel_pending="pc_1")
    assert out.restored == "Loom keeps transcripts Zoom deleted, as before."
    assert world.cancelled == ["pc_1"]
    assert set(world.store_states("sc_1").values()) == {"candidate"}
    again = call(follow_store=True, dry_run=True).would_delete
    assert (again.documents, again.by_type) == (before.documents, before.by_type)
    assert again.preview_sha256 == before.preview_sha256


def test_turning_it_off_cancels_only_this_sources_follow_and_check_candidates(
    world: World,
) -> None:
    world.done_check("zoom://rec/1")
    _follow_confirmed(world)
    row = dict(world.newest(world.changes, "change_id")["pc_1"])
    world.changes.append(row | {"state": "applied", "version": row["version"] + 1})
    _following(world)
    world.counts["store_deleted_held"] = 4
    out = call(follow_store=False)
    assert out.changed and not out.follow_store and out.previous.follow_store is True
    assert world.cancelled == [check.follow_change_id(SID), "sc_1"]
    assert world.unsettled == [check.follow_change_id(SID), "sc_1"]
    # The deletions governance held go with the candidates it counted.
    assert world.counts["store_deleted_held"] == 0


# Fails when a turn-off whose cancel raised leaves nothing for governance: a retry finds
# the switch off and answers unchanged.
def test_turning_it_off_leaves_its_cancels_to_governance_when_they_fail(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.done_check("zoom://rec/1")
    _follow_confirmed(world)
    row = dict(world.newest(world.changes, "change_id")["pc_1"])
    world.changes.append(row | {"state": "applied", "version": row["version"] + 1})
    _following(world)

    async def down(*_: Any) -> None:
        raise RuntimeError("ClickHouse down")

    monkeypatch.setattr(document_removals, "cancel_candidates", down)
    with pytest.raises(RuntimeError):
        call(follow_store=False)
    assert world.unsettled == [check.follow_change_id(SID), "sc_1"]
    assert world.in_lease[-1].index("insert governance row") < world.in_lease[-1].index(
        "insert controls"
    )
    assert not call(follow_store=False).changed


def test_turning_it_off_beside_a_pending_retention_change_is_refused(world: World) -> None:
    _following(world)
    _transcripts(world, 40)
    _confirmed(world)
    for dry_run in (False, True):
        with pytest.raises(PreconditionFailedError) as e:
            call(follow_store=False, dry_run=dry_run)
        assert e.value.extra["reason"] == "change_pending"
        assert e.value.extra["pending_change"]["id"] == "pc_1"
    assert world.cancelled == []
    call(cancel_pending="pc_1")
    assert not call(follow_store=False).follow_store


def test_turning_it_on_or_off_over_an_unreadable_row_writes_nothing(world: World) -> None:
    """Fails when either switch, or its dry run, over a controls row that does not decode
    writes the row it would save beside the defaults: they would clear the retention,
    scope and secret policy the row holds. A save that sends the retention rewrites it."""
    world.done_check("zoom://rec/1")
    _unreadable(world)
    writes = world.writes()
    for follow in (True, False):
        for dry_run in (False, True):
            with pytest.raises(PreconditionFailedError) as e:
                call(follow_store=follow, dry_run=dry_run)
            assert e.value.extra["reason"] == "retention_unreadable"
    assert world.writes() == writes and world.in_lease == []
    assert json.loads(world.sync["detail"])["blocked"] == ["retention_unreadable"]
    out = call(retention_days=365)
    assert out.changed and not out.retention_unreadable


def test_turning_it_off_where_it_is_off_changes_nothing(world: World) -> None:
    world.done_check("zoom://rec/1")
    _follow_confirmed(world)
    out = call(follow_store=False)
    assert not out.changed and world.cancelled == []
    assert world.newest(world.changes, "change_id")["pc_1"]["state"] == "pending"


def test_a_retention_change_opened_while_following_keeps_following(world: World) -> None:
    _following(world)
    _transcripts(world, 40)
    _confirmed(world)
    row = world.newest(world.changes, "change_id")["pc_1"]
    assert json.loads(row["next"])["follow_store"] is True


def test_the_audit_names_the_store_check_and_the_switch_asked(world: World) -> None:
    out = call(start_store_check=True)
    body = KnowledgeSourceSetRetentionInput(
        org=ORG, namespace=NS, name=NAME, start_store_check=True
    )
    subject = source_controls.set_retention_audit_subject(body, out.model_dump(mode="json"))
    assert subject["action"] == "store_check"
    assert subject["check_id"] == out.store_check.check_id == world.check().check_id
    again = call(start_store_check=True)  # the running check, answered as it is
    subject = source_controls.set_retention_audit_subject(body, again.model_dump(mode="json"))
    assert (subject["action"], subject["check_id"]) == ("unchanged", "")
    dry = KnowledgeSourceSetRetentionInput(
        org=ORG, namespace=NS, name=NAME, follow_store=True, dry_run=True
    )
    out = call(follow_store=True, dry_run=True)
    subject = source_controls.set_retention_audit_subject(dry, out.model_dump(mode="json"))
    assert subject["action"] == "preview" and subject["after"]["follow_store"] is True
    assert subject["before"]["follow_store"] is False


def test_a_request_narrowed_to_an_audience_is_no_admin_of_a_source_s_governance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request narrowed to an audience reads a source's governance as an
    admin of its namespace, or asks the gate for the admin role to decide it, or when a
    request for the caller alone that the gate passes does not."""
    asked: list[tuple[Any, ...]] = []

    async def row_reach(*args: Any) -> bool:
        asked.append(args)
        return True

    monkeypatch.setattr(source_controls.authz, "row_reach", row_reach)
    audience = reach.Audience("group", name="g", sent="group:g")
    with reach.bound(reach.Reach(org=ORG, audience=audience)):
        assert asyncio.run(source_controls.is_admin(ORG, NS)) is False
    assert asked == []
    assert asyncio.run(source_controls.is_admin(ORG, NS)) is True
    assert asked == [(ORG, NS, Role.ADMIN)]
