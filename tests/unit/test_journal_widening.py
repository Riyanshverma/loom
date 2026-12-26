"""The widening side of `loom reconcile` (`server/cli/journal_widening.py`): which widening
changes the restored store lacks, decided from its rows as restored before any replay, the
audit event each gets and where it is filed, the windows no record covers, the redo of
every kind of widening change, and the last restore's readiness check."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pytest

from server.cli import journal_replay, journal_widening, restore_report
from server.cli.journal_replay import JournalRun, parse_points
from server.core import (
    backup_points,
    deployment_config,
    governance_journal,
    governance_replay,
    pg,
    restore_state,
)
from server.core import governance_journal_store as journal_store
from server.core.governance_fields import (
    GOVERNED_FIELDS,
    GOVERNED_SETTINGS,
    GROUP_CONSENT,
    NO_CONTROL,
    OVERRIDE_LIMITS,
    QUOTA_UNIT_RULES,
    REDO,
    UNREAD,
    holds,
)
from server.observability import audit
from tests.fixtures.governance import (
    AuditKeyRing,
    JournalPg,
    MemoryJournalStore,
    genesis_pending,
    journal_env,
    outbox_lacks,
    outbox_row,
)

ROOT = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
MARGIN = timedelta(minutes=5)
COVERED = "2026-03-01T09:00:00.000000Z"

NS = "loom.namespaces"
NS_KEY = {"org": "acme", "namespace": "team"}
HOLDS = "loom.legal_holds"
HOLD_KEY = {"org": "acme", "namespace": "team", "hold_no": 7}
GRANTS = "loom.namespace_grants"
GRANT_KEY = {"org": "acme", "namespace": "team", "subject": "public"}
SA = "loom.service_accounts"
SA_KEY = {"org": "acme", "name": "ci-bot"}
CONSENTS = "loom.delegation_consents"
CONSENT_KEY = {"org": "acme", "bot_id": "triage", "person_id": "ada", "consent_id": "c-1"}
AUDIENCE = "loom.code_repo_audience"
COLLECTIONS = "loom.collections"
GROUPS = "loom.principal_groups"
OVERRIDES = "loom.runtime_overrides"
TYPES = {
    NS: {
        "updated_at": "DateTime",
        "retention_days": "UInt16",
        "visibility": "String",
        "daily_cost_cap_usd": "Float64",
    },
    SA: {"namespaces": "Array(String)", "version": "UInt64"},
}


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fixed margin, and every table's head in ClickHouse."""
    monkeypatch.setattr(pg, "write_margin", lambda: MARGIN)
    monkeypatch.setattr(pg, "enabled", lambda: False)


@pytest.fixture
def ring(monkeypatch: pytest.MonkeyPatch) -> AuditKeyRing:
    return journal_env(monkeypatch)


def _ns(at: datetime) -> int:
    return int(at.timestamp()) * 10**9


def _unnamed(row: dict[str, Any]) -> dict[str, Any]:
    """An outbox row whose body names no write (`write_id`)."""
    body = json.loads(row["body"])
    del body["write_id"]
    return {**row, "body": json.dumps(body)}


def _records(
    table: str,
    old: Mapping[str, Any] | None,
    new: Mapping[str, Any] | None,
    at: datetime,
    *,
    change_id: str = "",
    pairs: Sequence[tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]] = (),
) -> list[dict[str, Any]]:
    """The outbox rows a governed write of one row (or of each of `pairs`) commits: its
    restrictive record just before `at`, its widening one at `at`, as `governed_write`
    writes them."""
    restrictive, widening = governance_journal._changes(
        table, list(pairs) or [(old, new)], actor="alice@example.com", default=UNREAD
    )
    change_id = change_id or uuid.uuid4().hex
    rows = []
    for c, when in [
        *((c, at - timedelta(milliseconds=1)) for c in restrictive),
        *((c, at) for c in widening),
    ]:
        row = outbox_row(when, body=dict(c.body), kind=c.kind, record_id=str(uuid.uuid4()))
        rows.append(
            {
                **row,
                "org": c.org,
                "namespace": c.namespace,
                "effect": c.effect,
                "filed_on": c.filed_on,
                "change_id": change_id,
                "actor": c.actor,
                "config_generation": c.config_generation,
            }
        )
    return rows


def _journal(
    ring: AuditKeyRing, rows: Sequence[dict[str, Any]], **genesis: Any
) -> MemoryJournalStore:
    st = MemoryJournalStore()
    asyncio.run(st.append([genesis_pending(ring, **{"coverage_start": COVERED, **genesis})]))
    if rows:
        asyncio.run(st.append([journal_store.Pending.from_row(r) for r in rows]))
    return st


def _run(st: journal_store.JournalStore | None, *, apply: bool = True) -> JournalRun:
    points = parse_points([T0.isoformat()])
    report = journal_replay.new_report(
        "clickhouse", points, apply=apply, store=st.kind if st else ""
    )
    return JournalRun(points, report, st)


class _Store:
    """The restored rows by table and key, the versions a replay writes over them, the
    reads in order, the restored namespaces and the audit events written."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *rows: tuple[str, dict[str, Any]]) -> None:
        self.rows = {(t, governance_replay.key_of(t, r)): r for t, r in rows}
        self.log: list[str] = []
        self.tags: list[str] = []
        self.events: list[dict[str, Any]] = []
        self.namespaces = {("acme", "team")}
        self.written_before: set[str] = set()
        monkeypatch.setattr(governance_replay, "column_types", self.column_types)
        monkeypatch.setattr(governance_replay, "heads", self.heads)
        monkeypatch.setattr(governance_replay, "write", self.write)
        monkeypatch.setattr(audit, "emit_strict", self.emit)
        monkeypatch.setattr(journal_widening, "written", self.written)
        monkeypatch.setattr(journal_widening, "restored_namespaces", self.restored)

    async def column_types(self, table: str, *, ch: Any) -> dict[str, str]:
        return TYPES.get(table, {})

    async def heads(
        self, table: str, keys: Any, *, ch: Any, tag: str = "reconcile.journal.field"
    ) -> dict[tuple[Any, ...], Any]:
        self.log.append(f"read {table}")
        self.tags.append(tag)
        found = (self.rows.get((table, governance_replay.key_of(table, k))) for k in keys)
        return {governance_replay.key_of(table, h): h for h in found if h is not None}

    async def write(self, table: str, rows: list[dict[str, Any]], *, ch: Any) -> None:
        self.log.append(f"write {table}")
        self.rows.update({(table, governance_replay.key_of(table, r)): r for r in rows})

    async def emit(self, event_type: str, **kw: Any) -> str:
        self.events.append({"event_type": event_type, **kw})
        return "hash"

    async def written(self, prefix: str, orgs: Any, since: datetime, *, ch: Any) -> set[str]:
        return {r for r in self.written_before if r.startswith(prefix)}

    async def restored(self, records: Any, *, ch: Any) -> set[tuple[str, str]]:
        return self.namespaces


def _reconciled(
    run: JournalRun,
    *,
    apply: bool = True,
    restored: Literal["clickhouse", "postgres"] = "clickhouse",
) -> int:
    """The journal's side of a reconcile in its order: verified, the restored rows read, then
    replayed and the widening changes listed."""
    assert asyncio.run(run.prepare(restored)) == 0
    asyncio.run(run.read_widening_heads(restored, ch=None))
    return asyncio.run(run.replay(restored, apply=apply, ch=None))


# -- held -------------------------------------------------------------------------------------


def _ns_head(**over: Any) -> dict[str, Any]:
    head = {
        **NS_KEY,
        "visibility": "private",
        "retention_days": 30,
        "updated_at": datetime(2026, 3, 1, 9, 0),
    }
    return {**head, **over}


def _visibility(value: str) -> dict[str, Any]:
    return {"key": NS_KEY, "fields": {"visibility": {"old": "private", "new": value}}}


@pytest.mark.parametrize(
    ("head", "expected"),
    [
        (None, False),  # no restored row
        (_ns_head(), False),  # older, without the change
        (_ns_head(visibility="public"), True),  # older, holding the change
        (_ns_head(updated_at=datetime(2026, 3, 1, 10, 2)), True),  # written after the record
        # Drawn at or after `until`: a version a reconcile may have written, which the row's
        # values decide.
        (_ns_head(updated_at=datetime(2026, 3, 1, 10, 5)), False),
        (_ns_head(updated_at=datetime(2026, 3, 1, 10, 5), visibility="public"), True),
    ],
)
def test_a_change_is_held_by_a_row_holding_it_or_written_after_it_and_before_until(
    head: dict[str, Any] | None, expected: bool
) -> None:
    heads = {} if head is None else {(NS, governance_replay.key_of(NS, head)): head}
    entry = _visibility("public")
    at, until = T0 + timedelta(minutes=1), T0 + timedelta(minutes=5)
    held = journal_widening.held(NS, entry, heads, restored="clickhouse", at=at, until=until)
    assert held is expected


def _edit(at: datetime) -> journal_widening._Edit:
    return journal_widening._Edit((at, 1), "r-1", "c-1", frozenset({"retention_days"}))


AT = T0 + timedelta(minutes=1)
UNTIL = T0 + MARGIN


@pytest.mark.parametrize(
    ("edits", "expected"),
    [
        ([], UNTIL),
        # Long before: its replay versions the row before the change.
        ([AT - timedelta(minutes=30)], UNTIL),
        # Within a second before: rounded up to the second, its version may follow the change.
        ([AT - timedelta(milliseconds=500)], AT - timedelta(milliseconds=500)),
        ([AT + timedelta(minutes=1)], AT + timedelta(minutes=1)),
        # Two in one second: the second's version is a second past the first's.
        (
            [AT - timedelta(milliseconds=1500), AT - timedelta(milliseconds=1400)],
            AT - timedelta(milliseconds=1400),
        ),
    ],
)
def test_a_version_is_trusted_until_a_restriction_whose_replay_may_follow_the_change(
    edits: list[datetime], expected: datetime
) -> None:
    trusted = journal_widening._trusted_until(AT, [_edit(e) for e in edits], UNTIL)
    assert trusted == expected


def test_a_change_a_wider_one_followed_before_the_backup_is_held_after_an_old_restriction(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retention was shortened half an hour before the backup, then the cost cap raised
    twice in its last minutes. The backup holds the wider cap at the second raise's version:
    both raises are held, since no replay of the old restriction writes a version after
    them."""
    old = _ns_head(retention_days=10, daily_cost_cap_usd=10.0)
    twenty = {**old, "daily_cost_cap_usd": 20.0}
    thirty = {**old, "daily_cost_cap_usd": 30.0}
    rows = [
        *_records(NS, {**old, "retention_days": 30}, old, T0 - timedelta(minutes=30)),
        *_records(NS, old, twenty, T0 - timedelta(minutes=2)),
        *_records(NS, twenty, thirty, T0 - timedelta(minutes=1)),
    ]
    store = _Store(monkeypatch, (NS, {**thirty, "updated_at": datetime(2026, 3, 1, 9, 59)}))
    run = _run(_journal(ring, rows))
    assert _reconciled(run) == 0
    assert run.report.widening == [] and store.events == []


