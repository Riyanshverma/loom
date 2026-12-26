"""`loom reconcile`'s governance journal side (`server/cli/journal_replay.py`) and the
version a governed write's record plans (`server/core/governance_replay.py`): the points
and replay starts, the journal verified and opened before anything is applied, the
outbox drained, each restrictive record made again or listed for the operator, and the
report it writes."""

from __future__ import annotations

import asyncio
import json
import re
import stat
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import AsyncMock

import pytest

from server.cli import journal_replay, restore_report
from server.cli.journal_replay import JournalRun, parse_points
from server.core import governance_journal, governance_replay, pg
from server.core import governance_journal_store as journal_store
from server.core.backup_groups import GROUPS, group_of
from server.core.governance_fields import (
    GOVERNANCE_TABLES,
    GOVERNED_FIELDS,
    TABLE_KEYS,
    classify,
    record_key,
)
from server.core.governance_replay import (
    HELD_NEWER,
    HELD_NO_ROW,
    HELD_PRESENT,
    HELD_SAME,
    plan,
    version_at,
    written_at,
)
from tests.fixtures.governance import (
    AuditKeyRing,
    Clock,
    JournalPg,
    MemoryJournalStore,
    genesis_pending,
    journal_env,
    outbox_lacks,
    outbox_row,
)
from tests.unit.schema_ddl import ddl, pg_column_lines, tables

# Every governance table whose row records carry the row.
CARRIED = sorted(
    t for (t, name), rule in GOVERNED_FIELDS.items() if name == "" and rule.carries_row
)

T0 = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
MARGIN = timedelta(minutes=5)

SA = "loom.service_accounts"
SA_KEY = {"org": "acme", "name": "ci-bot"}
SA_TYPES = {
    "org": "String",
    "name": "String",
    "namespaces": "Array(String)",
    "expires_at": "Nullable(DateTime)",
    "revoked_at": "Nullable(DateTime)",
    "version": "UInt64",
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


# -- points ------------------------------------------------------------------------------


def test_one_bare_point_stands_for_every_group() -> None:
    points = parse_points(["2026-03-01T10:00:00"])
    assert [(p.group, p.point, p.assumed) for p in points] == [(g, T0, False) for g in GROUPS]


def test_a_group_not_named_takes_the_earliest_named_point() -> None:
    points = parse_points(["governance=2026-03-01T11:00:00+01:00", "memory=2026-03-01T09:00Z"])
    named = {p.group: (p.point, p.assumed) for p in points}
    assert named == {
        "governance": (T0, False),
        "memory": (T0 - timedelta(hours=1), False),
        "content": (T0 - timedelta(hours=1), True),
    }


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (["2026-03-01T10:00:00", "2026-03-01T11:00:00"], "give one bare time"),
        (["2026-03-01T10:00:00", "memory=2026-03-01T10:00:00"], "give one bare time"),
        (["memory=2026-03-01T10:00:00", "memory=2026-03-01T11:00:00"], "memory is given twice"),
        (["archive=2026-03-01T10:00:00"], "'archive' is not a table group"),
        (["yesterday"], "'yesterday' is not an ISO 8601 time"),
    ],
)
def test_points_that_name_no_one_time_per_group_are_refused(raw: list[str], message: str) -> None:
    with pytest.raises(ValueError, match=re.escape(message)):
        parse_points(raw)


def test_a_record_replays_from_its_groups_start_and_an_erasure_from_the_earliest() -> None:
    points = parse_points(
        [
            "governance=2026-03-01T10:00:00Z",
            "memory=2026-03-01T09:00:00Z",
            "content=2026-03-01T08:00:00Z",
        ]
    )
    at = {p.group: p.point for p in points}
    assert journal_replay.cutoff("service_accounts", points) == at[group_of(SA)] - MARGIN
    # A removal that changes two groups starts at the earlier of theirs.
    groups = journal_replay.groups_of("memory.delete")
    assert len(groups) > 1
    assert journal_replay.cutoff("memory.delete", points) == min(at[g] for g in groups) - MARGIN
    assert journal_replay.groups_of("erasure.request") == ()
    assert journal_replay.cutoff("erasure.request", points) == at["content"] - MARGIN
    # A table that joined the governance group: a restore of a backup taken before the
    # move took it from the content path, whose point is older, so its records replay
    # from there.
    labels = "namespace_label_settings"
    assert journal_replay.groups_of(labels) == ("governance", "content")
    assert journal_replay.cutoff(labels, points) == at["content"] - MARGIN


# -- the registries ------------------------------------------------------------------------


def test_every_kind_a_build_records_is_a_field_a_removal_a_control_or_evidence() -> None:
    for table in GOVERNANCE_TABLES:
        assert journal_replay.family(table.removeprefix("loom.")) == "field", table
        assert group_of(table) in GROUPS
    recording = {k for k, rule in governance_journal.REMOVAL_PATHS.items() if rule.kind == k}
    for kind in recording:
        assert journal_replay.family(kind) == "removal", kind
        assert set(journal_replay.groups_of(kind)) <= set(GROUPS)
    assert set(journal_replay._REPLAYS) <= recording
    assert {journal_replay.family(k) for k in journal_store.CONTROL_KINDS} == {"control"}
    evidence = governance_journal.EVIDENCE_KINDS
    assert {journal_replay.family(k) for k in evidence} == {"evidence"}
    assert not evidence & set(journal_replay._REPLAYS)
    assert journal_replay.family("ledger.entry") is None


_ENGINE = re.compile(r"ENGINE = \w*ReplacingMergeTree\((\w+)")


def test_each_governance_table_is_versioned_by_the_column_the_replay_writes() -> None:
    checked = 0
    for table in sorted(GOVERNANCE_TABLES):
        name = table.removeprefix("loom.")
        if name not in tables():
            continue
        if m := _ENGINE.search(ddl(name)):
            assert governance_replay.version_column(table) == m[1], table
            checked += 1
    assert checked > 10
    assert set(governance_replay.VERSION_COLUMNS) <= GOVERNANCE_TABLES


def test_a_row_a_record_carries_is_written_at_a_version_its_table_counts() -> None:
    """A created row's version has no restored row to show its unit: each table whose row
    records carry the row counts a UInt64 version in nanoseconds, as the replay writes it;
    and no Postgres head carries rows, since its update writes no new row."""
    assert CARRIED
    for table in CARRIED:
        column = governance_replay.version_column(table)
        assert re.search(rf"\n\s+`?{column}`? UInt64", ddl(table.removeprefix("loom."))), table
        assert table not in governance_journal.PG_GOVERNANCE_TABLES


# -- versions ------------------------------------------------------------------------------


def test_a_version_is_read_and_written_in_its_heads_unit() -> None:
    before = T0 - timedelta(hours=1)
    assert written_at(_ns(T0)) == T0
    assert written_at(int(T0.timestamp()) * 1000) == T0
    assert written_at(int(T0.timestamp())) == T0
    assert written_at(7) is None  # a counter: no time
    assert version_at(_ns(before), T0, "UInt64") == _ns(T0)
    assert version_at(int(before.timestamp()) * 1000, T0, "UInt64") == int(T0.timestamp()) * 1000
    assert version_at(7, T0, "UInt64") == 8
    # A whole-second column rounds up; above a head at or after the time, one step above it.
    naive = datetime(2026, 3, 1, 9, 0)
    assert version_at(naive, T0 + timedelta(milliseconds=500), "DateTime") == datetime(
        2026, 3, 1, 10, 0, 1
    )
    ahead = datetime(2026, 3, 1, 10, 0, 30)
    assert version_at(ahead, T0, "DateTime") == datetime(2026, 3, 1, 10, 0, 31)
    assert version_at(_ns(T0 + timedelta(minutes=1)), T0, "UInt64") == _ns(T0) + 60 * 10**9 + 1


def test_a_created_rows_version_is_drawn_in_its_columns_type() -> None:
    at = T0 + timedelta(milliseconds=500)
    assert governance_replay.new_version(at, "UInt64") == _ns(T0) + 5 * 10**8
    assert governance_replay.new_version(at, "DateTime") == T0 + timedelta(seconds=1)
    assert governance_replay.new_version(at, "DateTime64(3)") == at


# -- planning ------------------------------------------------------------------------------


def _sa_head(**over: Any) -> dict[str, Any]:
    head = {
        **SA_KEY,
        "namespaces": ["team", "ops"],
        "expires_at": None,
        "revoked_at": None,
        "version": _ns(T0 - timedelta(hours=1)),
    }
    return {**head, **over}


def _sa(head: Mapping[str, Any] | None, **fields: Any) -> governance_replay.Planned:
    return plan(SA, {"key": SA_KEY, "fields": fields}, head, at=T0, types=SA_TYPES)


def test_a_revocation_is_written_over_a_row_restored_from_before_it() -> None:
    planned = _sa(_sa_head(), revoked_at={"set": True})
    assert (planned.outcome, planned.detail) == ("apply", "")
    assert planned.row is not None
    assert planned.row["revoked_at"] == T0
    assert planned.row["version"] == _ns(T0)
    assert planned.row["namespaces"] == ["team", "ops"]


def test_a_row_written_at_or_after_the_change_is_never_written_over() -> None:
    """A reversal inside the backup is a later change: the replay must not undo it."""
    newer = _sa(_sa_head(version=_ns(T0 + timedelta(seconds=1))), revoked_at={"set": True})
    assert (newer.outcome, newer.detail) == ("held", HELD_NEWER)
    revoked = _sa_head(revoked_at=T0 - timedelta(days=1))
    assert _sa(revoked, revoked_at={"set": True}).detail == HELD_SAME
    assert _sa(None, revoked_at={"set": True}).detail == HELD_NO_ROW


def test_a_removed_member_is_taken_out_and_a_digest_is_for_the_operator() -> None:
    planned = _sa(_sa_head(), namespaces={"removed": ["ops"]})
    assert planned.row is not None and planned.row["namespaces"] == ["team"]
    expiry = _sa(_sa_head(), expires_at={"old": None, "new": "2026-03-02T00:00:00Z"})
    assert expiry.row is not None and expiry.row["expires_at"] == datetime(2026, 3, 2, tzinfo=UTC)
    digest = _sa(_sa_head(), expires_at={"new_sha256": "a" * 64, "new_length": 900})
    assert (digest.outcome, digest.detail) == (
        "re-issue",
        "the record holds the value by its digest",
    )