def test_a_created_row_is_held_while_the_restored_table_holds_it_live() -> None:
    created = {"key": {"org": "acme", "subject": "eve"}, "fields": {"row": {"set": True}}}
    admins = "loom.org_admins"
    assert not holds(admins, created, None)
    assert holds(admins, created, {"org": "acme", "subject": "eve", "revoked_at": None})
    released = {"key": HOLD_KEY, "fields": {"state": {"old": "active", "new": "released"}}}
    assert holds(HOLDS, released, {**HOLD_KEY, "state": "released", "targets": []})
    assert not holds(HOLDS, released, {**HOLD_KEY, "state": "active", "targets": []})


def test_a_set_holds_the_members_a_change_let_in() -> None:
    added = {"key": SA_KEY, "fields": {"namespaces": {"added": ["e"]}}}
    assert holds(SA, added, {**SA_KEY, "namespaces": ["a", "e"]})
    assert not holds(SA, added, {**SA_KEY, "namespaces": ["a"]})
    # A keep-out entry lets a document back in by taking its hash out.
    let_back = {
        "key": {"org": "acme", "namespace": "team", "entry_id": "sx_1"},
        "fields": {"added_sha256": {"removed": ["d1"]}},
    }
    entry = {"org": "acme", "namespace": "team", "entry_id": "sx_1", "state": "active"}
    assert holds("loom.speaker_suppressions", let_back, {**entry, "added_sha256": ["d2"]})
    assert not holds("loom.speaker_suppressions", let_back, {**entry, "added_sha256": ["d1"]})


def test_an_emptied_set_an_empty_one_bounds_nothing_of_is_held_only_while_empty() -> None:
    """A consent with no audiences binds its tokens to none: taking its last one out widens,
    and any audience left in the stored set bounds the tokens again."""
    emptied = {"key": CONSENT_KEY, "fields": {"audiences": {"removed": ["a"]}}}
    assert not holds(CONSENTS, emptied, {**CONSENT_KEY, "audiences": ["a"]})
    assert not holds(CONSENTS, emptied, {**CONSENT_KEY, "audiences": ["b"]})
    assert holds(CONSENTS, emptied, {**CONSENT_KEY, "audiences": []})
    # Between two sets that bound, an added audience widens, as in any set.
    added = {"key": CONSENT_KEY, "fields": {"audiences": {"added": ["b"]}}}
    assert holds(CONSENTS, added, {**CONSENT_KEY, "audiences": ["a", "b"]})
    assert not holds(CONSENTS, added, {**CONSENT_KEY, "audiences": ["a"]})


@pytest.mark.parametrize(("restored", "listed"), [(["aud-a"], True), ([], False)])
def test_a_consent_whose_last_audience_was_taken_out_is_listed_while_one_is_restored(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, restored: list[str], listed: bool
) -> None:
    """After the backup a consent's last audience was taken out. A restored consent still
    bound to it lacks the change, whose event counts the audience and names none; one
    restored with none holds it."""
    old = {**CONSENT_KEY, "kind": "person", "ns_roles": [("team", "viewer")], "revoked": False}
    old["audiences"] = ["aud-a"]
    rows = _records(CONSENTS, old, {**old, "audiences": []}, T0 + timedelta(minutes=1))
    head = {**old, "audiences": restored, "version": _ns(T0 - timedelta(hours=1))}
    store = _Store(monkeypatch, (CONSENTS, head))
    run = _run(_journal(ring, rows))
    assert _reconciled(run) == 0
    counted = {"bot_id": "triage", "person_id": "ada", "consent_id": "c-1"}
    counted["audiences"] = "1 removed"
    assert [e["subject"]["ids"] for e in store.events] == ([counted] if listed else [])
    assert "aud-a" not in json.dumps([e["subject"] for e in store.events])


def test_a_change_in_a_store_not_restored_is_held_and_one_unread_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority, a ClickHouse restore leaves the Postgres heads as they
    were; a Postgres head keyed apart from its record cannot be read by its key, so its
    change is listed for an admin to check."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    at, until = T0 + timedelta(minutes=1), T0 + MARGIN
    entry = _visibility("public")
    assert journal_widening.held(NS, entry, {}, restored="clickhouse", at=at, until=until)
    bot = {"key": {"name": "triage"}, "fields": {"active": {"new": True}}}
    machines = "loom.machine_identities"
    assert not journal_widening.held(machines, bot, {}, restored="postgres", at=at, until=until)


# -- the events -------------------------------------------------------------------------------


def test_a_lost_widening_is_listed_from_the_row_read_before_any_replay(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The namespace was made public, then its retention shortened, both after the backup.
    The replay writes the retention's version, newer than the widening; read after it, the
    row would hide the lost visibility."""
    old = _ns_head()
    public = {**old, "visibility": "public"}
    shorter = {**public, "retention_days": 10}
    rows = [
        *_records(NS, old, public, T0 + timedelta(minutes=1)),
        *_records(NS, public, shorter, T0 + timedelta(minutes=2)),
    ]
    store = _Store(monkeypatch, (NS, old))
    run = _run(_journal(ring, rows))
    assert _reconciled(run) == 0
    assert store.log[:2] == [f"read {NS}", f"read {NS}"] and store.log[-1] == f"write {NS}"
    assert store.tags[:2] == ["reconcile.journal.widening", "reconcile.journal.field"]
    assert [r.status for r in run.report.restrictive] == ["applied"]
    [event] = store.events
    assert (event["event_type"], event["org"], event["namespace"]) == (
        journal_widening.EVENT,
        "acme",
        "team",
    )
    assert event["actor"] == "loom-reconcile"
    subject = event["subject"]
    assert (subject["fields"], subject["ids"], subject["label"]) == (
        ["visibility"],
        {},
        REDO["namespaces"].label,
    )
    # Ids only: the value the change set is in no field of the event.
    assert "public" not in json.dumps(subject)
    [listed] = run.report.widening
    assert (listed.event, listed.part, listed.filed) == ("written", "whole", ("acme", "team"))
    assert run.report.widening_by_kind == {"namespaces": 1}
    assert run.report.recovery_target_met


def test_a_step_that_writes_the_row_after_the_head_read_hides_no_lost_widening(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rows are read once the outbox is drained. A step before the replay (the source
    cleanup) writes a version drawn now, which read after it would hold every change
    recorded before it."""
    old = _ns_head()
    rows = _records(NS, old, {**old, "visibility": "public"}, T0 + timedelta(minutes=1))
    store = _Store(monkeypatch, (NS, old))
    journal = _journal(ring, rows)
    run = _run(journal)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    asyncio.run(run.read_widening_heads("clickhouse", ch=None))
    rewritten = {**old, "updated_at": datetime.now(UTC).replace(tzinfo=None, microsecond=0)}
    store.rows[(NS, governance_replay.key_of(NS, NS_KEY))] = rewritten
    assert asyncio.run(run.replay("clickhouse", apply=True, ch=None)) == 0
    assert [(w.kind, w.event) for w in run.report.widening] == [("namespaces", "written")]
    assert store.log.count(f"read {NS}") == 1  # the replay reads no widening head again
    # A second run reads the row the cleanup wrote, drawn after the backup's point and
    # margin: its values decide, and the change is listed again.
    store.written_before = {e["request_id"] for e in store.events}
    rerun = _run(journal)
    assert _reconciled(rerun) == 0
    assert [(w.kind, w.event) for w in rerun.report.widening] == [("namespaces", "already written")]


def test_a_change_listed_with_no_head_read_fails_the_run(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the restored rows a lost widening cannot be told from a held one: the run
    fails, and a run with no widening change to list does not."""
    old = _ns_head()
    rows = _records(NS, old, {**old, "visibility": "public"}, T0 + timedelta(minutes=1))
    store = _Store(monkeypatch, (NS, old))
    run = _run(_journal(ring, rows))
    assert asyncio.run(run.prepare("clickhouse")) == 0
    assert asyncio.run(run.replay("clickhouse", apply=True, ch=None)) == 1
    assert run.report.widening == [] and store.events == []
    empty = _run(_journal(ring, []))
    assert asyncio.run(empty.prepare("clickhouse")) == 0
    assert asyncio.run(empty.replay("clickhouse", apply=True, ch=None)) == 0


def test_a_rerun_of_the_same_restore_writes_no_event_twice(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _ns_head()
    rows = _records(NS, old, {**old, "visibility": "public"}, T0 + timedelta(minutes=1))
    store = _Store(monkeypatch, (NS, old))
    journal = _journal(ring, rows)
    assert _reconciled(_run(journal)) == 0
    store.written_before = {e["request_id"] for e in store.events}
    [first] = store.events
    rerun = _run(journal)
    assert _reconciled(rerun) == 0
    assert store.events == [first]
    assert [w.event for w in rerun.report.widening] == ["already written"]
    # The request id is the restore's and the row's: no time in it.
    assert first["request_id"] == f"{rerun.report.widening[0].restore_id}:{rows[0]['record_id']}:0"


def test_a_dry_run_lists_the_events_it_would_write(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _ns_head()
    rows = _records(NS, old, {**old, "visibility": "public"}, T0 + timedelta(minutes=1))
    store = _Store(monkeypatch, (NS, old))
    run = _run(_journal(ring, rows), apply=False)
    assert _reconciled(run, apply=False) == 0
    assert store.events == []
    assert [w.event for w in run.report.widening] == ["would write"]
    text = restore_report.render_text(run.report)
    assert "widening changes not re-applied:" in text and "  namespaces: 1" in text


def test_a_failed_event_fails_the_run_and_the_rest_are_written(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The namespace was made public, a grant made and the namespace's retention shortened.
    The visibility's event fails and the grant's is written. A second run reads the row
    the replay wrote at the restriction's time, after the lost change: the row's values
    decide, so the visibility's event is written then."""
    old = _ns_head()
    public = {**old, "visibility": "public"}
    rows = [
        *_records(NS, old, public, T0 + timedelta(minutes=1)),
        *_records(
            GRANTS,
            None,
            {**GRANT_KEY, "role": "viewer", "status": "active"},
            T0 + timedelta(minutes=2),
        ),
        *_records(NS, public, {**public, "retention_days": 10}, T0 + timedelta(minutes=3)),
    ]
    store = _Store(monkeypatch, (NS, old))
    emit = store.emit

    async def refused(event_type: str, **kw: Any) -> str:
        if kw["subject"]["kind"] == "namespaces":
            raise ConnectionError("refused")
        return await emit(event_type, **kw)

    monkeypatch.setattr(audit, "emit_strict", refused)
    journal = _journal(ring, rows)
    run = _run(journal)
    assert _reconciled(run) == 1
    assert [(w.kind, w.event) for w in run.report.widening] == [
        ("namespaces", "failed"),
        ("namespace_grants", "written"),
    ]
    monkeypatch.setattr(audit, "emit_strict", emit)
    store.written_before = {e["request_id"] for e in store.events}
    rerun = _run(journal)
    assert _reconciled(rerun) == 0
    assert [(w.kind, w.event) for w in rerun.report.widening] == [
        ("namespaces", "written"),
        ("namespace_grants", "already written"),
    ]


def test_a_change_whose_restored_row_is_not_read_is_listed_unchecked(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Postgres head keyed apart from its record cannot be read by its key: its change is
    listed, and its event and the report say it was not checked."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    machines = "loom.machine_identities"
    bot = {"name": "triage", "active": False}
    rows = _records(machines, bot, {**bot, "active": True}, T0 + timedelta(minutes=1))
    store = _Store(monkeypatch)
    run = _run(_journal(ring, rows))
    assert _reconciled(run, restored="postgres") == 0
    [listed] = run.report.widening
    [event] = store.events
    assert (listed.checked, event["subject"]["checked"]) == (False, False)
    assert "not checked: confirm before redoing" in restore_report.render_text(run.report)
    assert "read loom.machine_identities" not in store.log


@pytest.mark.parametrize("fails", ["heads", "namespaces", "events"])
def test_a_failed_listing_read_fails_the_run_and_the_restrictive_replay_still_runs(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    old = _ns_head()
    public = {**old, "visibility": "public"}
    rows = [
        *_records(NS, old, public, T0 + timedelta(minutes=1)),
        *_records(NS, public, {**public, "retention_days": 10}, T0 + timedelta(minutes=2)),
    ]
    store = _Store(monkeypatch, (NS, old))
    heads = store.heads

    async def refused(*a: Any, **kw: Any) -> Any:
        if fails != "heads" or kw.get("tag") == "reconcile.journal.widening":
            raise ConnectionError("refused")
        return await heads(*a, **kw)

    target = {
        "heads": (governance_replay, "heads"),
        "namespaces": (journal_widening, "restored_namespaces"),
        "events": (journal_widening, "written"),
    }[fails]
    read = getattr(*target)
    monkeypatch.setattr(*target, refused)
    journal = _journal(ring, rows)
    run = _run(journal)
    assert _reconciled(run) == 1
    assert [r.status for r in run.report.restrictive] == ["applied"]
    assert run.report.widening == [] and store.events == []
    # The rerun the failure asks for reads the row the replay wrote at the retention's
    # time, after the lost visibility: the row's values decide, and the change is listed.
    monkeypatch.setattr(*target, read)
    rerun = _run(journal)
    assert _reconciled(rerun) == 0
    assert [(w.fields, w.event) for w in rerun.report.widening] == [(["visibility"], "written")]


def test_a_rerun_lists_the_widening_part_of_a_change_whose_restrictive_part_was_replayed(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One write made the namespace public and shortened its retention. The replay writes
    the retention at its record's time rounded up to the whole second, after the widening
    part's record; a second run decides that row by its values and lists the widening part
    again."""
    old = _ns_head()
    at = T0 + timedelta(minutes=1, milliseconds=500)
    rows = _records(NS, old, {**old, "visibility": "public", "retention_days": 10}, at)
    store = _Store(monkeypatch, (NS, old))
    journal = _journal(ring, rows)
    assert _reconciled(_run(journal)) == 0
    assert store.rows[(NS, governance_replay.key_of(NS, NS_KEY))]["updated_at"] > at.replace(
        tzinfo=None
    )
    store.written_before = {e["request_id"] for e in store.events}
    rerun = _run(journal)
    assert _reconciled(rerun) == 0
    assert [(w.part, w.event) for w in rerun.report.widening] == [
        ("widening part", "already written")
    ]


def test_a_rerun_lists_as_superseded_a_change_the_first_run_found_held(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The namespace was made public within the margin before the backup, whose copy holds
    it, and made private again after the copy. The first run holds the change from the
    restored row's version and makes the restriction again. A rerun reads the row the
    replay wrote, which no longer holds the change, and lists it as superseded by the
    restriction: nothing to redo."""
    old = _ns_head()
    public = {**old, "visibility": "public"}
    [opened] = _records(NS, old, public, T0 - timedelta(minutes=2))
    [closed] = _records(NS, public, old, T0 + timedelta(minutes=2))
    copied = {**public, "updated_at": (T0 - timedelta(minutes=1)).replace(tzinfo=None)}
    store = _Store(monkeypatch, (NS, copied))
    journal = _journal(ring, [opened, closed])
    run = _run(journal)
    assert _reconciled(run) == 0
    assert [r.status for r in run.report.restrictive] == ["applied"]
    assert run.report.widening == [] and store.events == []
    rerun = _run(journal)
    assert _reconciled(rerun) == 0
    assert [(w.record_id, w.superseded_by, w.event) for w in rerun.report.widening] == [
        (opened["record_id"], closed["record_id"], "written")
    ]
    assert rerun.report.superseded == [opened["record_id"]]


def test_an_override_of_a_kind_this_build_does_not_name_is_listed_with_a_generic_redo(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A runtime override of a kind `REDO` does not name, as a newer build records it, and
    one recorded without its kind are each listed, named by the op the overrides' field
    rule names."""
    at = T0 + timedelta(minutes=1)

    def raised(key: dict[str, Any]) -> dict[str, Any]:
        body = {"rows": [{"key": key, "fields": {"value": {"old": 5, "new": 50}}}]}
        row = outbox_row(at, body=body, kind="runtime_overrides")
        return {**row, "org": "-", "namespace": "-", "effect": "widening", "filed_on": "deployment"}

    rows = [raised({"kind": "ratelimit.future", "key": '["acme"]'}), raised({"key": '["acme"]'})]
    store = _Store(monkeypatch)
    run = _run(_journal(ring, rows))
    assert _reconciled(run) == 0
    assert [(w.label, w.control, w.checked) for w in run.report.widening] == [
        ("runtime overrides widened", NO_CONTROL, True),
        ("runtime overrides widened", NO_CONTROL, False),
    ]
    assert all("`/v1/admin/settings.set`" in w.redo for w in run.report.widening)
    assert len(store.events) == 2


def test_a_fault_while_listing_fails_the_run_once_and_the_reconcile_goes_on(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _ns_head()
    rows = _records(NS, old, {**old, "visibility": "public"}, T0 + timedelta(minutes=1))
    store = _Store(monkeypatch, (NS, old))

    def fault(*a: Any, **kw: Any) -> dict[str, str]:
        raise RuntimeError("a fault")

    monkeypatch.setattr(journal_widening, "ids", fault)
    run = _run(_journal(ring, rows))
    assert _reconciled(run) == 1
    assert run.report.widening == [] and store.events == []


def test_a_record_of_several_rows_is_named_once_as_superseded_or_reversing(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = {**GRANT_KEY, "subject": "ada@example.com", "role": "viewer", "status": "active"}
    b = {**a, "subject": "bob@example.com"}
    revoke = {"status": "revoked", "revoked_at": T0}
    granted = _records(GRANTS, None, None, T0 + timedelta(minutes=1), pairs=[(None, a), (None, b)])
    revoked = _records(
        GRANTS,
        None,
        None,
        T0 + timedelta(minutes=2),
        pairs=[(a, {**a, **revoke}), (b, {**b, **revoke})],
    )
    hold, other = {**HOLD_KEY, "state": "active", "targets": []}, {**HOLD_KEY, "hold_no": 8}
    other = {**other, "state": "active", "targets": []}
    placed = _records(
        HOLDS, None, None, T0 + timedelta(minutes=3), pairs=[(None, hold), (None, other)]
    )
    released = _records(
        HOLDS,
        None,
        None,
        T0 + timedelta(minutes=4),
        pairs=[(hold, {**hold, "state": "released"}), (other, {**other, "state": "released"})],
    )
    _Store(monkeypatch)
    run = _run(_journal(ring, [*granted, *revoked, *placed, *released]))
    assert _reconciled(run) == 0
    assert len(run.report.widening) == 4
    assert run.report.superseded == [granted[0]["record_id"]]
    assert run.report.reversals == [(released[0]["record_id"], placed[0]["record_id"])]


def test_each_event_is_filed_where_its_change_was(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace's change on the namespace, an org's on the org (a sign-in link among
    them, keyed by its account's namespace as its own `auth.sso_linked` row names it), the
    deployment's on neither. A change of a namespace the restore lacks is filed on its org,
    and its event names neither that namespace nor the row, which the org's admins may not
    read, nor its change id, a request id that may name the namespace; the report names
    them."""
    at = T0 + timedelta(minutes=1)
    gone = {**GRANT_KEY, "namespace": "gone"}
    named = "code_repo_audience:acme:gone:1"
    link = {"email": "eve@example.com", "org": "acme", "namespace": "vault", "linked": False}
    rows = [
        *_records(GRANTS, None, {**GRANT_KEY, "role": "viewer", "status": "active"}, at),
        *_records(
            GRANTS, None, {**gone, "role": "viewer", "status": "active"}, at, change_id=named
        ),
        *_records("loom.org_admins", None, {"org": "acme", "subject": "eve"}, at),
        *_records(
            "loom.revoked_tokens",
            {"jti": "t-1", "issued_before": 10},
            {"jti": "t-1", "issued_before": 5},
            at,
        ),
        *_records("loom.sso_links", link, {**link, "linked": True}, at),
    ]
    store = _Store(monkeypatch)
    run = _run(_journal(ring, rows))
    assert _reconciled(run) == 0
    filed = [(e["subject"]["kind"], e["org"], e["namespace"]) for e in store.events]
    assert filed == [
        ("namespace_grants", "acme", "team"),
        ("namespace_grants", "acme", "-"),
        ("org_admins", "acme", "-"),
        ("revoked_tokens", "-", "-"),
        ("sso_links", "acme", "-"),
    ]
    assert [w.namespace_missing for w in run.report.widening] == ["", "gone", "", "", ""]
    assert [w.ids for w in run.report.widening] == [
        {"subject": "public"},
        {"namespace": "gone", "subject": "public"},
        {"subject": "eve"},
        {"jti": "t-1"},
        {"email": "eve@example.com", "namespace": "vault"},
    ]
    missing = store.events[1]["subject"]
    assert (missing["namespace_missing"], missing["ids"], missing["change_id"]) == (True, {}, "")
    assert "gone" not in json.dumps(missing) and "code_repo_audience:" not in json.dumps(missing)
    assert run.report.widening[1].change_id == named
    assert [e["subject"]["namespace_missing"] for e in store.events] == [
        False,
        True,
        False,
        False,
        False,
    ]
    assert "namespace gone not restored" in restore_report.render_text(run.report)


def test_the_widening_part_of_each_mixed_change_names_what_it_let_in(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A service account's namespaces {a, s} -> {a, e}, a repository's audience
    [group:x] -> [group:y], and a collection moved from p1 to p2, whose readers neither
    hold p1's nor are held by them. The replay makes each restrictive part again (`s` and
    `group:x` taken out, the collection detached), and each widening part is listed: the
    collection's event names p2, which its readers see as its parent, and the members an
    event counts are named in the report alone."""
    at = T0 + timedelta(minutes=1)
    before = _ns(T0 - timedelta(hours=1))
    account = {**SA_KEY, "namespaces": ["a", "s"], "version": before}
    repo = _audience("app", ["group:x"], source="op", generation=0)
    collection = {"org": "acme", "namespace": "c", "owner": "", "deleted": 0, "version": before}
    rows = [
        *_records(SA, account, {**account, "namespaces": ["a", "e"]}, at),
        *_records(AUDIENCE, repo, {**repo, "audience_grants": ["group:y"]}, at),
        *_records(
            COLLECTIONS,
            {**collection, "parent": ("p1", {"ada@example.com": 2})},
            {**collection, "parent": ("p2", {"bo@example.com": 2})},
            at,
        ),
    ]
    store = _Store(
        monkeypatch, (SA, account), (AUDIENCE, repo), (COLLECTIONS, {**collection, "parent": "p1"})
    )
    store.namespaces |= {("acme", "app"), ("acme", "c")}
    run = _run(_journal(ring, rows))
    assert _reconciled(run) == 0
    assert {r.kind: r.status for r in run.report.restrictive} == {
        "service_accounts": "applied",
        "code_repo_audience": "applied",
        "collections": "applied",
    }

    def restored(table: str, namespace: str, column: str) -> Any:
        key = SA_KEY if table == SA else {"org": "acme", "namespace": namespace}
        return store.rows[(table, governance_replay.key_of(table, key))][column]

    assert restored(SA, "", "namespaces") == ["a"]
    assert restored(AUDIENCE, "app", "audience_grants") == []
    assert restored(COLLECTIONS, "c", "parent") == ""
    listed = {w.kind: w for w in run.report.widening}
    assert {kind: (w.part, w.ids, w.members, w.filed) for kind, w in listed.items()} == {
        "service_accounts": (
            "widening part",
            {"name": "ci-bot", "namespaces": "1 added"},
            {"namespaces": ["e"]},
            ("acme", "-"),
        ),
        "code_repo_audience": (
            "widening part",
            {"audience_grants": "1 added"},
            {"audience_grants": ["group:y"]},
            ("acme", "app"),
        ),
        "collections": ("widening part", {"parent": "p2"}, {}, ("acme", "c")),
    }
    assert listed["service_accounts"].self_service
    assert listed["service_accounts"].control == "Settings → Tokens"
    subjects = [e["subject"] for e in store.events]
    assert [s["ids"] for s in subjects if s["kind"] == "collections"] == [{"parent": "p2"}]
    assert not any("members" in s for s in subjects)
    text = restore_report.render_text(run.report)
    assert "members: namespaces e" in text and "members: audience_grants group:y" in text


def test_a_release_names_the_hold_it_reverses_and_a_revoked_grant_supersedes_its_grant(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold = {**HOLD_KEY, "state": "active", "targets": []}
    grant = {**GRANT_KEY, "role": "viewer", "status": "active", "revoked_at": None}
    placed = _records(HOLDS, None, hold, T0 + timedelta(minutes=1))
    released = _records(HOLDS, hold, {**hold, "state": "released"}, T0 + timedelta(minutes=2))
    granted = _records(GRANTS, None, grant, T0 + timedelta(minutes=3))
    revoked = _records(
        GRANTS, grant, {**grant, "status": "revoked", "revoked_at": T0}, T0 + timedelta(minutes=4)
    )
    _Store(monkeypatch)
    run = _run(_journal(ring, [*placed, *released, *granted, *revoked]))
    assert _reconciled(run) == 0
    release, public = run.report.widening
    assert (release.reverses, release.superseded_by) == (placed[0]["record_id"], "")
    assert (public.reverses, public.superseded_by) == ("", revoked[0]["record_id"])
    assert run.report.reversals == [(released[0]["record_id"], placed[0]["record_id"])]
    assert run.report.superseded == [granted[0]["record_id"]]
    text = restore_report.render_text(run.report)
    assert f"superseded by {revoked[0]['record_id']}, do not redo" in text


@pytest.mark.parametrize("again", [False, True], ids=["public-private", "public-private-public"])
def test_writes_under_one_caller_request_id_are_each_a_change_of_their_own(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, again: bool
) -> None:
    """Fails when records are grouped by their request id: a caller that sends one
    `X-Request-Id` on every call made a namespace public, then private, and a restore to a
    point before both listed the first change as the widening part of the private one,
    superseded by nothing, so an operator would make the namespace public again after its
    owner made it private. Each write is a change of its own: the first is whole and
    superseded by the restriction, and a later public one reverses that restriction."""
    old = _ns_head()
    public = {**old, "visibility": "public"}
    fixed = "client-fixed-id"
    [opened] = _records(NS, old, public, T0 + timedelta(minutes=1), change_id=fixed)
    [closed] = _records(NS, public, old, T0 + timedelta(minutes=2), change_id=fixed)
    [reopened] = _records(NS, old, public, T0 + timedelta(minutes=3), change_id=fixed)
    _Store(monkeypatch, (NS, old))
    run = _run(_journal(ring, [opened, closed, *([reopened] if again else [])]))
    assert _reconciled(run) == 0
    listed = [(w.record_id, w.part, w.reverses, w.superseded_by) for w in run.report.widening]
    assert listed == [
        (opened["record_id"], "whole", "", closed["record_id"]),
        *([(reopened["record_id"], "whole", closed["record_id"], "")] if again else []),
    ]
    assert run.report.superseded == [opened["record_id"]]
    assert run.report.reversals == ([(reopened["record_id"], closed["record_id"])] if again else [])
    assert {w.change_id for w in run.report.widening} == {fixed}


@pytest.mark.parametrize("later", ["r-1", "r-2"])
def test_a_record_whose_body_names_no_write_is_a_change_of_its_own(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, later: str
) -> None:
    """A record whose body names no write (`write_id`) is a change of its own, whatever
    request id it shares: a later restriction of the same field supersedes it, never
    reads as its own restrictive part."""
    old = _ns_head()
    public = {**old, "visibility": "public"}
    [opened] = _records(NS, old, public, T0 + timedelta(minutes=1), change_id="r-1")
    [closed] = _records(NS, public, old, T0 + timedelta(minutes=2), change_id=later)
    _Store(monkeypatch, (NS, old))
    run = _run(_journal(ring, [_unnamed(opened), _unnamed(closed)]))
    assert _reconciled(run) == 0
    [listed] = run.report.widening
    assert (listed.part, listed.reverses, listed.superseded_by) == (
        "whole",
        "",
        closed["record_id"],
    )
    assert run.report.superseded == [opened["record_id"]]


def test_a_write_whose_records_name_no_write_reverses_its_own_restriction(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write's restrictive records precede its widening ones, so when they name no
    write its own restriction reads as the one its widening reverses, never as one that
    supersedes it: a bot whose ceiling lost one namespace and gained another has its gain
    listed whole."""
    account = {**SA_KEY, "namespaces": ["a", "s"], "version": _ns(T0 - timedelta(hours=1))}
    restricted, widened = _records(
        SA, account, {**account, "namespaces": ["a", "e"]}, T0 + timedelta(minutes=1)
    )
    _Store(monkeypatch, (SA, account))
    run = _run(_journal(ring, [_unnamed(restricted), _unnamed(widened)]))
    assert _reconciled(run) == 0
    [listed] = run.report.widening
    assert (listed.part, listed.reverses, listed.superseded_by) == (
        "whole",
        restricted["record_id"],
        "",
    )
    assert run.report.superseded == []


@pytest.mark.parametrize("apply", [True, False])
def test_a_legal_hold_written_back_before_the_replay_is_read_as_restored(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    """After a ClickHouse restore under the Postgres authority the run writes back each
    legal hold the record holds newer, once the widening rows were read. A release the
    write-back carries is held, in an apply and a dry run alike; one it does not is listed."""
    hold = {**HOLD_KEY, "state": "active", "targets": [], "version": _ns(T0 - timedelta(days=1))}
    other = {**hold, "hold_no": 8}
    at = T0 + timedelta(minutes=1)
    rows = [
        *_records(HOLDS, hold, {**hold, "state": "released"}, at),
        *_records(HOLDS, other, {**other, "state": "released"}, at),
    ]
    written_back = {**hold, "state": "released", "version": _ns(T0 + timedelta(minutes=10))}
    _Store(monkeypatch, (HOLDS, hold), (HOLDS, other))
    run = _run(_journal(ring, rows), apply=apply)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    asyncio.run(run.read_widening_heads("clickhouse", ch=None))
    ahead = {HOLDS: [written_back]}
    assert asyncio.run(run.replay("clickhouse", apply=apply, ch=None, ahead=ahead)) == 0
    assert [w.ids for w in run.report.widening] == [{"hold_no": "8"}]


def test_directory_changes_are_summed_for_a_re_provisioning(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = {"org": "acme", "group_id": "eng", "members": ["u0"], "deleted": False}
    rows = [
        *_records(GROUPS, eng, {**eng, "members": ["u0", "u1", "u2"]}, T0 + timedelta(minutes=1)),
        *_records(
            "loom.scim_users",
            {"org": "acme", "id": "u3", "active": False},
            {"org": "acme", "id": "u3", "active": True},
            T0 + timedelta(minutes=2),
        ),
    ]
    store = _Store(monkeypatch, (GROUPS, eng))
    run = _run(_journal(ring, rows))
    assert _reconciled(run) == 0
    assert [(s.org, s.groups, s.users) for s in run.report.scim] == [("acme", {"eng": 2}, 1)]
    assert [e["subject"]["ids"] for e in store.events] == [
        {"group_id": "eng", "members": "u1, u2"},
        {"id": "u3"},
    ]
    # The org admin re-provisions, not the person each change served.
    assert not any(e["subject"]["self_service"] for e in store.events)


def test_each_kind_of_lost_change_is_counted_and_filed_where_its_change_was(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the backup an org's documents quota was raised, a namespace's cost cap lowered,
    an admin consented to a bot for a group, a bot was enabled again and 50 people were
    granted a namespace. The lowered cap is made again; each widening change gets its event
    where its change was filed, and the report counts them by kind."""
    at = T0 + timedelta(minutes=1)
    before = _ns(T0 - timedelta(days=1))
    quota: dict[str, Any] = {"kind": "tenant.quota", "key": '["acme", "documents"]'}
    quota |= {"value": '{"limit": 50}', "deleted": 0, "version": before}
    capped = _ns_head(daily_cost_cap_usd=20.0)
    bot = {"name": "triage", "org": "acme", "active": False, "version": before}
    consent = {
        "org": "acme",
        "bot_id": "triage",
        "person_id": "",
        "consent_id": "c-1",
        "kind": "admin_group",
        "group_name": "support-team",
        "ns_roles": [("team", "viewer")],
        "revoked": False,
    }
    joins = [
        (None, {**GRANT_KEY, "subject": f"p{i}@example.com", "role": "viewer", "status": "active"})
        for i in range(50)
    ]
    rows = [
        *_records(OVERRIDES, quota, {**quota, "value": '{"limit": 500}'}, at),
        *_records(NS, capped, {**capped, "daily_cost_cap_usd": 5.0}, at),
        *_records("loom.delegation_consents", None, consent, at),
        *_records("loom.machine_identities", bot, {**bot, "active": True}, at),
        *_records(GRANTS, None, None, at, pairs=joins),
    ]
    store = _Store(monkeypatch, (OVERRIDES, quota), (NS, capped), ("loom.machine_identities", bot))
    run = _run(_journal(ring, rows))
    assert _reconciled(run) == 0
    assert [(r.kind, r.status) for r in run.report.restrictive] == [("namespaces", "applied")]
    assert store.rows[(NS, governance_replay.key_of(NS, NS_KEY))]["daily_cost_cap_usd"] == 5.0
    assert run.report.widening_by_kind == {
        "runtime_overrides": 1,
        "delegation_consents": 1,
        "machine_identities": 1,
        "namespace_grants": 50,
    }
    filed = {(e["subject"]["kind"], e["org"], e["namespace"]) for e in store.events}
    assert filed == {
        ("runtime_overrides", "acme", "-"),
        ("delegation_consents", "acme", "-"),
        ("machine_identities", "acme", "-"),
        ("namespace_grants", "acme", "team"),
    }
    assert len(store.events) == 53
    [raised] = [w for w in run.report.widening if w.kind == "runtime_overrides"]
    assert raised.label == REDO["tenant.quota"].label
    assert raised.ids == {"kind": "tenant.quota", "key": '["acme", "documents"]'}
    [group] = [w for w in run.report.widening if w.kind == "delegation_consents"]
    assert (group.label, group.self_service) == (REDO[GROUP_CONSENT].label, False)


def _audience(namespace: str, grants: list[str], *, source: str, generation: int) -> dict[str, Any]:
    """A repository's audience row as `code_repo_audience.new_row` writes it."""
    return {
        "org": "acme",
        "namespace": namespace,
        "audience_grants": grants,
        "source": source,
        "config_generation": generation,
        "config_digest": f"digest-{generation}" if source == "config" else "",
        "version": _ns(T0 - timedelta(days=1)),
    }


def test_a_governed_write_inside_the_configuration_scope_carries_its_generation() -> None:
    row = _audience("app", ["public"], source="config", generation=3)
    with governance_journal.configuration("config:code_repos", 3):
        _, [inside] = governance_journal._changes(AUDIENCE, [(None, row)], actor="", default=UNREAD)
    _, [outside] = governance_journal._changes(
        AUDIENCE, [(None, row)], actor="ada@example.com", default=UNREAD
    )
    assert (inside.actor, inside.config_generation) == ("config:code_repos", "3")
    assert (outside.actor, outside.config_generation) == ("ada@example.com", "")
    assert governance_journal._row(inside)["config_generation"] == "3"


def test_a_change_the_configuration_made_is_reported_as_made_again_with_no_event(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the backup an operator entry's audience grants gained `public` at configuration
    generation 3, and a maintainer opened another repository to a group. The restored rows
    hold neither. The configuration writes its change again at the next start, so the
    report lists it as re-applied from configuration and no event is written; the
    maintainer's change gets its event."""
    at = T0 + timedelta(minutes=1)
    app = _audience("app", ["group:eng"], source="config", generation=2)
    web = _audience("web", [], source="op", generation=0)
    with governance_journal.configuration("config:code_repos", 3):
        configured = _records(
            AUDIENCE, app, {**app, "audience_grants": ["group:eng", "public"]}, at
        )
    opened = _records(AUDIENCE, web, {**web, "audience_grants": ["group:ops"]}, at)
    store = _Store(monkeypatch, (AUDIENCE, app), (AUDIENCE, web))
    store.namespaces |= {("acme", "app"), ("acme", "web")}
    run = _run(_journal(ring, [*configured, *opened]))
    assert _reconciled(run) == 0
    [held] = run.report.configuration
    assert (held.record_id, held.kind, held.org, held.namespace, held.generation) == (
        configured[0]["record_id"],
        "code_repo_audience",
        "acme",
        "app",
        "3",
    )
    assert (held.fields, held.ids) == (["audience_grants"], {"audience_grants": "1 added"})
    assert [(e["org"], e["namespace"]) for e in store.events] == [("acme", "web")]
    assert [w.record_id for w in run.report.widening] == [opened[0]["record_id"]]
    text = restore_report.render_text(run.report)
    assert "widening changes the configuration makes again:" in text
    assert "re-applied from configuration at generation 3" in text


def test_a_widening_before_the_governance_replay_start_is_in_the_backup(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _ns_head()
    rows = _records(NS, old, {**old, "visibility": "public"}, T0 - timedelta(minutes=10))
    store = _Store(monkeypatch, (NS, old))
    run = _run(_journal(ring, rows))
    assert _reconciled(run) == 0
    assert run.widening == [] and store.events == []


def test_a_restored_outbox_row_of_a_widening_change_is_listed(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A drained outbox row whose change the table lacks gets its event, as a journal
    record does."""
    old = _ns_head()
    [row] = _records(NS, old, {**old, "visibility": "public"}, T0 + timedelta(minutes=1))
    outbox_lacks(monkeypatch, [row])
    _Store(monkeypatch, (NS, old))
    run = _run(_journal(ring, []), apply=False)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    assert asyncio.run(run.drain(apply=False, ch=None)) == 0
    asyncio.run(run.read_widening_heads("clickhouse", ch=None))
    assert asyncio.run(run.replay("clickhouse", apply=False, ch=None)) == 0
    assert [(w.record_id, w.seq) for w in run.report.widening] == [(row["record_id"], 0)]


def test_a_widening_change_the_outbox_holds_two_rows_of_is_listed_with_one_event(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when each outbox row is taken as a change of its own: a widening record whose
    id the ClickHouse outbox holds two rows of was listed twice, and an apply wrote its
    event twice under one request id. It is listed once, with one event."""
    old = _ns_head()
    [row] = _records(NS, old, {**old, "visibility": "public"}, T0 + timedelta(minutes=1))
    outbox_lacks(monkeypatch, [row, {**row, "committed_at": T0 + timedelta(minutes=2)}])
    store = _Store(monkeypatch, (NS, old))
    run = _run(_journal(ring, []))
    assert asyncio.run(run.prepare("clickhouse")) == 0
    assert asyncio.run(run.drain(apply=True, ch=None)) == 0
    assert run.report.drained == {"namespaces": 1}
    asyncio.run(run.read_widening_heads("clickhouse", ch=None))
    assert asyncio.run(run.replay("clickhouse", apply=True, ch=None)) == 0
    assert [(w.record_id, w.event) for w in run.report.widening] == [(row["record_id"], "written")]
    assert run.report.widening_by_kind == {"namespaces": 1}
    restore = journal_widening.restore_id("clickhouse", run.points)
    assert [e["request_id"] for e in store.events] == [f"{restore}:{row['record_id']}:0"]


@pytest.mark.parametrize(
    ("source", "named"), [("journal", "journal record"), ("outbox", "outbox row")]
)
def test_a_widening_record_of_a_kind_this_build_does_not_know_refuses(
    ring: AuditKeyRing,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: str,
    named: str,
) -> None:
    """Fails when a widening change this build cannot name is skipped: from the journal or
    from the outbox, it refuses the run (exit 2) before anything is appended, read or
    written."""
    row = {**outbox_row(T0 + timedelta(minutes=1), kind="ledger.entry"), "effect": "widening"}
    outbox_lacks(monkeypatch, [row])
    store = _Store(monkeypatch)
    st = _journal(ring, [row] if source == "journal" else [])
    run = _run(st)
    if source == "journal":
        assert asyncio.run(run.prepare("clickhouse")) == 2
        assert not run.replays
    else:
        assert asyncio.run(run.prepare("clickhouse")) == 0
        assert asyncio.run(run.drain(apply=True, ch=None)) == 2
        head = asyncio.run(st.head())
        assert head is not None and head.seq == 1  # the genesis alone
    assert f"{named} {row['record_id']} has kind ledger.entry, which this build does not know" in (
        capsys.readouterr().err
    )
    assert run.records == [] and run.widening == []
    assert store.log == [] and store.events == []


def test_the_restore_id_names_the_store_and_its_points() -> None:
    points = parse_points([T0.isoformat()])
    later = parse_points([(T0 + timedelta(minutes=1)).isoformat()])
    one = journal_widening.restore_id("clickhouse", points)
    assert one == journal_widening.restore_id("clickhouse", list(reversed(points)))
    assert len(one) == 16
    assert one != journal_widening.restore_id("clickhouse", later)
    assert one != journal_widening.restore_id("postgres", points)


def test_a_set_of_digests_is_counted_and_a_long_list_cut() -> None:
    let_back = {
        "key": {"org": "acme", "namespace": "team", "entry_id": "sx_1"},
        "fields": {"added_sha256": {"removed": ["a" * 64, "b" * 64]}},
    }
    assert journal_widening.ids("loom.speaker_suppressions", let_back, ("acme", "team")) == {
        "entry_id": "sx_1",
        "added_sha256": "2 removed",
    }
    # Values: the report counts them too.
    assert journal_widening.members("loom.speaker_suppressions", let_back) == {}
    people = [f"person-{i:03}@example.com" for i in range(100)]
    many = {"key": {"org": "acme", "group_id": "eng"}, "fields": {"members": {"added": people}}}
    shown = journal_widening.ids(GROUPS, many, ("acme", "-"))["members"]
    assert len(shown) < journal_widening.MEMBERS_SHOWN + 20
    assert re.search(r" and \d+ more$", shown)
    # The report names every member of a named set the event cut short, and none of one
    # the event names in full.
    assert journal_widening.members(GROUPS, many) == {"members": people}
    for named in (people[:2], ["a" * 400 + "@example.com"]):  # the first is always named
        few = {**many, "fields": {"members": {"added": named}}}
        assert journal_widening.ids(GROUPS, few, ("acme", "-"))["members"] == ", ".join(named)
        assert journal_widening.members(GROUPS, few) == {}


def test_an_event_counts_the_members_its_readers_may_not_see(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hold's targets are its admins' to read, a repository group's members are named
    only to whom `code.repos` lists them, and an org's admins, who read its events, may not
    read a restricted namespace: a hold narrowed, a group widened, and a service account's
    and a consent's namespaces widened after the backup each get an event that counts the
    members and names none."""
    at = T0 + timedelta(minutes=1)
    kept = ("document", "https://docs.example.com/plan", "src-1")
    taken = ("source", "acme-wiki", "src-2")
    hold = {**HOLD_KEY, "state": "active", "targets": [kept, taken]}
    group = {"org": "acme", "repo_group": "platform", "members": ["acme-api"], "is_deleted": False}
    account = {**SA_KEY, "namespaces": ["team"], "version": _ns(T0 - timedelta(hours=1))}
    consent = {
        "org": "acme",
        "bot_id": "triage",
        "person_id": "ada",
        "consent_id": "c-1",
        "kind": "person",
        "ns_roles": [("team", "viewer")],
        "revoked": False,
    }
    rows = [
        *_records(HOLDS, hold, {**hold, "targets": [kept]}, at),
        *_records(
            "loom.code_repo_groups", group, {**group, "members": ["acme-api", "acme-billing"]}, at
        ),
        *_records(SA, account, {**account, "namespaces": ["team", "vault-x"]}, at),
        *_records(
            "loom.delegation_consents",
            consent,
            {**consent, "ns_roles": [("team", "viewer"), ("vault-y", "viewer")]},
            at,
        ),
    ]
    store = _Store(monkeypatch)
    run = _run(_journal(ring, rows))
    assert _reconciled(run) == 0
    assert [(e["subject"]["ids"], e["org"], e["namespace"]) for e in store.events] == [
        ({"hold_no": "7", "targets": "1 removed"}, "acme", "team"),
        ({"repo_group": "platform", "members": "1 added"}, "acme", "-"),
        ({"name": "ci-bot", "namespaces": "1 added"}, "acme", "-"),
        (
            {"bot_id": "triage", "person_id": "ada", "consent_id": "c-1", "ns_roles": "1 added"},
            "acme",
            "-",
        ),
    ]
    subjects = json.dumps([e["subject"] for e in store.events])
    hidden = ("acme-wiki", "src-2", "acme-billing", "vault-x", "vault-y")
    assert [m for m in hidden if m in subjects] == []
    # The operator's report names them, for the operator to put back.
    assert [w.members for w in run.report.widening] == [
        {"targets": ['["source", "acme-wiki", "src-2"]']},
        {"members": ["acme-billing"]},
        {"namespaces": ["vault-x"]},
        {"ns_roles": ['["vault-y", "viewer"]']},
    ]
    # Each set an event names is a set a field rule reads, and none holds namespaces.
    assert {GOVERNED_FIELDS[f].kind for f in journal_widening._NAMED} == {"set_diff"}
    assert not {f for _, f in journal_widening._NAMED} & {"namespaces", "ns_roles"}


def test_the_label_settings_report_names_the_changes_an_admin_can_redo(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = "loom.namespace_label_settings"
    old = {
        "org": "acme",
        "namespace": "team",
        "default_label": ["vault", "staff"],
        "working_for": [],
    }
    new = {**old, "default_label": ["staff"], "working_for": ["triage"]}
    rows = _records(table, old, new, T0 + timedelta(minutes=1))
    store = _Store(monkeypatch, (table, old))
    run = _run(_journal(ring, rows))

    assert _reconciled(run) == 0
    [event] = store.events
    assert event["subject"]["ids"] == {"default_label": "1 removed", "working_for": "1 added"}
    subject = json.dumps(event["subject"])
    assert [m for m in ("vault", "triage") if m in subject] == []
    # The operator's report names them, for the operator to put back.
    [change] = run.report.widening
    assert change.members == {"default_label": ["vault"], "working_for": ["triage"]}
    assert "`namespace.register`" in change.redo and "`collection.settings_set`" in change.redo
    assert "Governance tab" in change.redo


def test_the_report_names_the_members_of_every_set_but_the_sets_of_values() -> None:
    """Fails when a field rule adds a set the report neither names nor holds back as
    values: name it here, or add it to `_VALUES` when its members are values."""
    sets = {f for f, rule in GOVERNED_FIELDS.items() if rule.kind == "set_diff"}
    assert journal_widening._VALUES <= sets
    assert sets - journal_widening._VALUES == {
        ("loom.namespaces", "released_aliases"),
        ("loom.namespace_label_settings", "default_label"),
        ("loom.namespace_label_settings", "working_for"),
        ("loom.namespace_grants", "field_classes"),
        ("loom.legal_holds", "targets"),
        ("loom.principal_groups", "members"),
        ("loom.knowledge_group_members", "members"),
        ("loom.scim_users", "subjects"),
        ("loom.service_accounts", "roles"),
        ("loom.service_accounts", "namespaces"),
        ("loom.service_accounts", "ns_roles"),
        ("loom.code_repo_audience", "audience_grants"),
        ("loom.code_repo_groups", "members"),
        ("loom.machine_identities", "ns_roles"),
        ("loom.machine_identities", "audience_groups"),
        ("loom.machine_identities", "companion_writer"),
        ("loom.delegation_consents", "ns_roles"),
        ("loom.delegation_consents", "audiences"),
    }


# -- coverage ---------------------------------------------------------------------------------


def test_a_field_journalled_after_its_groups_replay_start_leaves_a_window(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet_at = T0 + timedelta(minutes=30)
    body = {
        "since": 322,
        "fleet_at": journal_store.format_time(fleet_at),
        "fields": [["loom.delegation_consents", ""]],
        "paths": [],
    }
    st = _journal(ring, [])
    record = journal_store.control("coverage", journal_store.coverage_id(322), T0, body)
    asyncio.run(st.append([record]))
    run = _run(st)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    [window] = run.report.uncovered
    assert (window.start, window.end) == (T0 - MARGIN, fleet_at)
    assert "loom.delegation_consents.row" in window.what
    assert not run.report.recovery_target_met
    assert run.exit_code(0) == 3


@pytest.mark.parametrize(
    ("governance", "content"),
    [
        (T0, T0 - timedelta(minutes=20)),  # the content point first, as the schedules take them
        (T0 - timedelta(minutes=20), T0),
    ],
)
def test_a_moved_tables_window_starts_at_the_earlier_point_of_the_groups_holding_it(
    ring: AuditKeyRing, governance: datetime, content: datetime
) -> None:
    """The label settings are restored from the governance or the content path, by layouts
    the points do not name, so their window starts at the earlier of the two replay starts:
    not at either group's alone, nor at the memory group's, which holds none of them."""
    fleet_at = T0 + timedelta(minutes=30)
    body = {
        "since": 322,
        "fleet_at": journal_store.format_time(fleet_at),
        "fields": [["loom.namespace_label_settings", "default_label"]],
        "paths": [],
    }
    st = _journal(ring, [])
    record = journal_store.control("coverage", journal_store.coverage_id(322), T0, body)
    asyncio.run(st.append([record]))
    memory = T0 - timedelta(minutes=40)
    points = parse_points(
        [f"governance={governance.isoformat()}", f"memory={memory.isoformat()}"]
        + [f"content={content.isoformat()}"]
    )
    report = journal_replay.new_report("clickhouse", points, apply=True, store=st.kind)
    run = JournalRun(points, report, st)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    [window] = run.report.uncovered
    assert (window.start, window.end) == (min(governance, content) - MARGIN, fleet_at)
    assert "loom.namespace_label_settings.default_label" in window.what


def test_a_backup_from_before_the_journals_coverage_names_the_window(
    ring: AuditKeyRing,
) -> None:
    covered = "2026-03-01T09:58:00.000000Z"
    run = _run(_journal(ring, [], coverage_start=covered))
    assert asyncio.run(run.prepare("clickhouse")) == 0
    [window] = run.report.uncovered
    assert (window.start, window.end) == (T0 - MARGIN, journal_store.parse_time(covered))
    assert not run.report.recovery_target_met


@pytest.mark.parametrize("journal", ["none", "postgres"])
def test_a_restore_with_no_journal_or_of_the_postgres_that_holds_it_names_the_window(
    ring: AuditKeyRing, journal: str
) -> None:
    st = None
    if journal == "postgres":
        st = _journal(ring, [])
        st.kind = "postgres"
    run = _run(st)
    assert asyncio.run(run.prepare(journal if st else "clickhouse")) == 0
    [window] = run.report.uncovered
    assert (window.start, window.end) == (T0 - MARGIN, run.report.started_at)
    assert not run.report.recovery_target_met


SWITCH = T0 + timedelta(minutes=10)  # when the journal store was changed


def _coverage(since: int, fleet_at: datetime) -> journal_store.Pending:
    body = {
        "since": since,
        "fleet_at": journal_store.format_time(fleet_at),
        "fields": [["loom.delegation_consents", ""]],
        "paths": [],
    }
    return journal_store.control("coverage", journal_store.coverage_id(since), T0, body)


def _changed_store(
    ring: AuditKeyRing,
    monkeypatch: pytest.MonkeyPatch,
    before: Sequence[dict[str, Any]],
    after: Sequence[dict[str, Any]],
    *,
    previous: journal_store.StoreKind = "postgres",
    covered: str = COVERED,
    head: Mapping[str, Any] | None = None,
) -> tuple[journal_store.JournalStore, JournalPg | MemoryJournalStore]:
    """A journal moved at SWITCH from the `previous` store, holding `before` and covering
    from `covered`, to the other one, holding `after`, whose genesis names the previous
    store and its head (`head` in its place when given); and what serves the previous
    store's reads, which a test can take down. Each store recorded migration 322 when it
    started."""
    db = JournalPg()
    db.install(monkeypatch)
    bucket = MemoryJournalStore()
    pg_store = journal_store.PostgresStore()
    writer, st = (pg_store, bucket) if previous == "postgres" else (bucket, pg_store)
    first = genesis_pending(ring, store=previous, coverage_start=covered)
    asyncio.run(writer.append([first, _coverage(322, T0 - timedelta(days=1))]))
    asyncio.run(writer.append([journal_store.Pending.from_row(r) for r in before]))
    last = asyncio.run(writer.head())
    assert last is not None
    named = head or {
        "store": previous,
        "seq": last.seq,
        "record_hash": base64.b64encode(last.record_hash).decode(),
    }
    reader = (
        journal_store.PostgresStore(read_only=True)
        if previous == "postgres"
        else bucket.twin(read_only=True)
    )
    monkeypatch.setattr(journal_store, "open_store", lambda kind=None, **_: reader)
    switched = journal_store.format_time(SWITCH)
    genesis = genesis_pending(ring, store=st.kind, coverage_start=switched, previous_store=named)
    asyncio.run(st.append([genesis, _coverage(322, SWITCH)]))
    asyncio.run(st.append([journal_store.Pending.from_row(r) for r in after]))
    return st, db if isinstance(reader, journal_store.PostgresStore) else reader


SHOWN = {"postgres": "postgres journal", "bucket": journal_store.BucketStore.shown}


@pytest.mark.parametrize("previous", ["postgres", "bucket"])
def test_a_restore_to_before_a_change_of_store_reads_the_store_the_journal_followed(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, previous: journal_store.StoreKind
) -> None:
    """Fails when a restore to a point before the journal store changed reads only the
    store configured now: the changes journalled before the change would show as an
    uncovered window. The store the genesis names is read up to the head it names, its
    records made again or listed before the journal's own, a record the drainer took again
    into the new store after the change once, and a migration recorded in both stores from
    when the first one recorded it."""
    old = _ns_head()
    public = {**old, "visibility": "public"}
    shorter = {**public, "retention_days": 10}
    shortened = _records(NS, public, shorter, T0 + timedelta(minutes=2))
    before = [*_records(NS, old, public, T0 + timedelta(minutes=1)), *shortened]
    granted = {**GRANT_KEY, "role": "viewer", "status": "active"}
    after = [*shortened, *_records(GRANTS, None, granted, SWITCH + timedelta(minutes=1))]
    store = _Store(monkeypatch, (NS, old))
    st, _ = _changed_store(ring, monkeypatch, before, after, previous=previous)
    run = _run(st)
    assert _reconciled(run) == 0
    journal = run.report.journal
    assert (journal.previous_store, journal.coverage_start) == (previous, COVERED)
    assert run.report.uncovered == [] and run.report.recovery_target_met
    assert run.report.previous_chain is not None and run.report.previous_chain.ok
    assert run.report.previous_chain.store == SHOWN[previous]
    [replayed] = run.report.restrictive
    assert (replayed.kind, replayed.source, replayed.status) == (
        "namespaces",
        "previous journal",
        "applied",
    )
    assert [(w.kind, w.event) for w in run.report.widening] == [
        ("namespaces", "written"),
        ("namespace_grants", "written"),
    ]
    assert len(store.events) == 2
    assert f"previous store: {previous}" in restore_report.render_text(run.report)


@pytest.mark.parametrize("again_in", ["journal", "outbox"])
def test_the_evidence_of_the_store_the_journal_followed_is_read_once(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, again_in: str
) -> None:
    """The evidence records of the store the journal followed, which a build that named no
    store before its own wrote (its genesis names none), are read and counted, each kind
    in the report and its text, and the receipt opened from there. A checkpoint the
    drainer appended again to the new store is counted once, as is one the outbox still
    holds, which the new store has not taken yet. Fails on the outbox when its row is
    counted a second time and appended: the run read the checkpoint from that store."""
    at = T0 + timedelta(minutes=2)
    checkpoint = outbox_row(at, body={"window_start": 1, "note": ""}, kind="audit.checkpoint")
    receipt = outbox_row(at, body={"erasure_id": "e-9"}, kind="erasure.receipt")
    before = [
        checkpoint,
        outbox_row(at, body={"export_id": "x-1"}, kind="compliance.export"),
        outbox_row(at, body={"run_id": "r-1", "points": []}, kind="restore.reconciled"),
        receipt,
    ]
    outbox_lacks(monkeypatch, [checkpoint] if again_in == "outbox" else [])
    after = [checkpoint] if again_in == "journal" else []
    st, _ = _changed_store(ring, monkeypatch, before, after)
    run = _run(st)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    head = asyncio.run(st.head())
    assert asyncio.run(run.drain(apply=True, ch=None)) == 0
    assert run.report.drained == {} and asyncio.run(st.head()) == head
    assert run.report.evidence == {
        "audit.checkpoint": 1,
        "compliance.export": 1,
        "erasure.receipt": 1,
        "restore.reconciled": 1,
    }
    assert [(r.record_id, r.source) for r in run.records] == [
        (receipt["record_id"], "previous journal")
    ]
    lines = restore_report.render_text(run.report).splitlines()
    assert [line for line in lines if line.startswith("  evidence records read:")] == [
        "  evidence records read: audit.checkpoint 1",
        "  evidence records read: compliance.export 1",
        "  evidence records read: erasure.receipt 1",
        "  evidence records read: restore.reconciled 1",
    ]


@pytest.mark.parametrize("previous", ["postgres", "bucket"])
@pytest.mark.parametrize("fault", ["down", "short", "other"])
def test_a_store_the_journal_followed_that_does_not_answer_or_verify_stops_the_run(
    ring: AuditKeyRing,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fault: str,
    previous: journal_store.StoreKind,
) -> None:
    """Fails when a restore to a point before the change of store goes on without the
    changes the store the journal followed holds: one that does not answer refuses, naming
    it (exit 2); one whose chain ends before the head the genesis names, or holds another
    record there, fails verification (exit 4). Nothing was replayed."""
    old = _ns_head()
    before = _records(NS, old, {**old, "visibility": "public"}, T0 + timedelta(minutes=1))
    head = {"short": {"seq": 4}, "other": {"seq": 2}}.get(fault, {})
    named = {"store": previous, "record_hash": base64.b64encode(bytes(32)).decode(), **head}
    st, source = _changed_store(
        ring, monkeypatch, before, [], previous=previous, head=named if head else None
    )
    source.down = fault == "down"
    run = _run(st)
    code = asyncio.run(run.prepare("clickhouse"))
    assert f"({SHOWN[previous]})" in capsys.readouterr().err  # the store at fault, named
    assert run.records == [] and run.widening == [] and not run.replays
    assert not run.report.recovery_target_met
    if fault == "down":
        assert code == 2
        assert (
            "the governance journal store named as the journal's previous store was not "
            "read" in run.report.recovery_target_reasons
        )
        return
    chain = run.report.previous_chain
    assert code == 4 and chain is not None
    assert (chain.store, chain.reason) == (
        SHOWN[previous],
        "gap" if fault == "short" else "prev_hash",
    )
    assert run.report.chain is not None and run.report.chain.ok


@pytest.mark.parametrize(
    "named",
    [
        {"store": "postgres", "seq": 2},  # no head hash
        {"store": "postgres", "seq": 2, "record_hash": "YWJj"},  # a hash of 3 bytes
        {"store": "postgres", "seq": 2, "record_hash": "not base64"},
        {"store": "tape", "seq": 2, "record_hash": base64.b64encode(bytes(32)).decode()},
    ],
)
def test_a_previous_store_named_in_a_form_this_build_does_not_read_refuses_the_run(
    ring: AuditKeyRing,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    named: dict[str, Any],
) -> None:
    """Fails when a genesis whose previous store names no SHA-256 head hash reads as a
    chain fault (exit 4): the form is one this build does not read (exit 2), and no store
    is opened."""
    st, _ = _changed_store(ring, monkeypatch, [], [], head=named)
    monkeypatch.setattr(journal_store, "open_store", lambda kind=None, **_: pytest.fail(kind))
    run = _run(st)
    assert asyncio.run(run.prepare("clickhouse")) == 2
    assert journal_replay.PREVIOUS_UNREAD in capsys.readouterr().err
    assert run.report.previous_chain is None and not run.replays


@pytest.mark.parametrize(
    ("case", "previous"),
    [
        ("before its coverage", "postgres"),
        ("before its coverage", "bucket"),
        ("restored", "postgres"),
    ],
)
def test_a_restore_the_store_the_journal_followed_does_not_cover_names_the_window(
    ring: AuditKeyRing,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    previous: journal_store.StoreKind,
) -> None:
    """A backup from before the coverage start of the store the journal followed leaves
    the window up to that start; one of the Postgres that holds that store's journal took
    the journal back too, and leaves the window up to the change of store."""
    covered = journal_store.format_time(T0 + timedelta(minutes=1))
    st, _ = _changed_store(
        ring,
        monkeypatch,
        [],
        [],
        previous=previous,
        covered=covered if case != "restored" else COVERED,
    )
    run = _run(st)
    assert asyncio.run(run.prepare("postgres" if case == "restored" else "clickhouse")) == 0
    window = run.report.uncovered[0]
    assert not run.report.recovery_target_met
    if case == "restored":
        assert (window.start, window.end) == (T0 - MARGIN, SWITCH)
        assert journal_replay.PREVIOUS_RESTORED in window.what
        assert run.report.journal.previous_store == ""
        return
    assert len(run.report.uncovered) == 1
    assert (window.start, window.end) == (T0 - MARGIN, T0 + timedelta(minutes=1))
    assert run.report.journal.previous_store == previous


def test_the_report_says_changes_after_the_journals_last_record_are_not_in_it(
    ring: AuditKeyRing,
) -> None:
    run = _run(_journal(ring, []))
    assert asyncio.run(run.prepare("clickhouse")) == 0
    assert "changes committed after 1970-01-01T00:00:00+00:00 are not in the journal" in (
        restore_report.render_text(run.report)
    )


# -- redo ---------------------------------------------------------------------------------------


def test_every_kind_of_widening_change_has_its_redo() -> None:
    widens = {
        table.removeprefix("loom.")
        for (table, _), rule in GOVERNED_FIELDS.items()
        if rule.kind != "any_restrictive" and table != "loom.runtime_overrides"
    }
    assert set(REDO) == widens | set(OVERRIDE_LIMITS) | {"setting", GROUP_CONSENT}
    for kind, redo in REDO.items():
        assert redo.label and redo.how, kind
        assert len(redo.label) <= 120 and len(redo.control) <= 120 and len(redo.how) <= 300, kind


def test_each_redo_names_the_ops_its_rules_name() -> None:
    """An event's redo and the journalled-fields table name the same ops for a change."""
    named: dict[str, set[str]] = defaultdict(set)
    for (table, _), rule in GOVERNED_FIELDS.items():
        kind = table.removeprefix("loom.")
        if table != "loom.runtime_overrides" and rule.redo:
            named[kind].add(rule.redo)
        for value, op in rule.redo_by_value.items():
            named[f"{kind}.{value}" if f"{kind}.{value}" in REDO else kind].add(op)
    for kind, (_, rule) in OVERRIDE_LIMITS.items():
        named[kind].add(rule.redo)
    named["tenant.quota"] |= {rule.redo for rule in QUOTA_UNIT_RULES.values()}
    named["setting"] |= {rule.redo for rule in GOVERNED_SETTINGS.values()}
    missing = sorted(
        f"{kind}: {op}"
        for kind, ops in named.items()
        for op in ops
        if f"`{op}`" not in REDO[kind].how
    )
    assert not missing, f"REDO does not name the op its rule names: {missing}"


def _page_views() -> dict[str, str]:
    """Each sidebar page by its label, with the source of the view it opens."""
    src = ROOT / "frontend/src"
    sidebar = (src / "layout/Sidebar.tsx").read_text(encoding="utf-8")
    registry = (src / "views/registry.ts").read_text(encoding="utf-8")
    loaders = dict(re.findall(r'"?([\w:-]+)"?: \(\) => import\("\./([^"]+)"\)', registry))
    return {
        label: (src / f"views/{loaders[view]}.tsx").read_text(encoding="utf-8")
        for view, label in re.findall(r'id: "([^"]+)",[^{}]*?label: "([^"]+)"', sidebar)
        if view in loaders
    }


def test_each_redo_control_is_a_page_and_one_of_its_tabs() -> None:
    views = _page_views()
    assert {"Settings", "Repositories", "Holds and erasures"} <= set(views)
    for kind, redo in REDO.items():
        if redo.control == NO_CONTROL:
            continue
        page, *tab = redo.control.split(" → ")
        assert page in views, f"{kind}: {page!r} is no page of the sidebar"
        for name in tab:
            # A tab trigger's text, or a tab's label in the view's map of its tabs.
            shown = rf'>\s*{re.escape(name)}\s*</TabTrigger>|\w+: "{re.escape(name)}"'
            assert re.search(shown, views[page]), f"{kind}: {page!r} has no tab {name!r}"


# -- the last restore ------------------------------------------------------------------------


class _Config:
    """The last restore's rows by name, and the governance backups completed after one."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **rows: dict[str, Any] | None) -> None:
        self.rows = {restore_state.row_name(store): row for store, row in rows.items()}
        self.later: datetime | None = None
        self.asked: list[datetime] = []
        monkeypatch.setattr(restore_state, "get_client", lambda: object())
        monkeypatch.setattr(deployment_config, "read_named", self.read)
        monkeypatch.setattr(backup_points, "first_completed", self.first)

    async def read(self, ch: Any, name: str) -> dict[str, Any] | None:
        return self.rows.get(name)

    async def first(self, group: str, *, after: datetime, ch: Any) -> datetime | None:
        assert group == "governance" and after.tzinfo is None
        self.asked.append(after)
        return self.later


def _missed(restored: str, at: datetime, *reasons: str) -> dict[str, Any]:
    return {
        "at": at.isoformat(),
        "restored": restored,
        "recovery_target_met": False,
        "reasons": list(reasons),
    }


def test_a_restore_that_missed_its_target_warns_until_a_later_governance_backup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _missed("clickhouse", T0, "no governance journal store", "another")
    config = _Config(monkeypatch, clickhouse=row)
    found = asyncio.run(restore_state.check())
    assert not found.ok
    assert found.reason == (
        f"recovery target not met for the restore of clickhouse at {T0.isoformat()}: "
        "no governance journal store"
    )
    assert config.asked == [T0.replace(tzinfo=None)]
    config.later = (T0 + timedelta(hours=1)).replace(tzinfo=None)
    assert asyncio.run(restore_state.check()).ok
    for quiet in (None, {**row, "recovery_target_met": True}):
        config.rows = {restore_state.row_name("clickhouse"): quiet}
        assert asyncio.run(restore_state.check()).ok


def test_a_restore_of_both_stores_keeps_the_miss_of_the_store_reconciled_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restore of both stores is reconciled one store at a time: the second run, which
    met its target, leaves the first one's miss warning."""
    ch_row = _missed("clickhouse", T0, "re-issue the records listed")
    pg_row = {**_missed("postgres", T0 + timedelta(minutes=5)), "recovery_target_met": True}
    _Config(monkeypatch, clickhouse=ch_row, postgres=pg_row)
    found = asyncio.run(restore_state.check())
    assert found.reason == restore_state.warning(ch_row, T0)
    assert "restore of clickhouse" in found.reason


def test_a_missed_restore_whose_time_is_unreadable_never_reads_as_met(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A time `record` did not write fails the check as the boot registers it, reported and
    never required, rather than reading as a restore that met its target."""
    from server import boot
    from server.core import readiness
    from server.settings import settings

    row = {**_missed("clickhouse", T0, "no genesis"), "at": "not a time"}
    _Config(monkeypatch, clickhouse=row)
    monkeypatch.setattr(readiness, "_CHECKS", {})
    monkeypatch.setattr(settings, "ready_requires_mirrors", False)
    boot.register_readiness_checks(object())
    entry = readiness._CHECKS[restore_state.CHECK]
    found = asyncio.run(readiness._run(entry))
    assert (found.ok, found.reason, entry.required) == (False, "ValueError", False)
    with pytest.raises(ValueError):
        restore_state.verdict({"clickhouse": row}, {})


def test_the_last_restore_is_written_as_the_row_of_its_store() -> None:
    class Ch:
        rows: list[dict[str, Any]] = []

        async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
            assert table == "loom.deployment_config"
            self.rows += rows

    ch = Ch()
    for restored in ("clickhouse", "postgres"):
        asyncio.run(
            restore_state.record(
                ch,
                at=T0,
                restored=restored,
                points={"governance": T0 - timedelta(hours=1)},
                met=False,
                reasons=[f"reason {i}" for i in range(12)],
            )
        )
    first, second = ch.rows
    assert (first["name"], second["name"]) == ("last_restore:clickhouse", "last_restore:postgres")
    value = json.loads(first["value"])
    assert first["published_by"] == "loom-reconcile" and value["restored"] == "clickhouse"
    assert value["points"] == {"governance": (T0 - timedelta(hours=1)).isoformat()}
    assert (value["recovery_target_met"], len(value["reasons"])) == (False, 10)


def _recorded(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    recorded: list[dict[str, Any]] = []

    async def record(ch: Any, **kw: Any) -> None:
        recorded.append(kw)

    monkeypatch.setattr(restore_state, "record", record)
    return recorded


def test_only_an_applied_run_past_its_refusals_is_recorded_as_the_last_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused run restored nothing, so no readiness check may warn about it; an applied
    run past the refusals is recorded however it ends, and a dry run never."""
    from server.cli import restore as cli_restore

    recorded = _recorded(monkeypatch)
    future = parse_points([(datetime.now(UTC) + timedelta(hours=1)).isoformat()])
    report = journal_replay.new_report("clickhouse", future, apply=True, store="")
    refused = JournalRun(future, report, None)
    code = asyncio.run(
        cli_restore.reconcile(
            "clickhouse", future[0].point, apply=True, ch=None, steps=[], journal=refused
        )
    )
    assert (code, recorded) == (2, [])

    async def passed(*a: Any, **kw: Any) -> str:
        return ""

    async def failed_step(*a: Any, **kw: Any) -> int:
        return 1

    monkeypatch.setattr(cli_restore, "_refusal", passed)
    monkeypatch.setattr(cli_restore, "_reconciled", failed_step)
    for apply in (False, True):
        run = _run(None, apply=apply)
        code = asyncio.run(
            cli_restore.reconcile("clickhouse", T0, apply=apply, ch=None, steps=[], journal=run)
        )
        assert code == 1
    [row] = recorded
    assert (row["met"], row["reasons"]) == (False, [cli_restore._UNMET[1]])


def test_an_applied_run_with_no_journal_store_is_recorded_and_still_exits_3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse

    from server.cli import restore as cli_restore

    recorded = _recorded(monkeypatch)
    connected: list[bool] = []

    def run_connected(go: Any, *, org_free: Any) -> Any:
        connected.append(True)
        return asyncio.run(go(None))

    monkeypatch.setattr(journal_store, "configured", lambda: "")
    monkeypatch.setattr(cli_restore, "run_connected", run_connected)
    for dry_run in (True, False):
        args = argparse.Namespace(
            restored="clickhouse",
            point=[T0.isoformat()],
            dry_run=dry_run,
            allow_live=False,
            json=False,
            report=None,
            journal_read_only=False,
        )
        assert cli_restore._cmd_reconcile(args) == 3
    assert connected == [True]
    [row] = recorded
    assert row["met"] is False and row["reasons"]


def test_the_doctor_line_reads_the_last_restore_as_readiness_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from server.cli import doctor

    # A restore time with an offset: the doctor sends it as UTC text, for a parameter that
    # names UTC, since its HTTP read has no session time zone.
    row = {**_missed("postgres", T0, "no genesis"), "at": "2026-03-01T12:00:00+02:00"}
    stored: dict[str, dict[str, Any]] = {"last_restore:postgres": {"value": json.dumps(row)}}
    later: list[dict[str, Any]] = [{"n": 0, "p": None}]
    asked: list[dict[str, Any]] = []
    statements: list[str] = []

    def query(_settings: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        asked.append(params)
        if "deployment_config" in sql:
            return [stored[params["name"]]] if params["name"] in stored else []
        statements.append(sql)
        return later

    monkeypatch.setattr(doctor, "_doctor_ch_query", query)
    line = doctor._doctor_last_restore_check(SimpleNamespace())
    assert line == ("last_restore", doctor.WARN, restore_state.warning(row, T0))
    assert asked == [
        {"name": "last_restore:clickhouse"},
        {"name": "last_restore:postgres"},
        {"g": "governance", "after": "2026-03-01 10:00:00.000"},
    ]
    [statement] = statements
    assert "{after:DateTime64(3, 'UTC')}" in statement
    later[0]["n"] = 1
    status, detail = doctor._doctor_last_restore_check(SimpleNamespace())[1:]
    assert status == doctor.PASS and "after the restore of postgres" in detail
    # A missed restore whose time does not parse never reads as one that met its target.
    stored["last_restore:postgres"] = {"value": json.dumps({**row, "at": "not a time"})}
    name, status, detail = doctor._doctor_last_restore_check(SimpleNamespace())
    assert (name, status) == ("last_restore", doctor.WARN)
    assert detail.startswith("could not read the last restore: ")
    stored.clear()
    assert doctor._doctor_last_restore_check(SimpleNamespace()) == (
        "last_restore",
        doctor.PASS,
        "no restore recorded",
    )
    assert "last_restore" in [n for n, _, _ in doctor._doctor_ch_read_checks(None)]