def test_a_field_inside_a_json_column_is_set_at_its_path() -> None:
    table = "loom.knowledge_sources"
    key = {name: "x" for name in TABLE_KEYS[table].names}
    stored = '{"worker_assignment": {"paused": false, "lane": "a"}}'
    head = {**key, "config_json": stored, "version": _ns(T0 - timedelta(hours=1))}
    types = {"config_json": "String", "version": "UInt64"}
    entry = {"key": key, "fields": {"paused": {"old": False, "new": True}}}
    planned = plan(table, entry, head, at=T0, types=types)
    assert planned.row is not None
    assert json.loads(planned.row["config_json"]) == {
        "worker_assignment": {"paused": True, "lane": "a"}
    }
    paused = {**head, "config_json": '{"worker_assignment":{"lane":"a","paused":true}}'}
    assert plan(table, entry, paused, at=T0, types=types).detail == HELD_SAME


def test_a_lowered_override_the_restore_lacks_or_holds_cleared_is_for_the_operator() -> None:
    """A first override below the default records a restrictive value; a restore without
    its row serves the wider default, as one holding it cleared does. An override restored
    above the limit takes it."""
    table = "loom.runtime_overrides"
    override = {"kind": "tenant.quota", "key": '["acme"]', "value": '{"limit": 50}'}
    created = classify(table, None, {**override, "deleted": 0}, default={"limit": 100})
    entry = {"key": record_key(table, override), "fields": created.restrictive}
    types = {"value": "String", "deleted": "UInt8", "version": "UInt64"}
    missing = plan(table, entry, None, at=T0, types=types)
    assert (missing.outcome, missing.detail) == ("re-issue", governance_replay.NO_OVERRIDE)
    before = {**override, "version": _ns(T0 - timedelta(hours=1))}
    cleared = plan(table, entry, {**before, "deleted": 1}, at=T0, types=types)
    assert (cleared.outcome, cleared.detail) == ("re-issue", "the restored override is cleared")
    wider = plan(
        table, entry, {**before, "value": '{"limit": 500}', "deleted": 0}, at=T0, types=types
    )
    assert wider.row is not None and json.loads(wider.row["value"]) == {"limit": 50}


SS = "loom.speaker_suppressions"
SS_KEY = {"org": "acme", "namespace": "team", "entry_id": "e-1"}
SS_TYPES = {
    "org": "String",
    "namespace": "String",
    "entry_id": "String",
    "user_id": "String",
    "state": "LowCardinality(String)",
    "added_sha256": "Array(String)",
    "version": "UInt64",
}


def test_a_row_a_record_carries_is_created_again_and_one_it_names_alone_is_not() -> None:
    created = {"set": True, "row": {"user_id": "u-9", "added_sha256": ["3" * 64]}}
    entry = {"key": SS_KEY, "fields": {"row": created}}
    planned = plan(SS, entry, None, at=T0, types=SS_TYPES)
    assert planned.outcome == "apply"
    assert planned.row == {
        **SS_KEY,
        "user_id": "u-9",
        "added_sha256": ["3" * 64],
        "state": "active",
        "version": _ns(T0),
    }
    assert plan(SS, entry, {**SS_KEY}, at=T0, types=SS_TYPES).detail == HELD_PRESENT
    bare = {"key": SS_KEY, "fields": {"row": {"set": True}}}
    assert plan(SS, bare, None, at=T0, types=SS_TYPES).outcome == "re-issue"
    # A value carried by its digest is never written as the column's value, whatever
    # the column's type.
    for column in ("user_id", "added_sha256", "counts"):
        digested = {"set": True, "row": {column: {"sha256": "a" * 64, "length": 4000}}}
        refused = plan(
            SS,
            {"key": SS_KEY, "fields": {"row": digested}},
            None,
            at=T0,
            types={**SS_TYPES, "counts": "Map(String, UInt64)"},
        )
        assert (refused.outcome, refused.detail) == (
            "re-issue",
            "the row record holds a column by its digest",
        ), column
    deleted = {"key": SS_KEY, "fields": {"row": {"set": False}}}
    old = {**SS_KEY, "version": _ns(T0 - timedelta(hours=1))}
    assert plan(SS, deleted, old, at=T0, types=SS_TYPES).outcome == "re-issue"


# -- the journal ---------------------------------------------------------------------------


def _revoke(at: datetime) -> dict[str, Any]:
    body = {"rows": [{"key": SA_KEY, "fields": {"revoked_at": {"set": True}}}]}
    return outbox_row(at, body=body, kind="service_accounts")


# The journal's coverage start, before every replay start of these cases.
COVERED = "2026-03-01T09:00:00.000000Z"


def _journal(
    ring: AuditKeyRing, rows: Sequence[dict[str, Any]], *, coverage_start: str = COVERED
) -> MemoryJournalStore:
    st = MemoryJournalStore()
    asyncio.run(st.append([genesis_pending(ring, coverage_start=coverage_start)]))
    if rows:
        asyncio.run(st.append([journal_store.Pending.from_row(r) for r in rows]))
    return st


def _run(
    st: journal_store.JournalStore | None, *, read_only: bool = False, apply: bool = True
) -> JournalRun:
    points = parse_points([T0.isoformat()])
    kind = st.kind if st is not None else ""
    report = journal_replay.new_report("clickhouse", points, apply=apply, store=kind)
    return JournalRun(points, report, st, read_only=read_only)


def _replayed(run: JournalRun, *, apply: bool = True) -> list[tuple[str, str]]:
    """The run prepared and replayed: each record's kind and status."""
    assert asyncio.run(run.prepare("clickhouse")) == 0
    assert asyncio.run(run.replay("clickhouse", apply=apply, ch=None)) == 0
    return [(r.kind, r.status) for r in run.report.restrictive]


class _Heads:
    """The restored service account rows of each org, the keys read, and the versions
    written over them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *heads: dict[str, Any]) -> None:
        self.heads_by_key = {governance_replay.key_of(SA, h): h for h in heads}
        self.read: list[dict[str, Any]] = []
        self.written: list[dict[str, Any]] = []
        monkeypatch.setattr(governance_replay, "column_types", self.column_types)
        monkeypatch.setattr(governance_replay, "heads", self.heads)
        monkeypatch.setattr(governance_replay, "write", self.write)

    async def column_types(self, table: str, *, ch: Any) -> dict[str, str]:
        return SA_TYPES

    async def heads(self, table: str, keys: Any, *, ch: Any) -> dict[tuple[Any, ...], Any]:
        self.read += keys
        found = (self.heads_by_key.get(governance_replay.key_of(table, k)) for k in keys)
        return {governance_replay.key_of(table, h): h for h in found if h is not None}

    async def write(self, table: str, rows: list[dict[str, Any]], *, ch: Any) -> None:
        self.written += rows


def test_each_restrictive_record_from_the_replay_start_is_made_again_or_listed(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _journal(
        ring,
        [
            _revoke(T0 - timedelta(hours=1)),  # before the replay start: in the backup
            _revoke(T0 + timedelta(minutes=1)),
            outbox_row(T0 + timedelta(minutes=2), kind="memory.delete"),
        ],
    )
    heads = _Heads(monkeypatch, _sa_head())
    run = _run(store)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    chain = run.report.chain
    assert chain is not None and (chain.ok, chain.verified_from, chain.verified_to) == (True, 1, 4)
    assert run.report.recovery_target_met
    assert asyncio.run(run.replay("clickhouse", apply=True, ch=None)) == 0
    assert [(r.kind, r.seq, r.status) for r in run.report.restrictive] == [
        ("service_accounts", 3, "applied"),
        ("memory.delete", 4, "re-issue"),
    ]
    assert [r["revoked_at"] for r in heads.written] == [T0 + timedelta(minutes=1)]
    # The delete has no replay of its own: the operator makes it again before serving.
    assert not run.report.recovery_target_met
    assert run.exit_code(0) == 3 and run.exit_code(1) == 1
    deleted = run.report.restrictive[1].record_id
    assert any(deleted in line for line in run.report.checklist)


def test_each_family_is_tagged_as_its_own_and_the_tag_does_not_outlast_the_run(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A governed write's statements are tagged `reconcile.journal.field` and a removal's
    `reconcile.journal.removal`, whatever ran before; the step after the replay keeps its
    own tag."""
    from server.core import ch

    tags: list[tuple[str, str]] = []
    heads = _Heads(monkeypatch, _sa_head())
    read = heads.heads

    async def tagged(table: str, keys: Any, **kw: Any) -> Any:
        tags.append(("field", ch.current_query_tag()))
        return await read(table, keys, **kw)

    async def replay_one(self: Any, record: Any) -> tuple[str, str]:
        tags.append(("removal", ch.current_query_tag()))
        return "applied", ""

    monkeypatch.setattr(governance_replay, "heads", tagged)
    monkeypatch.setitem(journal_replay._REPLAYS, "memory.clear", replay_one)
    clear = outbox_row(T0 + timedelta(minutes=2), body={"agent": "*"}, kind="memory.clear")
    run = _run(_journal(ring, [clear, _revoke(T0 + timedelta(minutes=1))]))

    async def go() -> str:
        ch.set_query_tag("reconcile.step")
        assert await run.prepare("clickhouse") == 0
        assert await run.replay("clickhouse", apply=True, ch=None) == 0
        return ch.current_query_tag()

    assert asyncio.run(go()) == "reconcile.step"
    assert tags == [
        ("field", "reconcile.journal.field"),
        ("removal", "reconcile.journal.removal"),
    ]


def test_a_dry_run_lists_what_an_apply_would_write_and_writes_nothing(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dry run's list is the apply's, `would apply` for `applied`."""
    rows = [
        _revoke(T0 + timedelta(minutes=1)),
        _revoke(T0 + timedelta(minutes=2)),  # the row the first one wrote holds it
        outbox_row(T0 + timedelta(minutes=3), kind="memory.delete"),
    ]
    store = _journal(ring, rows)
    heads = _Heads(monkeypatch, _sa_head())
    dry = _replayed(_run(store, apply=False), apply=False)
    assert heads.written == []
    applied = _replayed(_run(store))
    assert len(heads.written) == 1
    assert [(kind, "applied" if s == "would apply" else s) for kind, s in dry] == applied
    assert dry == [
        ("service_accounts", "would apply"),
        ("service_accounts", "held"),
        ("memory.delete", "re-issue"),
    ]


def _sa_record(at: datetime, *entries: dict[str, Any], org: str = "acme") -> dict[str, Any]:
    row = outbox_row(at, body={"rows": list(entries)}, kind="service_accounts")
    return {**row, "org": org}


def test_the_pages_of_one_change_land_as_one_version_of_its_row(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revocation with a long member list is journalled as an entry of its other fields
    and a page of members per entry, and more pages in a second record of the same
    change, all at one commit time. Each entry is planned over the version the run planned
    before: one row per record carries every page, the second above the first."""
    at = T0 + timedelta(minutes=1)
    rest = {"key": SA_KEY, "fields": {"revoked_at": {"set": True}}}

    def page(*names: str) -> dict[str, Any]:
        return {"key": SA_KEY, "fields": {"namespaces": {"removed": list(names)}}}

    store = _journal(
        ring, [_sa_record(at, rest, page("ops"), page("qa")), _sa_record(at, page("dev"))]
    )
    heads = _Heads(monkeypatch, _sa_head(namespaces=["team", "ops", "qa", "dev"]))
    assert _replayed(_run(store)) == [
        ("service_accounts", "applied"),
        ("service_accounts", "applied"),
    ]
    first, second = heads.written
    assert (first["revoked_at"], first["namespaces"]) == (at, ["team", "dev"])
    assert (second["revoked_at"], second["namespaces"]) == (at, ["team"])
    assert first["version"] == _ns(at) and second["version"] > first["version"]
    assert len(heads.read) == 1  # the second record plans over the run's own version


def test_a_replay_writes_only_rows_of_the_org_its_record_names(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two orgs hold a row of the same name; a record of one org writes that org's row
    alone, and an entry naming the other org's key is never written."""
    other = {**SA_KEY, "org": "globex"}
    store = _journal(
        ring,
        [
            _sa_record(
                T0 + timedelta(minutes=1), {"key": SA_KEY, "fields": {"revoked_at": {"set": True}}}
            ),
            _sa_record(
                T0 + timedelta(minutes=2), {"key": other, "fields": {"revoked_at": {"set": True}}}
            ),
        ],
    )
    heads = _Heads(monkeypatch, _sa_head(), {**_sa_head(), "org": "globex"})
    assert _replayed(_run(store)) == [
        ("service_accounts", "applied"),
        ("service_accounts", "re-issue"),
    ]
    assert [(r["org"], r["name"]) for r in heads.written] == [("acme", "ci-bot")]


def test_an_entry_whose_key_or_carried_row_does_not_fit_its_record_is_never_written() -> None:
    """An entry is written only when its key names every key column of its table and
    neither the key nor the row it carries names another org than its record. A key with
    no org would leave the org to the row it carries."""
    unfit = journal_replay._unfit
    short = "the entry's key does not name its table's key"
    created = {"set": True, "row": {"user_id": "u-9"}}
    assert unfit(SS, {"key": SS_KEY, "fields": {"row": created}}, "acme") == ""
    no_org = {k: v for k, v in SS_KEY.items() if k != "org"}
    carried = {"set": True, "row": {"org": "acme", "user_id": "u-9"}}
    assert unfit(SS, {"key": no_org, "fields": {"row": carried}}, "acme") == short
    assert unfit(SA, {"key": {"org": "acme"}, "fields": {}}, "acme") == short
    assert unfit(SA, {"fields": {}}, "acme") == short
    other = {"set": True, "row": {"org": "globex", "user_id": "u-9"}}
    entry = {"key": SS_KEY, "fields": {"row": other}}
    assert unfit(SS, entry, "acme") == "the entry names another org than its record"
    # A record filed above any org names none to compare with.
    assert unfit(SS, entry, "") == ""


@pytest.mark.parametrize(
    ("kind", "body"),
    [
        ("service_accounts", {"rows": []}),
        ("service_accounts", {}),
        ("service_accounts", {"rows": ["ci-bot"]}),
        ("erasure.request", {"scope_type": "user_id", "scope_value": "ada"}),
        ("memory.redact", {"ids": [], "version": 3}),
        # A clear that names no one would tombstone the whole namespace.
        ("memory.clear", {"agent": "*", "before": "2026-03-01T10:01:00"}),
        ("memory.clear", {"agent": "*", "user_id": "-", "before": "2026-03-01T10:01:00"}),
    ],
)
def test_a_record_that_holds_nothing_its_replay_reads_is_listed_never_held(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, kind: str, body: dict[str, Any]
) -> None:
    """A signed record whose body lacks what its replay reads is a writer's fault: the
    operator makes the change again, and the run does not report it as held."""
    import server.memory.store as memory_repo

    cleared = AsyncMock()
    monkeypatch.setattr(memory_repo, "bulk_tombstone_scope", cleared)
    heads = _Heads(monkeypatch, _sa_head())
    run = _run(_journal(ring, [outbox_row(T0 + timedelta(minutes=1), body=body, kind=kind)]))
    assert _replayed(run) == [(kind, "re-issue")]
    assert heads.written == [] and not cleared.called
    assert not run.report.recovery_target_met


def test_a_sealed_keep_out_entry_is_written_again_with_its_values_opened(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A keep-out entry's row record holds its person-hash columns sealed under the data
    key of its append month, and its address hashes plain. The run opens the record before
    it plans: the entry is written as the live one held it, with no sealed token left."""
    entry = {
        "user_id": "u-9",
        "email_sha256": ["1" * 64],
        "name_sha256": ["2" * 64],
        "title_token_sha256": ["4" * 64],
        "uid_sha256": ["5" * 64],
        "form_sha256": ["6" * 64],
        "selected": {"doc-1": ["7" * 64]},
        "added_sha256": ["3" * 64],
        "unit_sha256": ["8" * 64],
    }
    at = T0 + timedelta(minutes=1)
    body = {"rows": [{"key": SS_KEY, "fields": {"row": {"set": True, "row": entry}}}]}
    store = _journal(ring, [outbox_row(at, body=body, kind="speaker_suppressions")])

    async def stored() -> list[journal_store.StoredRecord]:
        return [r async for r in store.read()]

    sealed = asyncio.run(stored())[-1].body.decode()
    assert "s1:" in sealed and "u-9" not in sealed and "1" * 64 not in sealed
    assert "3" * 64 in sealed and "8" * 64 in sealed
    types = {
        **SS_TYPES,
        **{column: "Array(String)" for column in entry if column.endswith("_sha256")},
        "selected": "Map(String, Array(String))",
    }
    written: list[dict[str, Any]] = []

    async def column_types(table: str, *, ch: Any) -> dict[str, str]:
        return types

    async def heads(table: str, keys: Any, *, ch: Any) -> dict[tuple[Any, ...], Any]:
        return {}

    async def write(table: str, rows: list[dict[str, Any]], *, ch: Any) -> None:
        written.extend(rows)

    monkeypatch.setattr(governance_replay, "column_types", column_types)
    monkeypatch.setattr(governance_replay, "heads", heads)
    monkeypatch.setattr(governance_replay, "write", write)
    assert _replayed(_run(store)) == [("speaker_suppressions", "applied")]
    (row,) = written
    assert row == {**SS_KEY, **entry, "state": "active", "version": _ns(at)}
    assert "s1:" not in json.dumps(row)


def test_a_record_that_fails_verification_stops_the_run_before_anything_is_applied(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _journal(ring, [_revoke(T0 + timedelta(minutes=1))])
    key = f"seq/{2:020d}"
    store.tamper(key, store.objects[key].replace(b'"namespace":"team"', b'"namespace":"tean"', 1))
    heads = _Heads(monkeypatch, _sa_head())
    run = _run(store)
    assert asyncio.run(run.prepare("clickhouse")) == 4
    chain = run.report.chain
    assert chain is not None and (chain.ok, chain.broken_seq, chain.reason) == (
        False,
        2,
        "signature",
    )
    assert asyncio.run(run.replay("clickhouse", apply=True, ch=None)) == 0
    assert run.report.restrictive == [] and heads.written == []


def test_an_object_written_over_stops_the_run_and_the_report_names_it(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second version of a journal object is a fault the store shows, whatever the
    current version holds: the report names the object."""
    store = _journal(ring, [_revoke(T0 + timedelta(minutes=1))])
    key = f"seq/{2:020d}"
    store.rewrite(key, store.objects[key])
    heads = _Heads(monkeypatch, _sa_head())
    run = _run(store)
    assert asyncio.run(run.prepare("clickhouse")) == 4
    chain = run.report.chain
    assert chain is not None
    assert (chain.broken_seq, chain.reason, chain.shown_by) == (2, "overwritten", key)
    assert f"fails at seq 2 ({key}): overwritten" in restore_report.render_text(run.report)
    assert run.records == [] and heads.written == []


def test_a_destroyed_month_key_stops_the_run_before_anything_is_applied(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock(T0).install(monkeypatch)
    store = _journal(ring, [_revoke(T0 + timedelta(minutes=1))])
    clock.at = T0 + timedelta(days=40)
    asyncio.run(store.destroy_data_key("2026-03"))
    run = _run(store)
    assert asyncio.run(run.prepare("clickhouse")) == 4
    chain = run.report.chain
    assert chain is not None and (chain.ok, chain.reason) == (False, "data_key_destroyed")
    assert run.records == []


def test_with_no_journal_store_the_run_lists_the_checklist_and_misses_its_target() -> None:
    run = _run(None)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    assert not run.report.recovery_target_met
    assert run.report.recovery_target_reasons == ["no governance journal store"]
    start = (T0 - MARGIN).isoformat()
    assert f"  2. Re-issue every removal made after {start}: each deletion, erasure and " in (
        "\n".join(run.report.checklist)
    )
    assert any("loom secrets rotate --audit-key" in line for line in run.report.checklist)
    assert run.exit_code(0) == 3


@pytest.mark.parametrize(
    ("apply", "read_only", "appended", "drain"),
    [
        (True, False, 1, "appended"),
        (True, True, 0, "not appended"),
        (False, False, 0, "to append"),
        (False, True, 0, "not appended"),
    ],
)
def test_outbox_rows_the_journal_lacks_are_appended_and_made_again(
    ring: AuditKeyRing,
    monkeypatch: pytest.MonkeyPatch,
    apply: bool,
    read_only: bool,
    appended: int,
    drain: str,
) -> None:
    store = _journal(ring, [])
    lost = _revoke(T0 + timedelta(minutes=1))
    taken = outbox_lacks(monkeypatch, [lost])
    run = _run(store, read_only=read_only, apply=apply)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    assert asyncio.run(run.drain(apply=apply, ch=None)) == 0
    head = asyncio.run(store.head())
    assert head is not None and head.seq == 1 + appended
    assert len(taken) == appended
    assert (run.report.drained, run.report.drain) == ({"service_accounts": 1}, drain)
    assert f"outbox records the journal lacked, {drain}: service_accounts 1" in (
        restore_report.render_text(run.report)
    )
    assert [(r.record_id, r.seq, r.source) for r in run.records] == [
        (lost["record_id"], 0, "outbox")
    ]


def test_a_journal_with_no_genesis_takes_no_outbox_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The drainer appends the genesis first: until it has, the rows are made again from
    the outbox alone, and the report says they were not appended."""
    outbox_lacks(monkeypatch, [_revoke(T0 + timedelta(minutes=1))])
    run = _run(MemoryJournalStore())
    assert asyncio.run(run.prepare("clickhouse")) == 0
    assert asyncio.run(run.drain(apply=True, ch=None)) == 0
    assert run.report.drain == "not appended"
    assert len(run.records) == 1


def test_an_outbox_whose_store_was_not_restored_is_drained_too(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the outbox is in Postgres: after a ClickHouse restore,
    the rows the drainer had not appended when the workers stopped are appended, and their
    changes made again in the restored ClickHouse, which nothing else would do. Then the
    Postgres run that follows reads them from the journal."""
    store = _journal(ring, [])
    lost = _revoke(T0 + timedelta(minutes=1))
    outbox_lacks(monkeypatch, [lost])
    monkeypatch.setattr(governance_journal, "outbox_store", lambda: "postgres")
    heads = _Heads(monkeypatch, _sa_head())
    run = _run(store)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    assert asyncio.run(run.drain(apply=True, ch=None)) == 0
    assert asyncio.run(run.replay("clickhouse", apply=True, ch=None)) == 0
    assert [(r.record_id, r.status) for r in run.report.restrictive] == [
        (lost["record_id"], "applied")
    ]
    assert len(heads.written) == 1
    head = asyncio.run(store.head())
    assert head is not None and head.seq == 2
    # The next run finds the change in the journal, and takes nothing from the outbox.
    again = _run(store)
    assert asyncio.run(again.prepare("clickhouse")) == 0
    assert [r.record_id for r in again.records] == [lost["record_id"]]


def test_an_evidence_record_is_appended_and_never_made_again(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An audit checkpoint or an applied reconcile changes nothing: in the journal or in
    the outbox, it is verified and appended, and neither refused nor replayed."""
    store = _journal(ring, [outbox_row(T0 + timedelta(minutes=1), kind="audit.checkpoint")])
    outbox_lacks(monkeypatch, [outbox_row(T0 + timedelta(minutes=2), kind="restore.reconciled")])
    heads = _Heads(monkeypatch, _sa_head())
    run = _run(store)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    assert asyncio.run(run.drain(apply=True, ch=None)) == 0
    assert run.report.drained == {"restore.reconciled": 1}
    head = asyncio.run(store.head())
    assert head is not None and head.seq == 3
    assert asyncio.run(run.replay("clickhouse", apply=True, ch=None)) == 0
    assert run.records == [] and run.report.restrictive == [] and heads.written == []
    assert run.report.recovery_target_met


def test_a_record_the_outbox_holds_a_row_of_for_each_attempt_is_taken_once(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when each outbox row is taken as a record of its own: the ClickHouse outbox
    keeps a row for each write of a record id every attempt shares (a removal recorded
    again, a checkpoint handed again), and the run counted, appended and made again the
    record once per row. Each record is taken once, from its first row."""
    revoked = _revoke(T0 + timedelta(minutes=1))
    body = {"window_start": 1, "note": ""}
    checkpoint = outbox_row(T0 + timedelta(minutes=2), body=body, kind="audit.checkpoint")
    again = [
        {**row, "committed_at": T0 + timedelta(minutes=3 + n)}
        for n, row in enumerate((revoked, checkpoint))
    ]
    store = _journal(ring, [])
    outbox_lacks(monkeypatch, [revoked, checkpoint, *again])
    heads = _Heads(monkeypatch, _sa_head())
    run = _run(store)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    assert asyncio.run(run.drain(apply=True, ch=None)) == 0
    assert run.report.drained == {"audit.checkpoint": 1, "service_accounts": 1}
    assert run.report.evidence == {"audit.checkpoint": 1}
    head = asyncio.run(store.head())
    assert head is not None and head.seq == 3  # the genesis, then each record once
    assert [(r.record_id, r.committed_at) for r in run.records] == [
        (revoked["record_id"], revoked["committed_at"])
    ]
    assert asyncio.run(run.replay("clickhouse", apply=True, ch=None)) == 0
    assert [(r.record_id, r.status) for r in run.report.restrictive] == [
        (revoked["record_id"], "applied")
    ]
    assert len(heads.written) == 1


def test_a_restored_outbox_row_of_a_kind_this_build_does_not_know_refuses(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _journal(ring, [])
    outbox_lacks(monkeypatch, [outbox_row(T0, kind="ledger.entry")])
    run = _run(store)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    assert asyncio.run(run.drain(apply=True, ch=None)) == 2
    assert asyncio.run(store.head()) is not None
    assert run.records == []


def test_a_change_made_again_is_not_journalled_a_second_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.store import governance_outbox

    async def refused(*a: Any, **k: Any) -> None:
        raise AssertionError("an outbox row was written")

    monkeypatch.setattr(governance_journal, "outbox_store", lambda: "clickhouse")
    monkeypatch.setattr(governance_outbox, "insert_ch", refused)
    change = governance_journal.removal_change(
        "memory.clear", org="acme", namespace="team", body={"agent": "*"}
    )
    with governance_journal.replaying("r-1"):
        assert asyncio.run(governance_journal.record([change, change])) == ["r-1", "r-1"]
    with pytest.raises(governance_journal.GovernanceOutboxUnavailable):
        asyncio.run(governance_journal.record(change))


def test_a_record_missing_at_the_end_of_the_range_is_named_by_its_seq(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store reads short of its head: the first missing record is the broken one."""
    store = _journal(ring, [_revoke(T0 + timedelta(minutes=m)) for m in (1, 2, 3)])
    read = store.read

    async def short(first: int = 1, last: int | None = None) -> AsyncIterator[Any]:
        async for record in read(first, last):
            if record.seq < 3:
                yield record

    monkeypatch.setattr(store, "read", short)
    _Heads(monkeypatch, _sa_head())
    run = _run(store)
    assert asyncio.run(run.prepare("clickhouse")) == 4
    chain = run.report.chain
    assert chain is not None and (chain.broken_seq, chain.reason) == (3, "gap")
    assert run.records == [] and not run.report.recovery_target_met


def test_a_journal_that_does_not_cover_the_replay_start_misses_the_target(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change made between the replay start and the journal's coverage start is in no
    record; a journal with no genesis covers nothing."""
    late = _journal(
        ring, [_revoke(T0 + timedelta(minutes=1))], coverage_start="2026-03-01T09:58:00.000000Z"
    )
    heads = _Heads(monkeypatch, _sa_head())
    run = _run(late)
    assert _replayed(run) == [("service_accounts", "applied")]
    assert len(heads.written) == 1
    (reason,) = run.report.recovery_target_reasons
    assert reason.startswith("the governance journal covers changes from 2026-03-01T09:58")
    assert run.exit_code(0) == 3
    assert any("loom secrets rotate --audit-key" in line for line in run.report.checklist)
    # A change before the coverage start is in no record: every removal since, by hand.
    assert any(line.startswith("  2. Re-issue every removal") for line in run.report.checklist)

    empty = _run(MemoryJournalStore())
    assert asyncio.run(empty.prepare("clickhouse")) == 0
    assert empty.report.recovery_target_reasons == [journal_replay.NO_GENESIS]


def test_an_appended_range_that_fails_verification_says_the_rows_were_appended(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The drain appends before it verifies what it appended: a failure there replays no
    record, and says the rows are in the journal."""
    store = _journal(ring, [])
    outbox_lacks(monkeypatch, [_revoke(T0 + timedelta(minutes=1))])
    run = _run(store)
    assert asyncio.run(run.prepare("clickhouse")) == 0

    async def broken(st: Any, *, first: int, **_: Any) -> journal_store.Verification:
        return journal_store.Verification(False, first, first, first, "r-2", "signature")

    monkeypatch.setattr(journal_store, "verify_range", broken)
    assert asyncio.run(run.drain(apply=True, ch=None)) == 4
    assert "the outbox rows were appended, and no record was replayed" in capsys.readouterr().err
    assert run.records == [] and run.report.recovery_target_reasons == [
        journal_replay.JOURNAL_BROKEN
    ]


def test_a_journal_store_that_fails_while_draining_stops_the_run(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _journal(ring, [])
    outbox_lacks(monkeypatch, [_revoke(T0 + timedelta(minutes=1))])
    run = _run(store)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    store.down = True
    assert asyncio.run(run.drain(apply=True, ch=None)) == 2
    assert "unreachable" in capsys.readouterr().err
    assert run.records == [] and not run.report.recovery_target_met


def test_a_journal_store_that_fails_between_append_batches_says_rows_may_be_appended(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The drain appends batch by batch: a store that fails after the first batch leaves
    its rows in the journal, and the report and the message say some may be there. The
    next run reads them back as journal records."""
    from server.workers import governance_journal_drainer as drainer

    store = _journal(ring, [])
    first, second = (_revoke(T0 + timedelta(minutes=m)) for m in (1, 2))
    outbox_lacks(monkeypatch, [first, second])
    monkeypatch.setattr(drainer, "APPEND_BATCH", 1)
    append = store.append

    async def then_down(items: Sequence[journal_store.Pending], **kw: Any) -> Any:
        head = await append(items, **kw)
        store.down = True
        return head

    monkeypatch.setattr(store, "append", then_down)
    run = _run(store)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    assert asyncio.run(run.drain(apply=True, ch=None)) == 2
    assert "some outbox rows may have been appended, and no record was replayed" in (
        capsys.readouterr().err
    )
    assert run.records == [] and run.report.drain == "append interrupted"
    assert "outbox records the journal lacked, append interrupted: service_accounts 2" in (
        restore_report.render_text(run.report)
    )
    assert run.report.recovery_target_reasons == [
        "the governance journal store did not take the outbox: some outbox rows may have "
        "been appended"
    ]
    store.down = False
    again = _run(store)
    assert asyncio.run(again.prepare("clickhouse")) == 0
    assert [r.record_id for r in again.records] == [first["record_id"]]


# -- removals ------------------------------------------------------------------------------


AT = T0 + timedelta(minutes=1, milliseconds=250)


def _erasure(scope_type: str, scope_value: str) -> dict[str, Any]:
    body = {"erasure_id": "e-1", "scope_type": scope_type, "scope_value": scope_value}
    return {**outbox_row(AT, body=body, kind="erasure.request"), "namespace": ""}


def _receipt(
    erasure_id: str,
    completed: datetime,
    *,
    requested: datetime = AT,
    scope_type: str = "user_id",
    org: str = "acme",
) -> dict[str, Any]:
    """An erasure's completion record, as its saga writes it once every step ran."""
    body = {
        "erasure_id": erasure_id,
        "scope_type": scope_type,
        "requester": "dpo@example.com",
        "urgency": "urgent",
        "requested_at": requested.isoformat(timespec="milliseconds"),
        "completed_at": completed.isoformat(timespec="milliseconds"),
        "steps_completed": ["memory.delete"],
        "residue": 0,
        "mirror_marked": False,
    }
    record_id = governance_journal.stable_record_id("erasure.receipt", erasure_id)
    row = outbox_row(completed, body=body, kind="erasure.receipt", record_id=record_id)
    return {**row, "org": org, "namespace": ""}


class _Census:
    """The erasure replay run again and its census, as each is called."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, residue: int = 0) -> None:
        from server.erasure.app import replay as erasure_replay
        from server.erasure.store import mutations

        self.replayed: list[tuple[str, str]] = []
        self.entries: list[Mapping[str, Any]] = []
        self.discover: list[bool] = []
        self.requeued: list[tuple[str, str]] = []
        self.counted: list[tuple[Any, ...]] = []
        self.lost: set[str] = set()  # the speaker erasures whose preview record is gone
        self.asked: list[str] = []

        async def replay(
            entry: Mapping[str, Any], restored: str, point: datetime, *, discover: bool = False
        ) -> str:
            self.replayed.append((str(entry["id"]), restored))
            self.entries.append(entry)
            self.discover.append(discover)
            return "completed"

        async def requeue(entry: Mapping[str, Any], restored: str, point: datetime) -> None:
            self.requeued.append((str(entry["id"]), restored))

        async def spellings(org: str, scope_type: str, scope: object) -> list[str]:
            return ["ada", "ada@example.com"] if scope_type == "user_id" else []

        async def contact_keys(org: str, scope_type: str, scope: object) -> list[str]:
            return ["k-ada"] if scope_type == "user_id" else []

        @asynccontextmanager
        async def erased_scope(org: str, scope_type: str, scope: Any) -> AsyncIterator[Any]:
            yield [scope, f"{scope}-mirror"] if scope == "team" else scope

        async def residue_census(
            org: str,
            scope_type: str,
            scope: Any,
            *,
            spellings: Sequence[str] = (),
            contact_keys: Sequence[str] = (),
        ) -> dict[str, int]:
            self.counted.append(
                (scope_type, scope, list(spellings), list(contact_keys), mutations.recorded())
            )
            return {"loom.memory": residue}

        async def start_run(org: str, erasure_id: str, scope: str, row: Any, **kw: Any) -> Any:
            return ("speaker", erasure_id, kw.get("replay"))

        async def speaker_residue(run: Any) -> dict[str, int]:
            self.counted.append((*run, mutations.recorded()))
            return {"loom.discussion_turns": residue}

        async def preview_lost(org: str, erasure_id: str, scope_value: str) -> bool:
            self.asked.append(erasure_id)
            return erasure_id in self.lost

        monkeypatch.setattr(erasure_replay, "replay", replay)
        monkeypatch.setattr(erasure_replay, "requeue", requeue)
        monkeypatch.setattr(erasure_replay, "census_spellings", spellings)
        monkeypatch.setattr(erasure_replay, "census_contact_keys", contact_keys)
        monkeypatch.setattr(erasure_replay, "erased_scope", erased_scope)
        monkeypatch.setattr(erasure_replay.erasure_census, "residue_census", residue_census)
        monkeypatch.setattr(erasure_replay.speaker_saga, "start_run", start_run)
        monkeypatch.setattr(erasure_replay.speaker_saga, "speaker_residue", speaker_residue)
        monkeypatch.setattr(erasure_replay.speaker_saga, "preview_lost", preview_lost)


RECORDED = AT.replace(microsecond=0)
SESSION = '{"namespace": "team", "session_id": "s-1"}'
SPEAKER = json.dumps(
    {"v": "speaker:v1", "namespaces": ["team"], "identifiers": {"emails": ["a" * 64]}}
)


@pytest.mark.parametrize(
    ("scope_type", "scope_value", "counted"),
    [
        ("user_id", "ada", ("user_id", "ada", ["ada", "ada@example.com"], ["k-ada"], RECORDED)),
        ("namespace", "team", ("namespace", ["team", "team-mirror"], [], [], RECORDED)),
        (
            "namespace_list",
            '{"namespaces": ["ops", "qa"]}',
            ("namespace", ["ops", "qa"], [], [], RECORDED),
        ),
        ("session", SESSION, ("session", SESSION, [], [], RECORDED)),
        ("speaker", SPEAKER, ("speaker", "e-1", True, RECORDED)),
    ],
)
def test_an_erasure_made_again_is_counted_as_its_saga_counts_it(
    ring: AuditKeyRing,
    monkeypatch: pytest.MonkeyPatch,
    scope_type: str,
    scope_value: str,
    counted: tuple[Any, ...],
) -> None:
    """Each scope is counted with what its saga's census needs: a user's spellings and the
    entity person keys its saga pinned, a namespace scope expanded to its mirrors, a
    speaker's own census; and up to the second the erasure was recorded in, which its
    receipt names."""
    census = _Census(monkeypatch)
    done = _receipt("e-1", AT + timedelta(minutes=1), scope_type=scope_type)
    run = _run(_journal(ring, [_erasure(scope_type, scope_value), done]))
    assert _replayed(run) == [("erasure.request", "applied")]
    assert census.replayed == [("e-1", "clickhouse")]
    # With no Postgres authority, the restore took back what a speaker saga recorded,
    # and the report says the erasure found its decisions again.
    assert census.discover == [scope_type == "speaker"]
    shown = f"{scope_type}, discover" if scope_type == "speaker" else scope_type
    assert run.report.restrictive[0].detail == f"erasure e-1 ({shown})"
    assert asyncio.run(run.census()) == 0
    assert census.counted == [counted]
    assert [(c.erasure_id, c.rows) for c in run.report.census] == [("e-1", 0)]


def test_residue_after_an_erasure_made_again_fails_the_run(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Census(monkeypatch, residue=2)
    run = _run(_journal(ring, [_erasure("user_id", "ada"), _receipt("e-1", AT)]))
    _replayed(run)
    assert asyncio.run(run.census()) == 1
    assert [(c.erasure_id, c.rows) for c in run.report.census] == [("e-1", 2)]
    # Under the Postgres authority one store was restored: the other holds later writes.
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert asyncio.run(run.census()) == 0


def test_an_erasure_the_ledger_runs_is_run_once(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    census = _Census(monkeypatch)
    run = _run(_journal(ring, [_erasure("user_id", "ada")]))
    assert asyncio.run(run.prepare("clickhouse")) == 0
    assert asyncio.run(run.replay("clickhouse", apply=True, ch=None, from_ledger=["e-1"])) == 0
    assert [r.status for r in run.report.restrictive] == ["skipped"]
    assert census.replayed == [] and run.erased == []


def test_an_erasure_runs_again_under_its_receipts_requester_and_times(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The receipt, opened with its sealed requester, gives the entry the saga's requester,
    urgency, times and steps, whether the journal holds it or the outbox row the drain
    took; a receipt of another org is not the erasure's."""
    census = _Census(monkeypatch)
    done = AT + timedelta(minutes=3)
    run = _run(_journal(ring, [_erasure("user_id", "ada"), _receipt("e-1", done)]))
    assert _replayed(run) == [("erasure.request", "applied")]
    (entry,) = census.entries
    assert {k: entry[k] for k in ("requester", "urgency", "steps_completed")} == {
        "requester": "dpo@example.com",
        "urgency": "urgent",
        "steps_completed": ["memory.delete"],
    }
    assert entry["requested_at"] == AT.replace(microsecond=250_000)
    assert entry["completed_at"] == done.replace(microsecond=250_000)
    assert run.counts() == {"erasures": 1, "open_erasures": 0, "redactions": 0}

    elsewhere = _receipt("e-1", done, org="globex")
    census = _Census(monkeypatch)
    run = _run(_journal(ring, [_erasure("user_id", "ada"), elsewhere]))
    _replayed(run)
    assert census.replayed == [] and census.requeued == [("e-1", "clickhouse")]


def test_a_receipt_the_drain_takes_from_the_outbox_is_the_erasures_too(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A receipt the drainer had not appended when the workers stopped is read from the
    outbox, and the erasure the journal holds runs again under it. The other evidence
    the drain takes is counted and kept out of the run's records, as the journal's is."""
    census = _Census(monkeypatch)
    store = _journal(ring, [_erasure("user_id", "ada")])
    checkpoint = outbox_row(AT, body={"window_start": 1, "note": ""}, kind="audit.checkpoint")
    outbox_lacks(monkeypatch, [_receipt("e-1", AT + timedelta(minutes=1)), checkpoint])
    run = _run(store)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    assert asyncio.run(run.drain(apply=True, ch=None)) == 0
    assert run.report.drained == {"audit.checkpoint": 1, "erasure.receipt": 1}
    assert run.report.evidence == {"audit.checkpoint": 1, "erasure.receipt": 1}
    assert [r.kind for r in run.records] == ["erasure.request", "erasure.receipt"]
    assert asyncio.run(run.replay("clickhouse", apply=True, ch=None)) == 0
    assert census.replayed == [("e-1", "clickhouse")] and census.requeued == []


def test_an_erasure_with_no_receipt_is_left_to_the_recovery_worker(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A saga writes its receipt once every step ran: with none, the erasure did not
    complete, and is queued for the recovery worker rather than run as completed. Its
    census is not counted, and a dry run queues nothing."""
    census = _Census(monkeypatch)
    run = _run(_journal(ring, [_erasure("user_id", "ada")]))
    assert _replayed(run) == [("erasure.request", "applied")]
    assert "recovery worker" in run.report.restrictive[0].detail
    assert census.requeued == [("e-1", "clickhouse")] and census.replayed == []
    assert run.erased == [] and asyncio.run(run.census()) == 0
    assert run.counts() == {"erasures": 0, "open_erasures": 1, "redactions": 0}
    census = _Census(monkeypatch)
    dry = _run(_journal(ring, [_erasure("user_id", "ada")]), apply=False)
    assert _replayed(dry, apply=False) == [("erasure.request", "would apply")]
    assert census.requeued == []


@pytest.mark.parametrize("apply", [False, True])
def test_an_erasure_the_reconcile_names_for_a_new_request_is_skipped(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    """The reconcile names an erasure for a new request when the recovery worker resumes
    it no longer. Its record with no receipt is skipped, in a dry run and an apply alike:
    it is queued for nobody, counted in neither list of the run, and the recovery target
    is met."""
    census = _Census(monkeypatch)
    run = _run(_journal(ring, [_erasure("user_id", "ada")]), apply=apply)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    replay = run.replay("clickhouse", apply=apply, ch=None, to_request_again=["e-1"])
    assert asyncio.run(replay) == 0
    assert [(r.status, r.detail) for r in run.report.restrictive] == [
        ("skipped", "named by the reconcile for a new request")
    ]
    assert census.requeued == [] and census.replayed == [] and run.erased == []
    assert run.counts() == {"erasures": 0, "open_erasures": 0, "redactions": 0}
    assert run.report.recovery_target_met


@pytest.mark.parametrize("apply", [False, True])
def test_an_erasure_the_reconcile_runs_from_the_ledger_and_names_is_skipped_as_run_from_the_ledger(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    """The reconcile hands the id of an erasure both of its lists hold as one run from the
    erasure ledger and as one named for a new request. Its record is skipped as run from
    the ledger, in a dry run and an apply alike: the replay queues it for nobody, counts
    it in neither list of the run, and the recovery target is met."""
    census = _Census(monkeypatch)
    run = _run(_journal(ring, [_erasure("user_id", "ada")]), apply=apply)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    replay = run.replay(
        "clickhouse", apply=apply, ch=None, from_ledger=["e-1"], to_request_again=["e-1"]
    )
    assert asyncio.run(replay) == 0
    assert [(r.kind, r.status, r.detail) for r in run.report.restrictive] == [
        ("erasure.request", "skipped", "run from the erasure ledger")
    ]
    assert census.requeued == [] and census.replayed == [] and run.erased == []
    assert run.counts() == {"erasures": 0, "open_erasures": 0, "redactions": 0}
    assert run.report.recovery_target_met


@pytest.mark.parametrize("apply", [False, True])
def test_a_named_erasure_whose_record_holds_its_scope_by_digest_is_listed_for_re_issue(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    """The record of an erasure the reconcile names for a new request passes the checks of
    a scope it holds by its digest and of a legal hold the replay did not make again
    before it is skipped: one that holds its scope by digest is listed for re-issue, in
    a dry run and an apply alike, and the recovery target is not met."""
    census = _Census(monkeypatch)
    body = {
        "erasure_id": "e-1",
        "scope_type": "user_id",
        "scope_value_sha256": "0" * 64,
        "scope_value_length": 9000,
    }
    record = {**outbox_row(AT, body=body, kind="erasure.request"), "namespace": ""}
    run = _run(_journal(ring, [record]), apply=apply)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    replay = run.replay("clickhouse", apply=apply, ch=None, to_request_again=["e-1"])
    assert asyncio.run(replay) == 0
    assert [(r.status, r.detail) for r in run.report.restrictive] == [
        ("re-issue", "the record holds the scope by its digest: erase it again")
    ]
    assert census.requeued == [] and census.replayed == [] and run.erased == []
    assert run.counts() == {"erasures": 0, "open_erasures": 0, "redactions": 0}
    assert not run.report.recovery_target_met
    assert run.exit_code(0) == 3


def test_a_speaker_erasure_finds_its_decisions_again_only_without_the_postgres_authority(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the items a speaker saga recorded are in Postgres too,
    which a ClickHouse restore leaves: the replay purges those alone."""
    census = _Census(monkeypatch)
    rows = [_erasure("speaker", SPEAKER), _receipt("e-1", AT, scope_type="speaker")]
    store = _journal(ring, rows)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    run = _run(store)
    assert _replayed(run) == [("erasure.request", "applied")]
    assert census.discover == [False]
    assert run.report.restrictive[0].detail == "erasure e-1 (speaker)"


def test_a_speaker_erasure_whose_preview_record_the_restore_took_back_is_listed(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A speaker saga erases the documents its preview record lists and stops at its first
    step without it. With no Postgres authority the restore took back the saga's copy of
    the record, so an erasure whose record it took back too is listed for re-issue, with a
    receipt or none, and neither run again nor left to the recovery worker."""
    done = _receipt("e-1", AT, scope_type="speaker")
    for rows in ([_erasure("speaker", SPEAKER), done], [_erasure("speaker", SPEAKER)]):
        census = _Census(monkeypatch)
        census.lost = {"e-1"}
        run = _run(_journal(ring, rows))
        assert _replayed(run) == [("erasure.request", "re-issue")]
        assert run.report.restrictive[0].detail == journal_replay.PREVIEW_LOST
        assert census.replayed == [] and census.requeued == [] and census.asked == ["e-1"]
        assert run.counts() == {"erasures": 0, "open_erasures": 0, "redactions": 0}
        assert not run.report.recovery_target_met
    # Under the Postgres authority the saga's copy is kept: the record is not looked for.
    census = _Census(monkeypatch)
    census.lost = {"e-1"}
    monkeypatch.setattr(pg, "enabled", lambda: True)
    _replayed(_run(_journal(ring, [_erasure("speaker", SPEAKER), done])))
    assert census.asked == [] and census.replayed == [("e-1", "clickhouse")]


def test_evidence_records_are_read_and_never_made_again(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checkpoint, an evidence pack's manifest, a receipt and a restore's record change
    nothing: the run opens the journal past them, selects none, and the report counts
    each kind."""
    at = T0 + timedelta(minutes=2)
    rows = [
        outbox_row(at, body={"window_start": 1, "note": ""}, kind="audit.checkpoint"),
        outbox_row(at, body={"window_start": 2, "note": ""}, kind="audit.checkpoint"),
        outbox_row(at, body={"export_id": "x-1"}, kind="compliance.export"),
        outbox_row(at, body={"run_id": "r-1", "points": []}, kind="restore.reconciled"),
        _receipt("e-9", at),
    ]
    run = _run(_journal(ring, rows))
    assert _replayed(run) == []
    assert [r.kind for r in run.records] == ["erasure.receipt"]
    assert not any(journal_replay.selected(r, run.points) for r in run.records)
    assert run.report.evidence == {
        "audit.checkpoint": 2,
        "compliance.export": 1,
        "erasure.receipt": 1,
        "restore.reconciled": 1,
    }
    text = restore_report.render_text(run.report)
    assert "  evidence records read: audit.checkpoint 2" in text.splitlines()


def test_a_redaction_and_a_clear_are_made_again_in_the_restored_store(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A redaction through the redaction replay, once when the redaction records run it; a
    clear through the bulk tombstone, bounded by the time its record names."""
    import server.memory.store as memory_repo
    from server.code.app.index import repo_registry
    from server.memory.app import restore_reconcile

    redacted: list[tuple[dict[str, Any], str]] = []
    cleared: list[dict[str, Any]] = []
    counts = {"loom.memory": 4}

    async def replay_redaction(entry: dict[str, Any], store: str) -> str:
        redacted.append((entry, store))
        return "redacted"

    async def read_registry(ch: Any) -> bool:
        return True

    async def bulk_tombstone_scope(**kw: Any) -> dict[str, int]:
        cleared.append(kw)
        return counts

    monkeypatch.setattr(restore_reconcile, "replay_redaction", replay_redaction)
    monkeypatch.setattr(repo_registry, "read_registry", read_registry)
    monkeypatch.setattr(memory_repo, "bulk_tombstone_scope", bulk_tombstone_scope)
    redact = outbox_row(AT, body={"ids": ["m-1"], "version": 3}, kind="memory.redact")
    other = outbox_row(AT, body={"ids": ["m-2"], "version": 1}, kind="memory.redact")
    clear = outbox_row(
        AT,
        body={
            "agent": "*",
            "user_id": "u-1",
            "session_id": "*",
            "before": "2026-03-01T10:01:00.250000",
        },
        kind="memory.clear",
    )
    run = _run(_journal(ring, [redact, other, clear]))
    assert asyncio.run(run.prepare("clickhouse")) == 0
    assert (
        asyncio.run(run.replay("clickhouse", apply=True, ch=None, ledger_redactions=[("m-2", 1)]))
        == 0
    )
    assert [(r.kind, r.status) for r in run.report.restrictive] == [
        ("memory.redact", "applied"),
        ("memory.redact", "skipped"),
        ("memory.clear", "applied"),
    ]
    assert redacted == [
        (
            {
                "org": "acme",
                "memory_id": "m-1",
                "version": 3,
                "redaction_reason": "|alice@example.com",
            },
            "clickhouse",
        )
    ]
    (kw,) = cleared
    assert (kw["org"], kw["namespace"], kw["user_id"], kw["agent"]) == ("acme", "team", "u-1", None)
    assert kw["written_before"] == datetime(2026, 3, 1, 10, 1, 0, 250000)

    # A memory only a person changes stays, and the operator is told.
    counts["skipped_protected"] = 2
    run = _run(_journal(ring, [clear]))
    assert asyncio.run(run.prepare("clickhouse")) == 0
    asyncio.run(run.replay("clickhouse", apply=True, ch=None))
    assert [(r.status, r.detail) for r in run.report.restrictive] == [
        ("re-issue", "4 memory rows tombstoned, 2 that only a person changes left")
    ]


def _live_head_at(monkeypatch: pytest.MonkeyPatch, version: int) -> list[tuple[str, str, int]]:
    """Stub the two store reads of the live-head check (`find_history_target`,
    `get_by_key_for_write`): every redacted version is found on user `u-1`'s key `k`,
    whose live head is at `version`. Answers the versions looked up."""
    import server.memory.store as memory_repo

    looked_up: list[tuple[str, str, int]] = []

    async def find_history_target(org: str, memory_id: str, v: int) -> SimpleNamespace:
        looked_up.append((org, memory_id, v))
        return SimpleNamespace(
            namespace="team", agent="writer", user_id="u-1", session_id="-", memory_key="k"
        )

    async def get_by_key_for_write(identity: Any, key: str, **kw: Any) -> SimpleNamespace:
        assert (identity.org, identity.namespace, identity.user_id, key) == (
            "acme",
            "team",
            "u-1",
            "k",
        )
        assert kw == {"fresh": True, "strong": True}  # read as `memory.redact` reads it
        return SimpleNamespace(version=version)

    monkeypatch.setattr(memory_repo, "find_history_target", find_history_target)
    monkeypatch.setattr(memory_repo, "get_by_key_for_write", get_by_key_for_write)
    return looked_up


@pytest.mark.parametrize("apply", [False, True])
def test_a_redaction_of_the_restored_live_head_is_listed_with_no_postgres_authority(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    """With no Postgres authority the restored store holds the key's only head: a version
    the restore made the head again (the write that replaced it was lost) is one a
    redaction refuses and no other store holds redacted. A dry run and an apply list it,
    scrub nothing and leave the recovery target not met, each reading the head once: a
    dry run itself, an apply through the redaction replay, which refuses it."""
    from server.code.app.index import repo_registry
    from server.memory.app import curation

    looked_up = _live_head_at(monkeypatch, 3)
    monkeypatch.setattr(repo_registry, "read_registry", AsyncMock(return_value=True))
    scrub = AsyncMock(side_effect=AssertionError("a refused head is scrubbed"))
    monkeypatch.setattr(curation, "_scrub_version", scrub)
    redact = outbox_row(AT, body={"ids": ["m-1"], "version": 3}, kind="memory.redact")
    run = _run(_journal(ring, [redact]), apply=apply)
    assert _replayed(run, apply=apply) == [("memory.redact", "re-issue")]
    assert run.report.restrictive[0].detail == journal_replay.REDACTED_HEAD
    assert looked_up == [("acme", "m-1", 3)]
    assert run.counts()["redactions"] == 0
    assert run.exit_code(0) == 3


def test_under_the_postgres_authority_a_restored_head_is_left_to_the_redaction_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a Postgres restore the redaction replay scrubs a version that is the restored
    head again in place, so no head is read here."""
    from server.code.app.index import repo_registry
    from server.memory.app import restore_reconcile

    monkeypatch.setattr(pg, "enabled", lambda: True)
    looked_up = _live_head_at(monkeypatch, 3)
    replay_redaction = AsyncMock(return_value="redacted")
    monkeypatch.setattr(restore_reconcile, "replay_redaction", replay_redaction)
    monkeypatch.setattr(repo_registry, "read_registry", AsyncMock(return_value=True))
    run = journal_replay._Run("postgres", parse_points([T0.isoformat()]), apply=True, ch=None)
    doc = {"body": {"ids": ["m-1"], "version": 3}, "actor": "alice@example.com"}
    record = journal_replay.Opened(1, "r-1", "memory.redact", "acme", "team", AT, doc)
    assert asyncio.run(run.redaction(record)) == ("applied", "memory m-1 v3: redacted")
    assert looked_up == []
    assert replay_redaction.await_args is not None
    assert replay_redaction.await_args.args[1] == "postgres"


@pytest.mark.parametrize(
    ("authority", "kind", "restored", "status"),
    [
        # Every ClickHouse row is a projection the republication writes again.
        (True, "blacklist.sweep", "clickhouse", "skipped"),
        # A procedure's run ledger, which only the delete's own path retires.
        (True, "memory.delete", "clickhouse", "re-issue"),
        (True, "memory.delete_version", "clickhouse", "re-issue"),
        # A document's datasets go with it.
        (True, "knowledge.delete", "clickhouse", "re-issue"),
        (True, "knowledge.move.source", "clickhouse", "re-issue"),
        # The versions below a masking rewrite, with their parses, anchors and links.
        (True, "knowledge.source.held", "clickhouse", "re-issue"),
        (True, "namespace.attribution_opt_out", "clickhouse", "re-issue"),
        (True, "memory.demote", "clickhouse", "re-issue"),
        (True, "namespace.delete", "clickhouse", "re-issue"),
        # ClickHouse rows alone, after a Postgres restore: the live ClickHouse holds it.
        (True, "skill.delete", "postgres", "skipped"),
        (True, "memory.delete", "postgres", "re-issue"),
        # No Postgres heads to write anything again from.
        (False, "blacklist.sweep", "clickhouse", "re-issue"),
    ],
)
def test_a_removal_with_no_replay_is_skipped_only_where_nothing_is_lost(
    monkeypatch: pytest.MonkeyPatch,
    authority: bool,
    kind: str,
    restored: Literal["clickhouse", "postgres"],
    status: str,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: authority)
    run = journal_replay._Run(restored, parse_points([T0.isoformat()]), apply=True, ch=None)
    record = journal_replay.Opened(1, "r-1", kind, "acme", "team", AT, {})
    assert run.unreplayed(record)[0] == status


def test_what_the_republication_writes_again_carries_a_recording_removal() -> None:
    """Each head the republication writes again carries at least one recording removal
    whole, and names tables the schema holds."""
    schema = tables()
    for head, projected in journal_replay.REPUBLISHED.items():
        carried = [
            kind
            for kind, rule in governance_journal.REMOVAL_PATHS.items()
            if rule.kind == kind and head in rule.tables and journal_replay.republished(rule.tables)
        ]
        assert carried, head
        assert {t.removeprefix("loom.") for t in projected} <= schema, head


def _hold(at: datetime) -> dict[str, Any]:
    """A hold placed: its record names the hold by its key alone."""
    key = {"org": "acme", "namespace": "team", "hold_no": 1}
    body = {"rows": [{"key": key, "fields": {"row": {"set": True}}}]}
    return outbox_row(at, body=body, kind="legal_holds")


def _erase(at: datetime, erasure_id: str, org: str = "acme") -> dict[str, Any]:
    """An erasure's record, under the id its saga gives it."""
    body = {"erasure_id": erasure_id, "scope_type": "user_id", "scope_value": "ada"}
    record_id = governance_journal.erasure_record_id(erasure_id)
    row = outbox_row(at, body=body, kind="erasure.request", record_id=record_id)
    return {**row, "org": org, "namespace": ""}


def test_a_hold_not_made_again_holds_back_the_erasures_of_its_org(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The restored store lacks a hold placed after the point, and an erasure keeps the
    documents a hold names only through the holds it reads. An erasure's receipt carries
    its completion: one recorded before the hold that completed after it, the hold placed
    while it ran, is listed, not run, as is one recorded after it. One of another org
    runs, and so does every one once the restored store holds the hold. The erasure
    ledger's entries carry their completion too: one that completed before the hold runs,
    one that completed after it is listed. A clear runs: a hold covers documents alone."""
    import server.memory.store as memory_repo

    async def bulk_tombstone_scope(**kw: Any) -> dict[str, int]:
        return {"loom.memory": 1}

    monkeypatch.setattr(memory_repo, "bulk_tombstone_scope", bulk_tombstone_scope)
    census = _Census(monkeypatch)
    _Heads(monkeypatch)
    at = T0 + timedelta(minutes=2)
    clear = outbox_row(
        at + timedelta(minutes=3),
        body={"agent": "*", "user_id": "u-1", "before": at.isoformat()},
        kind="memory.clear",
    )
    rows = [
        _erase(at - timedelta(minutes=1), "e-running"),
        _hold(at),
        _receipt("e-running", at + timedelta(seconds=30), requested=at - timedelta(minutes=1)),
        _erase(at + timedelta(minutes=1), "e-after"),
        _receipt("e-after", at + timedelta(seconds=90), requested=at + timedelta(minutes=1)),
        _erase(at + timedelta(minutes=2), "e-other", org="globex"),
        _receipt("e-other", at + timedelta(minutes=3), org="globex"),
        clear,
    ]
    run = _run(_journal(ring, rows))
    assert _replayed(run) == [
        ("legal_holds", "re-issue"),
        ("erasure.request", "re-issue"),
        ("erasure.request", "re-issue"),
        ("erasure.request", "applied"),
        ("memory.clear", "applied"),
    ]
    assert census.replayed == [("e-other", "clickhouse")]
    hold_id = run.report.restrictive[0].record_id
    for held in run.report.restrictive[1:3]:
        assert hold_id in held.detail
        assert f"  {held.kind} {held.record_id}: {held.detail}" in run.report.checklist
    # The journal records every other change: step 2 names the listed ones alone.
    assert "  2. Make again each change listed re-issue below." in run.report.checklist
    assert run.exit_code(0) == 3
    # The erasure ledger's entries are held back the same way.
    ledger = [
        {"id": "l-1", "org": "acme", "scope_type": "user_id", "completed_at": at},
        {
            "id": "l-2",
            "org": "acme",
            "scope_type": "user_id",
            "completed_at": at.replace(tzinfo=None) - timedelta(seconds=1),
        },
        {"id": "l-3", "org": "globex", "scope_type": "user_id", "completed_at": at},
        {"id": "l-4", "org": "acme", "scope_type": "user_id", "completed_at": None},
    ]
    assert [e["id"] for e in run.hold_back(ledger)] == ["l-2", "l-3"]
    assert any(line.startswith("  erasure l-1: legal hold") for line in run.report.checklist)


@pytest.mark.parametrize("apply", [False, True])
def test_a_named_erasure_of_an_org_whose_hold_was_not_made_again_is_listed_for_re_issue(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    """The record of an erasure the reconcile names for a new request, of an org whose
    legal hold the replay did not make again, is listed for re-issue with the hold to
    place first, in a dry run and an apply alike: it is not skipped, nothing is queued
    or run, and the recovery target is not met."""
    census = _Census(monkeypatch)
    _Heads(monkeypatch)
    at = T0 + timedelta(minutes=2)
    rows = [_hold(at), _erase(at + timedelta(minutes=1), "e-1")]
    run = _run(_journal(ring, rows), apply=apply)
    assert asyncio.run(run.prepare("clickhouse")) == 0
    replay = run.replay("clickhouse", apply=apply, ch=None, to_request_again=["e-1"])
    assert asyncio.run(replay) == 0
    hold, erasure = run.report.restrictive
    assert (hold.kind, hold.status) == ("legal_holds", "re-issue")
    assert (erasure.kind, erasure.status, erasure.detail) == (
        "erasure.request",
        "re-issue",
        journal_replay.held_back(run.unplaced, "acme", None),
    )
    assert hold.record_id in erasure.detail
    assert census.requeued == [] and census.replayed == [] and run.erased == []
    assert run.counts() == {"erasures": 0, "open_erasures": 0, "redactions": 0}
    assert run.exit_code(0) == 3


def test_a_ledger_erasure_held_back_lists_its_journal_record_held_back_too(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The replay leaves the journal's record of an erasure the ledger runs to the ledger's
    entry; when an unplaced hold holds that entry back, the report lists the record held
    back with it instead of skipped."""
    census = _Census(monkeypatch)
    _Heads(monkeypatch)
    at = T0 + timedelta(minutes=2)
    run = _run(_journal(ring, [_hold(at), _erase(at + timedelta(minutes=1), "l-1")]))
    assert asyncio.run(run.prepare("clickhouse")) == 0
    assert asyncio.run(run.replay("clickhouse", apply=True, ch=None, from_ledger=["l-1"])) == 0
    assert [r.status for r in run.report.restrictive] == ["re-issue", "skipped"]
    entry = {
        "id": "l-1",
        "org": "acme",
        "scope_type": "user_id",
        "completed_at": at + timedelta(minutes=2),
    }
    assert run.hold_back([entry]) == []
    hold, erasure = run.report.restrictive
    assert erasure.status == "re-issue" and hold.record_id in erasure.detail
    assert census.replayed == []


def test_a_hold_the_run_makes_again_holds_nothing_back(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hold the restored store holds already: the erasure after it runs, and reads it."""
    census = _Census(monkeypatch)
    hold_head = {"org": "acme", "namespace": "team", "hold_no": 1, "state": "active"}

    async def heads(table: str, keys: Any, *, ch: Any) -> dict[tuple[Any, ...], Any]:
        return {governance_replay.key_of(table, hold_head): hold_head}

    async def column_types(table: str, *, ch: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(governance_replay, "heads", heads)
    monkeypatch.setattr(governance_replay, "column_types", column_types)
    at = T0 + timedelta(minutes=2)
    rows = [
        _hold(at),
        _erase(at + timedelta(minutes=1), "e-after"),
        _receipt("e-after", at + timedelta(minutes=2)),
    ]
    run = _run(_journal(ring, rows))
    assert _replayed(run) == [("legal_holds", "held"), ("erasure.request", "applied")]
    assert census.replayed == [("e-after", "clickhouse")]
    assert run.unplaced == [] and run.hold_back([{"id": "l-1", "org": "acme"}])


@pytest.mark.parametrize("kind", ["bucket", "postgres"])
def test_a_receipt_the_batch_holds_twice_keeps_its_first_body(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Fails when a store's append keeps the last row of a record id its batch holds twice:
    a drainer page holding two runs' receipts of one erasure, one id with two completion
    times, appended the second run's, where the outbox, the reconcile and the saga keep the
    first. The journal holds the first body, and the replay reads it: the erasure completed
    before the hold the restore lacks, so the hold does not hold it back."""
    from server.core.governance_journal_store import PostgresStore

    census = _Census(monkeypatch)
    _Heads(monkeypatch)
    at = T0 + timedelta(minutes=2)
    requested = at - timedelta(minutes=1)
    first = _receipt("e-1", at - timedelta(seconds=30), requested=requested)
    second = _receipt("e-1", at + timedelta(seconds=30), requested=requested)
    st: journal_store.JournalStore
    if kind == "postgres":
        JournalPg().install(monkeypatch)
        st = PostgresStore()
    else:
        st = MemoryJournalStore()
    asyncio.run(st.append([genesis_pending(ring, store=kind, coverage_start=COVERED)]))
    rows = [_erase(requested, "e-1"), first, _hold(at), second]
    asyncio.run(st.append([journal_store.Pending.from_row(r) for r in rows]))

    async def receipts() -> list[dict[str, Any]]:
        return [
            await journal_store.open_body(st, r)
            async for r in st.read()
            if r.kind == "erasure.receipt"
        ]

    (held,) = asyncio.run(receipts())
    assert held["body"] == json.loads(first["body"])
    run = _run(st)
    assert _replayed(run) == [("legal_holds", "re-issue"), ("erasure.request", "applied")]
    (entry,) = census.entries
    assert entry["completed_at"] == at - timedelta(seconds=30)
    assert journal_replay.held_back(run.unplaced, "acme", entry["completed_at"]) == ""


# -- Postgres heads ------------------------------------------------------------------------


def test_a_postgres_heads_version_is_an_update_guarded_by_its_version() -> None:
    sql, args = governance_replay.pg_update(
        "loom.namespace_grants",
        {"org": "acme", "namespace": "team", "subject": "ada@example.com"},
        {"revoked_at": T0, "version": 7},
    )
    assert sql == (
        "UPDATE loom.namespace_grants SET revoked_at = $1, version = $2 WHERE org::text = $3 "
        "AND namespace::text = $4 AND subject::text = $5 AND version < $2"
    )
    assert args == [T0, 7, "acme", "team", "ada@example.com"]


def test_a_postgres_heads_versions_are_sent_as_positional_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each planned version is one `UPDATE` on the record's transaction, its values bound
    one per placeholder, as the driver takes them."""
    executed: list[tuple[Any, ...]] = []

    class _Conn:
        async def execute(self, sql: str, *args: Any) -> str:
            executed.append((sql, *args))
            return "UPDATE 1"

    @asynccontextmanager
    async def transaction() -> AsyncIterator[_Conn]:
        yield _Conn()

    monkeypatch.setattr(pg, "transaction", transaction)
    key = {"org": "acme", "namespace": "team", "subject": "ada@example.com"}
    planned = governance_replay.Planned(key, "apply", sets={"revoked_at": T0, "version": 7})
    asyncio.run(governance_replay.write_pg("loom.namespace_grants", [planned, planned]))
    sql, _ = governance_replay.pg_update("loom.namespace_grants", key, planned.sets)
    assert executed == [(sql, T0, 7, "acme", "team", "ada@example.com")] * 2


def test_a_postgres_columns_type_is_read_as_the_clickhouse_type_that_takes_its_value() -> None:
    def col(data_type: str, nullable: bool = False, **kw: Any) -> dict[str, Any]:
        return {
            "data_type": data_type,
            "udt_name": kw.get("udt_name", ""),
            "datetime_precision": kw.get("precision"),
            "is_nullable": "YES" if nullable else "NO",
        }

    assert governance_replay._pg_type(col("timestamp with time zone", precision=0)) == "DateTime"
    assert governance_replay._pg_type(col("timestamp with time zone", True, precision=6)) == (
        "Nullable(DateTime64(6))"
    )
    assert governance_replay._pg_type(col("ARRAY", udt_name="_text")) == "Array(String)"
    assert governance_replay._pg_type(col("boolean")) == "Bool"
    assert governance_replay._pg_type(col("bigint")) == "Int64"
    assert governance_replay._pg_type(col("jsonb")) == "String"


class _PgHeads:
    """Postgres heads under the Postgres authority: the versions each record writes, and
    the mirrors rebuilt."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, types: dict[str, str], *heads: Any) -> None:
        from server.core import pg_code_repos, pg_registry

        self.heads = heads
        self.written: list[tuple[str, list[governance_replay.Planned]]] = []
        self.mirrors: list[str] = []
        monkeypatch.setattr(pg, "enabled", lambda: True)

        async def column_types(table: str, *, ch: Any) -> dict[str, str]:
            return types

        async def read(table: str, keys: Any, *, ch: Any) -> dict[tuple[Any, ...], Any]:
            return {governance_replay.key_of(table, h): h for h in self.heads}

        async def write_pg(table: str, planned: list[governance_replay.Planned]) -> None:
            self.written.append((table, planned))

        async def rebuilt(ch: Any) -> int:
            self.mirrors.append("namespaces")
            return 1

        monkeypatch.setattr(governance_replay, "column_types", column_types)
        monkeypatch.setattr(governance_replay, "heads", read)
        monkeypatch.setattr(governance_replay, "write_pg", write_pg)
        monkeypatch.setattr(pg_registry, "rebuild_mirror", rebuilt)
        monkeypatch.setattr(pg_code_repos, "rebuild_mirror", rebuilt)


def test_a_postgres_restore_writes_the_heads_postgres_holds(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a Postgres restore, a head with the ClickHouse table's key takes the changed
    columns at the version guard, and a mirrored head's mirror is rebuilt; a head keyed
    apart is listed. After a ClickHouse restore Postgres holds them, and nothing is
    written."""
    ns_key = {"org": "acme", "namespace": "team"}
    ns_head = {**ns_key, "active": True, "updated_at": T0 - timedelta(hours=1)}
    disable = outbox_row(
        AT,
        body={"rows": [{"key": ns_key, "fields": {"active": {"old": True, "new": False}}}]},
        kind="namespaces",
    )
    token = outbox_row(
        AT,
        body={"rows": [{"key": {"jti": "t-1"}, "fields": {"row": {"set": True}}}]},
        kind="revoked_tokens",
    )
    store = _journal(ring, [disable, token, _revoke(AT)])
    heads = _PgHeads(monkeypatch, {"active": "Bool", "updated_at": "DateTime"}, ns_head)
    points = parse_points([T0.isoformat()])
    for restored, statuses in (
        ("clickhouse", ["skipped"] * 3),
        ("postgres", ["applied", "re-issue", "re-issue"]),
    ):
        report = journal_replay.new_report(restored, points, apply=True, store=store.kind)
        run = JournalRun(points, report, store)
        assert asyncio.run(run.prepare(restored)) == 0
        assert asyncio.run(run.replay(restored, apply=True, ch=None)) == 0  # type: ignore[arg-type]
        assert [r.status for r in run.report.restrictive] == statuses
    ((table, (planned,)),) = heads.written
    assert table == "loom.namespaces"
    assert planned.sets == {"active": False, "updated_at": T0 + timedelta(minutes=1, seconds=1)}
    assert heads.mirrors == ["namespaces"]
    _, token_out, account_out = run.report.restrictive
    assert token_out.detail == governance_replay.PG_KEYED_APART
    # The service account head holds no version: an update of it would be unguarded.
    assert account_out.detail == governance_replay.PG_NO_VERSION


@pytest.mark.parametrize("table", sorted(t for t, spec in TABLE_KEYS.items() if spec.in_postgres))
def test_a_postgres_head_takes_a_version_only_when_it_holds_its_version_column(
    table: str,
) -> None:
    """An update of a Postgres head is guarded by the table's version column in
    schemas/pg_migrations: a head with none is listed, never written unguarded."""
    held = {name for name, _ in pg_column_lines(table)}
    assert held, f"{table} has no Postgres head in schemas/pg_migrations"
    versioned = governance_replay.version_column(table) in held
    assert (governance_replay.pg_unwritable(table) == "") == versioned
    assert (table in governance_replay.PG_UNVERSIONED) != versioned


# -- the report ----------------------------------------------------------------------------


def test_the_report_is_written_owner_only_to_new_files(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _journal(ring, [_revoke(T0 + timedelta(minutes=1))])
    _Heads(monkeypatch, _sa_head())
    run = _run(store)
    asyncio.run(run.prepare("clickhouse"))
    asyncio.run(run.replay("clickhouse", apply=True, ch=None))
    path = tmp_path / "restore-report.json"
    assert restore_report.refusal(path) == ""
    restore_report.write(run.report, path)
    for written in (path, restore_report.text_path(path)):
        assert stat.S_IMODE(written.stat().st_mode) == 0o600
    doc = json.loads(path.read_text())
    assert doc["format"] == "loom-restore-report"
    assert [r["status"] for r in doc["restrictive"]] == ["applied"]
    text = restore_report.text_path(path).read_text()
    assert "service_accounts" in text and "recovery target: met" in text
    # Ids and kinds, never a value.
    assert "ci-bot" not in path.read_text() + text
    assert restore_report.refusal(path) == f"{path} exists"
    assert restore_report.refusal(tmp_path / "gone" / "r.json") == (
        f"{tmp_path / 'gone'} is not a writable directory"
    )
    with pytest.raises(FileExistsError):
        restore_report.write(run.report, path)
