"""The governance journal's part of `loom reconcile` (`server/cli/restore.py`): after a
restore, before the first served read, verify the journal, append the outbox rows it lacks,
and make again the restrictive changes committed at or after their table group's replay
start that this build can carry, listing every other one for the operator.

Each `--point` is a table group's backup point as `loom backup restore` printed it; a
group's replay start is its point less the write margin (`pg.write_margin()`), and a
record's is that of the groups its tables belong to, every group for an erasure. The
journal is verified from its anchor, the last record appended `ANCHOR_SLACK` before the
earliest replay start, to its head, and every restrictive record after the anchor, and
every widening one from the governance replay start, is opened before anything is applied:
a record of a kind this build does not know refuses (exit 2), and one that fails
verification, or whose month data key was destroyed, stops the run with nothing applied
(exit 4). The outbox is drained only then, restored or not: it holds the changes the
drainer had not appended when the backup was taken or when the workers stopped, which
nothing else makes again in the restored store. Each record is taken from it once, from
its first row, and none the run read from the store the journal followed. A row of a kind
this build does not know refuses the same way. When the journal's coverage starts after
the earliest replay start and its genesis names the store the deployment journalled to
before a change of store, that store is verified from its own anchor through the record
the genesis names, and its records are opened before the journal's own. A journal whose
coverage starts after the earliest replay start all the same, or that holds no genesis,
leaves the recovery target not met: a change in between is in no record. A control or
evidence record (`governance_journal.EVIDENCE_KINDS`) changes nothing and is never made
again; the run reads the erasure receipts among them.

Governed writes run before removals, so holds and revocations are in force before anything
is removed. A selected record is made again in the store that was restored:
- a governed write's record through `governance_replay`, which writes a version only over
  a restored row written before the record and not holding its values, on a ClickHouse
  head or a Postgres head with the ClickHouse table's key and a version column;
- an erasure through `erasure_replay.replay` under its `erasure.receipt`'s requester and
  times, then its residue census on a deployment with no Postgres authority, where a
  speaker erasure finds its decisions again (`discover`) from its preview record; one with
  no receipt did not complete, and is left to the recovery worker (`erasure_replay.requeue`),
  but for one the reconcile names for a new request, which is skipped; a redaction through
  `replay_redaction`; a `memory.clear` through `bulk_tombstone_scope` bounded by the
  clear's time;
- under the Postgres authority after a ClickHouse restore, a removal whose ClickHouse rows
  are all projections the republication rewrites from their Postgres heads (`REPUBLISHED`)
  is carried by it;
- any other is listed `re-issue`: a removal with no replay step here (a delete of a memory
  or a document retires what was derived from it, which only its own path does), a row
  created with its key alone, a Postgres head keyed apart from its record or holding no
  version, with no Postgres authority a redaction of a version that is the restored live
  head again, which a redaction refuses, and a speaker erasure whose preview record is gone
  or too old to copy (`speaker_saga.preview_lost`). The operator makes it again before
  serving, and the recovery target is not met (exit 3).

A legal hold this run does not make again is not in the restored store, and an erasure's
steps keep only the documents the holds they read name: every erasure of the hold's org
that completed after the hold, by its receipt or the erasure ledger's entry, or that holds
no completion time, is listed for the operator instead of run. A hold covers documents
alone, so a redaction or a clear runs.

Each replay runs inside `governance_journal.replaying`, so it journals nothing of its own.
Then every widening change the restored store lacks is listed as an audit event
(`journal_widening`), from the restored rows read once the outbox is drained, before any
step of the reconcile writes to the restored store.
docs/operations/backup-and-recovery.md describes the run, its report and its exit codes.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import sys
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple

from server.cli.restore_report import (
    CensusOut,
    ChainOut,
    GroupPointOut,
    JournalOut,
    RecordOut,
    RestoreReport,
    Source,
    Status,
    Uncovered,
)
from server.core import governance_journal, governance_replay, pg
from server.core import governance_journal_store as journal_store
from server.core.backup_groups import GROUPS, Group, groups_holding
from server.core.ch import query_tag
from server.core.datetimes import as_aware_utc
from server.core.error_summary import error_with_code
from server.core.governance_fields import GOVERNANCE_TABLES, TABLE_KEYS

if TYPE_CHECKING:
    from server.cli.journal_widening import Heads

Restored = Literal["clickhouse", "postgres", "both"]

ERASURE: Final = "erasure.request"
RECEIPT: Final = "erasure.receipt"
REDACTION: Final = "memory.redact"
CLEAR: Final = "memory.clear"
LEGAL_HOLDS: Final = "legal_holds"
# not a setting: the outbox rows one read of this command returns
OUTBOX_PAGE: Final = 5_000
# not a setting: the record ids one `holds` call of this command checks
HOLDS_BATCH: Final = 1_000
CHECKLIST_DOC: Final = "docs/operations/backup-and-recovery.md#the-re-issue-checklist"
NO_STORE: Final = "recovery target not met: no governance journal store"
PG_JOURNAL_RESTORED: Final = (
    "the journal is held in the restored Postgres: a restore of it replays no journal; a "
    "bucket journal store (LOOM_GOVERNANCE_JOURNAL_STORE=bucket) covers it"
)
REISSUE: Final = "a restrictive change this run did not make again: make each one listed again"
JOURNAL_BROKEN: Final = "the governance journal does not verify: no record was replayed"
PREVIEW_LOST: Final = (
    "the preview record the speaker erasure erases by is gone or too old to copy, and the "
    "saga holds no copy of it: preview the person again and erase again"
)
# What a drain that stopped once its append began wrote, by the report's `drain`. The next
# run reads the rows the journal took back as journal records.
_DRAINED: Final[Mapping[str, str]] = {
    "appended": "the outbox rows were appended",
    "append interrupted": "some outbox rows may have been appended",
}
NO_GENESIS: Final = (
    "the governance journal holds no genesis: nothing says from when it covers changes"
)
PREVIOUS_UNREAD: Final = (
    "the journal's genesis names a previous store in a form this build does not read: run "
    "the reconcile of the build that wrote it"
)
PREVIOUS_RESTORED: Final = (
    "the store it followed before then is the restored Postgres, whose journal the restore "
    "took back too"
)
NO_STEP: Final = "this build has no replay of this removal: make it again"
# A record whose body lacks what its replay reads, which only a writer's fault leaves: it
# is listed, never taken as held.
UNREADABLE: Final = "the record holds nothing the replay can read: make the change again"
REDACTED_HEAD: Final = (
    "the redacted version is the restored live head, which a redaction refuses: rewrite or "
    "delete the key, then redact the version again"
)
REPUBLISHED_HEADS: Final = (
    "the republication writes its rows again from their Postgres heads, which hold it"
)
# The ClickHouse tables the reconcile after a ClickHouse restore writes again from each
# Postgres head: the memory rows with their search documents and vectors
# (`restore_reconcile.republish`). A removal whose ClickHouse tables are all among its
# heads' is carried by that; one that reaches another table (a procedure's run ledger) is
# not. A document's chunks live in ClickHouse alone, so no document removal is carried.
REPUBLISHED: Final[Mapping[str, frozenset[str]]] = {
    "pg:loom.memory_current": frozenset(
        {"loom.memory", "loom.memory_embeddings", "loom.memory_vectors"}
    ),
}


# -- points ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class GroupPoint:
    group: Group
    point: datetime  # aware UTC
    assumed: bool = False  # not named: the earliest named point stands in


def _time(raw: str) -> datetime:
    try:
        return as_aware_utc(datetime.fromisoformat(raw))
    except ValueError:
        raise ValueError(f"{raw!r} is not an ISO 8601 time") from None


def parse_points(raw: Sequence[str]) -> list[GroupPoint]:
    """The `--point` values: one bare time for every group, or `<group>=<time>` per group,
    where a group not named takes the earliest named point. Replaying a record against a
    group that was not restored changes nothing (the restored row holds it), so the earlier
    point only makes more again. A time with no offset is UTC."""
    bare: list[datetime] = []
    keyed: dict[Group, datetime] = {}
    for value in raw:
        name, keyed_form, text = value.partition("=")
        if not keyed_form:
            bare.append(_time(value))
            continue
        group = next((g for g in GROUPS if g == name), None)
        if group is None:
            raise ValueError(f"{name!r} is not a table group ({', '.join(GROUPS)})")
        if group in keyed:
            raise ValueError(f"{group} is given twice")
        keyed[group] = _time(text)
    if len(bare) > 1 or (bare and keyed) or not (bare or keyed):
        raise ValueError("give one bare time, or one time per group")
    if bare:
        return [GroupPoint(g, bare[0]) for g in GROUPS]
    first = min(keyed.values())
    return [GroupPoint(g, keyed.get(g, first), g not in keyed) for g in GROUPS]


def earliest(points: Iterable[GroupPoint]) -> datetime:
    return min(p.point for p in points)


def reads_journal(store: str, restored: str) -> bool:
    """Whether a reconcile of `restored` reads and drains the journal held in `store` ('' for
    none): after every restore but one of the Postgres that holds it, which takes the
    journal back too."""
    return bool(store) and not (store == "postgres" and restored == "postgres")


def replay_start(points: Sequence[GroupPoint], group: Group) -> datetime:
    return next(p.point for p in points if p.group == group) - pg.write_margin()


def restored_until(points: Sequence[GroupPoint], group: Group) -> datetime:
    """The latest time a row of the group's restored copy is taken to have been drawn at:
    its point plus the write margin. A row drawn later is taken as written after the
    restore."""
    return next(p.point for p in points if p.group == group) + pg.write_margin()


# -- records --------------------------------------------------------------------------------

Family = Literal["field", "removal", "control", "evidence"]
# The families a replay makes again: a control or an evidence record changes nothing.
CHANGES: Final[frozenset[Family | None]] = frozenset({"field", "removal"})


def family(kind: str) -> Family | None:
    """What a record of `kind` is to this build; None for a kind it does not know."""
    if kind in journal_store.CONTROL_KINDS:
        return "control"
    if kind in governance_journal.EVIDENCE_KINDS:
        return "evidence"
    if f"loom.{kind}" in GOVERNANCE_TABLES:
        return "field"
    rule = governance_journal.REMOVAL_PATHS.get(kind)
    return "removal" if rule is not None and rule.kind == kind else None


def groups_of(kind: str) -> tuple[Group, ...]:
    """The table groups a record of `kind` changes; () for every group. A table that joined
    a second group (`backup_groups.MOVES`) counts both: a restore takes it from either, by
    the layouts its paths name, which the points do not."""
    if family(kind) == "field":
        return groups_holding(f"loom.{kind}")
    rule = governance_journal.REMOVAL_PATHS[kind]
    if governance_journal.ALL in rule.tables:
        return ()
    tables = (t for t in rule.tables if not t.startswith("pg:"))
    return tuple(sorted({g for t in tables for g in groups_holding(t)}))


def cutoff(kind: str, points: Sequence[GroupPoint]) -> datetime:
    """The replay start of a record of `kind`: its groups' earliest, the earliest point's
    for a record that changes every group."""
    groups = groups_of(kind)
    if not groups:
        return earliest(points) - pg.write_margin()
    return min(replay_start(points, g) for g in groups)


@dataclass(frozen=True)
class Opened:
    """A restrictive or widening record with its sealed values opened, from the journal or
    from an outbox row the journal lacks (seq 0)."""

    seq: int
    record_id: str
    kind: str
    org: str
    namespace: str
    committed_at: datetime
    doc: Mapping[str, Any]  # the record: its columns, and its body under `body`
    source: Source = "journal"

    @property
    def body(self) -> Mapping[str, Any]:
        body = self.doc.get("body")
        return body if isinstance(body, Mapping) else {}

    @property
    def groups(self) -> list[Group]:
        return list(groups_of(self.kind))


def used(kind: str) -> bool:
    """Whether the run uses a record of `kind`: a governed write or a removal, which it may
    make again when restrictive and lists when widening (`journal_widening`), and an
    erasure's receipt, which the erasure runs again under. Every other control and evidence
    record changes nothing."""
    return family(kind) in CHANGES or kind == RECEIPT


def selected(record: Opened, points: Sequence[GroupPoint]) -> bool:
    """Whether the run makes `record` again: a change committed from its replay start. An
    evidence record changes nothing, and has no table group."""
    if family(record.kind) == "evidence":
        return False
    return record.committed_at >= cutoff(record.kind, points)


# -- the journal ------------------------------------------------------------------------------


class _Keys:
    """A store's month data keys, each read once, for opening many records."""

    def __init__(self, st: journal_store.JournalStore) -> None:
        self.st = st
        self.keys: dict[str, bytes | None] = {}

    async def existing_data_key(self, period: str) -> bytes | None:
        if period not in self.keys:
            self.keys[period] = await self.st.existing_data_key(period)
        return self.keys[period]


@dataclass
class JournalRun:
    """One reconcile's journal side: its points, its report and the store it reads."""

    points: list[GroupPoint]
    report: RestoreReport
    store: journal_store.JournalStore | None
    read_only: bool = False
    records: list[Opened] = field(default_factory=list)  # restrictive, opened
    widening: list[Opened] = field(default_factory=list)  # widening, opened
    # The ids of the records read from the store the journal followed, which neither the
    # journal nor the outbox gives the run again.
    previous_ids: set[str] = field(default_factory=set)
    # The restored rows the widening records name (`read_widening_heads`); None until read,
    # or when the read failed.
    heads: Heads | None = None
    replays: bool = False  # whether the journal is replayed into the restored store
    erased: list[dict[str, Any]] = field(default_factory=list)  # the erasures run again
    # the erasures and redactions made again or left to the recovery worker, as a restore's
    # record counts them
    tallied: Counter[str] = field(default_factory=Counter)
    unplaced: list[Unplaced] = field(default_factory=list)  # the holds not made again
    uncovered: bool = False  # a change after the earliest replay start may be in no record
    listed: list[str] = field(default_factory=list)  # the changes to make again by hand

    @property
    def kind(self) -> str:
        return self.store.kind if self.store is not None else ""

    def counts(self) -> dict[str, int]:
        """The erasures the replay runs again (with a receipt) or leaves to the recovery
        worker (with none), and the redactions it runs again, as a `restore.reconciled`
        record counts them: an erasure listed for re-issue is in neither."""
        return {k: self.tallied[k] for k in ("erasures", "open_erasures", "redactions")}

    def exit_code(self, code: int) -> int:
        """`code` as the run ends it: 3 for a run that otherwise passed while the recovery
        target is not met."""
        return 3 if code == 0 and not self.report.recovery_target_met else code

    def not_covered(self, reason: str, *, until: datetime | None = None) -> None:
        """A change after the earliest replay start, and before `until` (the run's start
        when None), may be in no record: the recovery target is not met, the report names
        the window, and the checklist names every removal made since."""
        self.report.not_met(reason)
        self.uncovered = True
        self._checklist()
        start = earliest(self.points) - pg.write_margin()
        end = until or self.report.started_at
        self.report.uncovered.append(
            Uncovered(
                start=start,
                end=end,
                what=reason,
                checklist=[
                    f"Re-issue every removal made from {start.isoformat()} to "
                    f"{end.isoformat()} (the re-issue checklist, step 2)."
                ],
            )
        )

    def reissue(self, *lines: str) -> None:
        """`lines` for the operator to make again before serving: the recovery target is
        not met."""
        self.report.not_met(REISSUE)
        self.listed += lines
        self._checklist()

    def _checklist(self) -> None:
        listed = ["Listed re-issue:", *self.listed] if self.listed else []
        steps = checklist_steps(self.points, uncovered=self.uncovered)
        self.report.checklist = [*steps, *listed]

    def no_store(self) -> None:
        """With no journal store: the warning and the re-issue checklist, and the recovery
        target not met."""
        self.not_covered(NO_STORE.removeprefix("recovery target not met: "))
        print(NO_STORE, *self.report.checklist, sep="\n", file=sys.stderr)

    async def prepare(self, restored: str) -> int:
        """Before any step: with no store, the re-issue checklist; else the journal
        verified from its anchor, its restrictive records and its widening records from the
        governance replay start opened, with those of the store it followed when a change
        before the change of store is to be made again, and the windows its coverage
        records leave. 0, or the exit code that stops the run."""
        if self.store is None:
            self.no_store()
            return 0
        if not reads_journal(self.store.kind, restored):
            self.not_covered(PG_JOURNAL_RESTORED)
            print(
                f"loom reconcile: {PG_JOURNAL_RESTORED}",
                *self.report.checklist,
                sep="\n",
                file=sys.stderr,
            )
            return 0
        from server.core.errors import BackendUnavailableError

        try:
            with query_tag("reconcile.journal.verify"):
                code = await _verified(self, self.store, restored)
        except BackendUnavailableError as e:
            return self.unreachable(self.store, e, "was not read")
        self.replays = code == 0
        return code

    def unreachable(
        self, st: journal_store.JournalStore, e: Exception, what: str, done: str = ""
    ) -> int:
        """A store that failed before any record was replayed: exit 2. `done` is what the
        run wrote to the journal before, '' for nothing."""
        self.report.not_met(f"the governance journal store {what}" + (f": {done}" if done else ""))
        after = f"{done}, and no record was replayed; " if done else ""
        print(
            f"loom reconcile: the governance journal store ({st.shown}) {what}: "
            f"{journal_store.reason(e)}; {after}wait for the store, or follow the re-issue "
            "checklist (recovery target not met)",
            file=sys.stderr,
        )
        return 2

    async def drain(self, *, apply: bool, ch: Any) -> int:
        """The outbox rows the journal lacks, from the store that holds the outbox whether
        or not it was restored: restored, it holds the changes the drainer had not appended
        when the backup was taken; not, those it had not appended when every worker
        stopped. The drainer appends them once it starts, but nothing makes their changes
        again in the restored store but this. Appended under the journal lease (`--apply`
        without `--journal-read-only`, into a journal that holds its genesis), and made
        again after the journal's own records either way; a record the run read from the
        store the journal followed is neither. Each record is taken once, by its id
        (`_one_per_record`). Only after the journal verified, so a tampered chain leaves the
        store untouched."""
        where = governance_journal.outbox_store()
        st = self.store
        if not self.replays or st is None or where is None:
            return 0
        from server.core import leases
        from server.core.errors import BackendUnavailableError
        from server.workers import governance_journal_drainer as drainer

        # BackendUnavailableError: the journal store's, and the audit key's an append signs
        # under (`audit_keys.AuditKeyUnavailable`).
        try:
            with query_tag("reconcile.journal.drain"):
                missing = await _missing_rows(st, in_pg=where == "postgres", ch=ch)
                pending = _one_per_record(missing, previous=self.previous_ids)
                for p in pending:
                    kind = str(p.record["kind"])
                    if family(kind) is None or (_restrictive(p) and family(kind) == "control"):
                        print(_unknown("outbox row", p.record_id, kind), file=sys.stderr)
                        return 2
                self.report.drained = dict(Counter(str(p.record["kind"]) for p in pending))
                _count_evidence(self.report, (str(p.record["kind"]) for p in pending))
                # Only into a journal that holds its genesis, which the drainer appends first.
                appends = not self.read_only and await st.head() is not None
                if appends and apply and pending:
                    async with leases.cluster_lease(drainer.LEASE, ttl_s=drainer.LEASE_TTL_S):
                        before = await st.head()
                        # An append writes batch by batch, a bucket object by object: a
                        # failure from here on may leave some of the rows in the journal.
                        self.report.drain = "append interrupted"
                        for i in range(0, len(pending), drainer.APPEND_BATCH):
                            await st.append(pending[i : i + drainer.APPEND_BATCH])
                        self.report.drain = "appended"
                        checked = await journal_store.verify_range(
                            st, first=before.seq + 1 if before else 1
                        )
                    if not checked.ok:
                        return _broken(self, st, checked, _DRAINED["appended"])
                elif appends and not apply:
                    self.report.drain = "to append"
        except BackendUnavailableError as e:
            done = _DRAINED.get(self.report.drain, "")
            return self.unreachable(st, e, "did not take the outbox", done)
        self.records += [
            _pending(p) for p in pending if _restrictive(p) and used(str(p.record["kind"]))
        ]
        self.widening += [_pending(p) for p in pending if not _restrictive(p)]
        return 0

    async def read_widening_heads(self, restored: str, *, ch: Any) -> None:
        """The restored rows the widening records name, read once the outbox is drained and
        before any step writes to the restored store: the source cleanup and the replay
        write versions that would read as holding a lost widening change."""
        from server.cli import journal_widening

        if self.replays:
            listed = (
                r for r in self.widening if journal_widening.in_widening_window(r, self.points)
            )
            self.heads = await journal_widening.read_heads(listed, restored, ch=ch)

    async def replay(
        self,
        restored: Literal["clickhouse", "postgres"],
        *,
        apply: bool,
        ch: Any,
        from_ledger: Iterable[str] = (),
        to_request_again: Iterable[str] = (),
        ledger_redactions: Iterable[tuple[str, int]] = (),
        ahead: Mapping[str, Iterable[Mapping[str, Any]]] | None = None,
    ) -> int:
        """Every selected record made again, or in a dry run listed, then every widening
        change the restored store lacks listed, from the rows `read_widening_heads` read:
        how many failed. `from_ledger` and `ledger_redactions` are the erasures and
        redactions the reconcile's own steps run, which run once, from their richer
        entries. `to_request_again` are the erasures the reconcile names for a new
        request, which nothing runs or leaves to the recovery worker. `ahead` holds, by
        table, the rows an apply writes before its replay (the legal holds written back):
        the listing reads them over the rows read before, and a dry run's replay reads
        them as restored too, so both list what the apply does."""
        from server.cli import journal_widening

        if not self.replays:
            return 0
        brought = {
            (table, governance_replay.key_of(table, row)): dict(row)
            for table, rows in (ahead or {}).items()
            for row in rows
        }
        run = _Run(
            restored,
            self.points,
            apply=apply,
            ch=ch,
            from_ledger=frozenset(from_ledger),
            to_request_again=frozenset(to_request_again),
            ledger_redactions=frozenset(ledger_redactions),
            erased=self.erased,
            unplaced=self.unplaced,
            receipts=receipts(self.records),
            tallied=self.tallied,
            # An apply's replay reads them from the store, which holds them by then.
            ahead={} if apply else brought,
        )
        failed = 0
        for record in sorted((r for r in self.records if selected(r, self.points)), key=_order):
            status, detail = await run.one(record)
            self.report.restrictive.append(_out(record, status, detail))
            print(f"  {record.kind} {record.record_id} seq {record.seq}: {status}")
            failed += status == "failed"
        failed += await run.rebuild_mirrors()
        if reissue := [r for r in self.report.restrictive if r.status == "re-issue"]:
            self.reissue(*(f"  {r.kind} {r.record_id}: {r.detail}" for r in reissue))
        heads = None if self.heads is None else {**self.heads, **brought}
        return failed + await journal_widening.report_widening(
            self, restored, heads, apply=apply, ch=ch
        )

    def hold_back[E: Mapping[str, Any]](self, erasures: Iterable[E]) -> list[E]:
        """The erasure ledger's `erasures` this run may run again: one of an org whose
        legal hold, placed before the erasure completed, this run did not make again would
        delete what the hold keeps, and is listed for the operator instead, as is the
        journal's record of it, which the replay left to the ledger's entry."""
        kept: list[E] = []
        replayed = {out.record_id: out for out in self.report.restrictive}
        for entry in erasures:
            at = as_aware_utc(entry.get("completed_at")) or datetime.now(UTC)
            if why := held_back(self.unplaced, str(entry["org"]), at):
                print(f"  erasure {entry['id']} ({entry['scope_type']}): held back, {why}")
                self.reissue(f"  erasure {entry['id']}: {why}")
                record_id = governance_journal.erasure_record_id(str(entry["id"]))
                if (out := replayed.get(record_id)) is not None:
                    out.status, out.detail = "re-issue", why[:500]
            else:
                kept.append(entry)
        return kept

    @property
    def census_due(self) -> bool:
        """Whether a residue census follows the replay: it ran an erasure, on a deployment
        with no Postgres authority. Under it one store was restored, and a census over the
        other would count what the person wrote after the erasure."""
        return bool(self.erased) and not pg.enabled()

    async def census(self) -> int:
        """The residue census of each erasure the replay ran, when one is due
        (`census_due`): 1 when one finds rows in scope or cannot count."""
        if not self.census_due:
            return 0
        from server.erasure.app import replay as erasure_replay

        found = 0
        for entry in self.erased:
            erasure_id = str(entry["id"])
            try:
                with query_tag("reconcile.journal.census"):
                    rows = sum((await erasure_replay.census(entry)).values())
            except Exception as e:  # noqa: BLE001 — one census's failure must not stop the rest
                print(
                    f"loom reconcile: the erasure residue census of erasure {erasure_id} "
                    f"failed: {error_with_code(e)}; run again",
                    file=sys.stderr,
                )
                found = 1
                continue
            self.report.census.append(CensusOut(erasure_id=erasure_id, rows=rows))
            if rows:
                found = 1
                print(
                    f"loom reconcile: the erasure residue census finds {rows} rows in scope "
                    f"of erasure {erasure_id}; keep every worker off and run again",
                    file=sys.stderr,
                )
        return found


def _count_evidence(report: RestoreReport, kinds: Iterable[str]) -> None:
    """The evidence records among `kinds` added to the report's count of each kind: they
    change nothing, and an erasure's receipt alone is read."""
    counts = Counter(report.evidence)
    counts.update(kind for kind in kinds if family(kind) == "evidence")
    report.evidence = dict(sorted(counts.items()))


def receipts(records: Iterable[Opened]) -> dict[tuple[str, str], Opened]:
    """The erasure receipts among `records`, by org and erasure id. A receipt's id is its
    erasure's, so there is one of each."""
    return {(r.org, str(r.body.get("erasure_id") or "")): r for r in records if r.kind == RECEIPT}


def _unknown(what: str, record_id: str, kind: str) -> str:
    return (
        f"loom reconcile: {what} {record_id} has kind {kind}, which this build does not "
        "know: run the reconcile of the build that wrote it; nothing was applied"
    )


def _broken(
    run: JournalRun,
    st: journal_store.JournalStore,
    checked: journal_store.Verification,
    done: str = "",
) -> int:
    """A record of `st` that fails verification: the report names it, and no record was
    replayed. `done` is what the run wrote before, '' for nothing."""
    chain = ChainOut(
        store=st.shown,
        verified_from=checked.first,
        verified_to=checked.last,
        ok=False,
        broken_seq=checked.broken_seq,
        broken_record=checked.broken_record,
        reason=checked.reason,
        shown_by=checked.shown_by,
    )
    _record_chain(run, st, chain)
    run.report.not_met(JOURNAL_BROKEN)
    after = f"{done}, and no record was replayed" if done else "nothing was applied"
    journal = "governance journal" if st is run.store else f"previous journal store ({st.shown})"
    print(
        f"loom reconcile: {journal} {checked.at} fails verification: {checked.reason}; {after}",
        file=sys.stderr,
    )
    return 4


# The order of a record's source in a replay: the store the journal followed holds every
# record appended before the change of store.
_SOURCES: Final[Mapping[Source, int]] = {"previous journal": 0, "journal": 1, "outbox": 2}


def _order(record: Opened) -> tuple[int, int, datetime, int]:
    """Governed writes before removals, so holds and revocations are in force before a
    removal runs; the records of the store the journal followed, then the journal's, then
    outbox rows; then in journal order, outbox rows by their commit."""
    return (
        family(record.kind) != "field",
        _SOURCES[record.source],
        record.committed_at if record.seq == 0 else datetime.min.replace(tzinfo=UTC),
        record.seq,
    )


def _restrictive(p: journal_store.Pending) -> bool:
    return p.record.get("effect") == "restrictive"


@dataclass(frozen=True)
class Unplaced:
    """A legal hold a record placed or widened that the run did not make again."""

    org: str
    committed_at: datetime
    record_id: str


def held_back(unplaced: Iterable[Unplaced], org: str, completed: datetime | None = None) -> str:
    """Why an erasure of `org` that completed at `completed` is not run, or '': a legal
    hold of the org placed before then is not in the restored store, so the erasure would
    delete the documents the hold keeps. With no completion time, any hold of the org: the
    erasure may have been running when it was placed. A hold covers documents alone, and
    every other removal of a document is listed for the operator anyway. The whole org: an
    erasure reaches every namespace of its org."""
    held = (h for h in unplaced if h.org == org)
    hold = next((h for h in held if completed is None or h.committed_at <= completed), None)
    if hold is None:
        return ""
    return (
        f"legal hold record {hold.record_id} of its org was not made again: place the hold "
        "again, then make this erasure again"
    )


def _out(record: Opened, status: Status, detail: str) -> RecordOut:
    return RecordOut(
        seq=record.seq,
        record_id=record.record_id,
        kind=record.kind,
        org=record.org,
        namespace=record.namespace,
        groups=record.groups,
        committed_at=record.committed_at,
        source=record.source,
        status=status,
        detail=detail[:500],
    )


def _pending(p: journal_store.Pending) -> Opened:
    rec = p.record
    return Opened(
        0,
        p.record_id,
        str(rec["kind"]),
        str(rec["org"]),
        str(rec["namespace"]),
        p.committed_at,
        rec,
        "outbox",
    )


async def _verified(run: JournalRun, st: journal_store.JournalStore, restored: str) -> int:
    """The key history whole, then the records from the anchor to the head (keeping the
    restrictive ones after the anchor and the widening ones from the governance replay
    start), the genesis's coverage, then those records opened, each after the records of
    the store the journal followed (`_previous`) when the genesis names one and a change
    before it is to be made again; then the windows the coverage records leave. 0, else the
    exit code."""
    from server.cli import journal_widening

    report = run.report
    replay_from = earliest(run.points) - pg.write_margin()
    # Through the head object whatever its header says, and an empty journal checked for
    # a first object written over or a genesis whose object is gone.
    checked, kept, _ = await _chain(run, st, replay_from)
    if not checked.ok:
        return _broken(run, st, checked)
    report.chain = _verified_chain(st, checked)
    _count_evidence(report, (r.kind for r in kept))
    head = await st.head()
    if head is None:  # nothing appended yet, not even the genesis
        run.not_covered(NO_GENESIS)
        return 0
    report.journal.last_record_seq = head.seq
    report.journal.last_record_committed_at = head.committed_at
    genesis = await st.genesis()
    body = journal_store.control_body(genesis) if genesis is not None else {}
    start = body.get("coverage_start")
    start = start if isinstance(start, str) else ""
    coverage = await st.coverage()
    note = ""
    named = body.get("previous_store")
    if named and start and journal_store.parse_time(start) > replay_from:
        # A change before the change of store is in the store the journal followed.
        if (followed := _followed(named)) is None:
            print(f"loom reconcile: {PREVIOUS_UNREAD}; nothing was applied", file=sys.stderr)
            return 2
        if not reads_journal(followed.store, restored):
            note = f"; {PREVIOUS_RESTORED}"
        else:
            before = await _previous(run, followed, replay_from)
            if isinstance(before, int):
                return before
            report.journal.previous_store = followed.store
            start, coverage = before.coverage_start, [*before.coverage, *coverage]
            run.previous_ids = {r.record_id for r in before.kept}
            # A record the drainer appended to both stores is counted once.
            ours = {r.record_id for r in kept}
            _count_evidence(report, (r.kind for r in before.kept if r.record_id not in ours))
    report.journal.coverage_start = start
    if not start:
        run.not_covered(NO_GENESIS)
    elif (covered := journal_store.parse_time(start)) > replay_from:
        run.not_covered(
            f"the governance journal covers changes from {start}, after the earliest replay "
            f"start {replay_from.isoformat()}: a change between them is in no record{note}",
            until=covered,
        )
    # The drainer appends the outbox's rows again after a change of store, so a record the
    # store the journal followed holds may be in the journal too: it is read once, from the
    # store that took it first.
    fresh = [r for r in kept if r.record_id not in run.previous_ids]
    code = await _opened(run, st, fresh, report.chain)
    if code == 0:
        journal_widening.coverage(run, coverage)
    return code


class _Followed(NamedTuple):
    """The store a journal's genesis names as the one it followed, and that store's head
    when the genesis was appended."""

    store: journal_store.StoreKind
    seq: int
    record_hash: bytes


def _followed(named: Any) -> _Followed | None:
    """The store and head a genesis's `previous_store` names; None for a form this build
    does not read, a head hash that is no SHA-256 digest among them."""
    if not isinstance(named, Mapping):
        return None
    store, seq, encoded = named.get("store"), named.get("seq"), named.get("record_hash")
    if (
        store not in ("bucket", "postgres")
        or not isinstance(seq, int)
        or seq < 1
        or not isinstance(encoded, str)
    ):
        return None
    try:
        digest = base64.b64decode(encoded, validate=True)
    except binascii.Error:
        return None
    return _Followed(store, seq, digest) if len(digest) == hashlib.sha256().digest_size else None


class _Before(NamedTuple):
    """What the store the journal followed adds to a run: its coverage start, its coverage
    records and the records it kept (`_chain`)."""

    coverage_start: str
    coverage: list[journal_store.StoredRecord]
    kept: list[journal_store.StoredRecord]


async def _previous(run: JournalRun, followed: _Followed, replay_from: datetime) -> _Before | int:
    """The store the journal followed, opened read-only and verified from its own anchor
    through the head the genesis names, its records opened before the journal's own; else
    the exit code. One that does not answer refuses, naming it (exit 2); a chain that ends
    before that head or holds another record there fails verification (exit 4)."""
    from server.core.errors import BackendUnavailableError

    st = journal_store.open_store(followed.store, read_only=True)
    assert st is not None  # a named kind opens
    try:
        checked, kept, last = await _chain(run, st, replay_from, last=followed.seq)
        checked = _at_named_head(checked, last, followed.seq, followed.record_hash)
        if not checked.ok:
            return _broken(run, st, checked)
        run.report.previous_chain = _verified_chain(st, checked)
        genesis = await st.genesis()
        coverage = await st.coverage()
        code = await _opened(run, st, kept, run.report.previous_chain, "previous journal")
    except BackendUnavailableError as e:
        return run.unreachable(st, e, "named as the journal's previous store was not read")
    if code:
        return code
    start = journal_store.control_body(genesis).get("coverage_start") if genesis else ""
    return _Before(start if isinstance(start, str) else "", coverage, kept)


async def _chain(
    run: JournalRun,
    st: journal_store.JournalStore,
    replay_from: datetime,
    *,
    last: int | None = None,
) -> tuple[
    journal_store.Verification, list[journal_store.StoredRecord], journal_store.StoredRecord | None
]:
    """`st` verified from its anchor through record `last` (its head when None): the
    verification, the restrictive records after the anchor and the widening ones from the
    governance replay start, and the last record read."""
    anchor = await journal_store.anchor_seq(st, replay_from)
    if last is not None:
        anchor = min(anchor, last)
    kept: list[journal_store.StoredRecord] = []
    tail: list[journal_store.StoredRecord] = []
    # A widening record before it is in every restored governance table, so none is opened.
    widening_from = replay_start(run.points, "governance")

    def keep(page: Sequence[journal_store.StoredRecord]) -> None:
        kept.extend(
            r
            for r in page
            if r.seq > anchor and (r.effect == "restrictive" or r.committed_at >= widening_from)
        )
        tail[:] = page[-1:]

    checked = await journal_store.verify_range(st, first=anchor, last=last, on_page=keep)
    return checked, kept, (tail[0] if tail else None)


def _at_named_head(
    checked: journal_store.Verification,
    last: journal_store.StoredRecord | None,
    seq: int,
    digest: bytes,
) -> journal_store.Verification:
    """`checked`, unless the chain it verified does not end at the head a genesis names
    (record `seq`, whose note hashes to `digest`): a record missing up to it (gap), or
    another record in its place (prev_hash)."""
    if not checked.ok:
        return checked
    if last is None or last.seq < seq:
        reached = last.seq if last is not None else checked.first - 1
        return journal_store.Verification(False, checked.first, seq, reached + 1, "", "gap")
    if hashlib.sha256(last.note).digest() != digest:
        return journal_store.Verification(
            False, checked.first, seq, seq, last.record_id, "prev_hash"
        )
    return checked


def _verified_chain(
    st: journal_store.JournalStore, checked: journal_store.Verification
) -> ChainOut:
    return ChainOut(store=st.shown, verified_from=checked.first, verified_to=checked.last, ok=True)


def _record_chain(run: JournalRun, st: journal_store.JournalStore, chain: ChainOut) -> None:
    """`chain` as the report's verification of `st`: the journal's store, or the store it
    followed."""
    if st is run.store:
        run.report.chain = chain
    else:
        run.report.previous_chain = chain


async def _opened(
    run: JournalRun,
    st: journal_store.JournalStore,
    records: list[journal_store.StoredRecord],
    verified: ChainOut,
    source: Source = "journal",
) -> int:
    """Each record of `st` the run uses (`used`) opened, before anything is applied: a kind
    this build does not know refuses (exit 2), a destroyed month data key stops the run
    (exit 4). `verified` is the store's verified chain."""
    keys = _Keys(st)
    for record in records:
        if family(record.kind) is None:
            print(_unknown("journal record", record.record_id, record.kind), file=sys.stderr)
            return 2
        if not used(record.kind):
            continue
        try:
            doc = await journal_store.open_body(keys, record)
        except journal_store.DataKeyDestroyed as e:
            broken = verified.model_copy(
                update={
                    "ok": False,
                    "broken_seq": record.seq,
                    "broken_record": record.record_id,
                    "reason": "data_key_destroyed",
                }
            )
            _record_chain(run, st, broken)
            run.report.not_met(f"a record needs the {e.period} data key, which was destroyed")
            print(
                f"loom reconcile: journal record {record.record_id} (seq {record.seq}) needs "
                f"the {e.period} data key, which was destroyed; nothing was applied",
                file=sys.stderr,
            )
            return 4
        opened = Opened(
            record.seq,
            record.record_id,
            record.kind,
            record.org,
            record.namespace,
            record.committed_at,
            doc,
            source,
        )
        (run.records if record.effect == "restrictive" else run.widening).append(opened)
    return 0


async def _missing_rows(
    st: journal_store.JournalStore, *, in_pg: bool, ch: Any
) -> list[dict[str, Any]]:
    """The outbox's rows the journal does not hold, oldest first."""
    from server.core.store import governance_outbox as outbox

    start = datetime.min.replace(tzinfo=UTC)
    cursor = (start, outbox.FIRST_ID)
    missing: list[dict[str, Any]] = []
    while rows := await outbox.read_since(start, cursor, OUTBOX_PAGE, in_pg=in_pg, ch=ch):
        for i in range(0, len(rows), HOLDS_BATCH):
            batch = rows[i : i + HOLDS_BATCH]
            held = await st.holds([r["record_id"] for r in batch])
            missing += [r for r in batch if r["record_id"] not in held]
        cursor = (rows[-1]["committed_at"], rows[-1]["record_id"])
        if len(rows) < OUTBOX_PAGE:
            break
    return missing


def _one_per_record(
    rows: Iterable[Mapping[str, Any]], *, previous: Collection[str]
) -> list[journal_store.Pending]:
    """Each record among the outbox `rows` once, from its first row, as the Postgres outbox
    keeps one: the ClickHouse outbox keeps a row for each write of a record id that every
    attempt shares (`governance_journal.stable_record_id`), which the journal appends once.
    None that `previous` names, which the run read from the store the journal followed."""
    return journal_store.first_of_each(
        journal_store.Pending.from_row(r) for r in rows if str(r["record_id"]) not in previous
    )


def checklist_steps(points: Sequence[GroupPoint], *, uncovered: bool) -> list[str]:
    """The re-issue checklist. Its step 2 is every removal made after the earliest replay
    start when a change since may be in no record (`uncovered`), else only the changes the
    run lists `re-issue`: the journal holds every other one, and the run made it again."""
    at = (earliest(points) - pg.write_margin()).isoformat()
    redo = (
        f"  2. Re-issue every removal made after {at}: each deletion, erasure and revocation "
        "the last audit export records."
        if uncovered
        else "  2. Make again each change listed re-issue below."
    )
    return [
        f"Re-issue checklist ({CHECKLIST_DOC}):",
        "  1. Keep every server and worker stopped.",
        redo,
        f"  3. If an audit-key rotation is recorded after {at} (the last exported evidence "
        "pack or the operator's record), run `loom secrets rotate --audit-key` before "
        "serving.",
        "  4. Run the erasure residue census for each re-issued erasure (`loom "
        "erasure-re-verify`), then serve.",
    ]


# -- replays ----------------------------------------------------------------------------------

RecordOutcome = tuple[Status, str]


@dataclass
class _Run:
    restored: Literal["clickhouse", "postgres"]
    points: list[GroupPoint]
    apply: bool
    ch: Any
    from_ledger: frozenset[str] = frozenset()
    to_request_again: frozenset[str] = frozenset()
    ledger_redactions: frozenset[tuple[str, int]] = frozenset()
    erased: list[dict[str, Any]] = field(default_factory=list)
    unplaced: list[Unplaced] = field(default_factory=list)
    receipts: Mapping[tuple[str, str], Opened] = field(default_factory=dict)
    tallied: Counter[str] = field(default_factory=Counter)
    types: dict[str, dict[str, str]] = field(default_factory=dict)
    # (table, key) -> the version this run planned for the key, which every later entry
    # of the key is planned over (`governance_replay.plan`'s `own`).
    planned: dict[tuple[str, tuple[Any, ...]], governance_replay.Planned] = field(
        default_factory=dict
    )
    pg_written: set[str] = field(default_factory=set)
    registry_read: bool = False
    # A dry run's (table, key) -> the row an apply's step before the replay writes there,
    # which the dry run plans over as restored.
    ahead: Mapping[tuple[str, tuple[Any, ...]], Mapping[str, Any]] = field(default_factory=dict)

    @property
    def memory_store(self) -> Literal["clickhouse", "postgres"]:
        return "postgres" if pg.enabled() else "clickhouse"

    async def one(self, record: Opened) -> RecordOutcome:
        """One record made again; its status and the line that says why. A legal hold's
        record not made again holds back every later erasure of its org."""
        outcome = await self._one(record)
        if record.kind == LEGAL_HOLDS and outcome[0] in ("re-issue", "failed"):
            self.unplaced.append(Unplaced(record.org, record.committed_at, record.record_id))
        return outcome

    async def _one(self, record: Opened) -> RecordOutcome:
        governed = family(record.kind) == "field"
        try:
            with (
                query_tag(f"reconcile.journal.{'field' if governed else 'removal'}"),
                governance_journal.replaying(record.record_id),
            ):
                if governed:
                    return await self.field(record)
                step = _REPLAYS.get(record.kind)
                return await step(self, record) if step is not None else self.unreplayed(record)
        except Exception as e:  # noqa: BLE001 — one record's failure must not strand the rest
            print(f"  failed: {error_with_code(e)}", file=sys.stderr)
            return "failed", error_with_code(e)

    def done(self) -> Status:
        return "applied" if self.apply else "would apply"

    async def field(self, record: Opened) -> RecordOutcome:
        """A governed write's record: each entry planned over the key's row, the restored
        one or the one this run planned before, and one version per key written."""
        table = f"loom.{record.kind}"
        where = governance_replay.head_store(table)
        if where != self.restored:
            return "skipped", f"its head is in {where}, which was not restored"
        if where == "postgres" and (why := governance_replay.pg_unwritable(table)):
            return "re-issue", why
        if table not in self.types:
            self.types[table] = await governance_replay.column_types(table, ch=self.ch)
        plans: list[governance_replay.Planned] = []
        keyed: list[tuple[tuple[Any, ...], Mapping[str, Any]]] = []
        for entry in record.body.get("rows") or ():
            if not isinstance(entry, Mapping):
                plans.append(governance_replay.Planned({}, "re-issue", "the entry is not a row"))
            elif why := _unfit(table, entry, record.org):
                plans.append(
                    governance_replay.Planned(dict(entry.get("key") or {}), "re-issue", why)
                )
            else:
                keyed.append((governance_replay.key_of(table, entry["key"]), entry))
        unread = {k: e["key"] for k, e in keyed if (table, k) not in self.planned}
        found = await governance_replay.heads(table, list(unread.values()), ch=self.ch)
        found |= {k: dict(self.ahead[(table, k)]) for k in unread if (table, k) in self.ahead}
        versions: dict[tuple[Any, ...], governance_replay.Planned] = {}
        for key, entry in keyed:
            own = self.planned.get((table, key))
            planned = governance_replay.plan(
                table,
                entry,
                own.row if own is not None else found.get(key),
                at=record.committed_at,
                types=self.types[table],
                own=own is not None,
            )
            plans.append(planned)
            if planned.outcome != "apply":
                continue
            sets = {**(own.sets if own is not None else {}), **planned.sets}
            if key in versions:  # a later page of this record keeps the record's version
                vcol = governance_replay.version_column(table)
                sets[vcol] = versions[key].sets[vcol]
                planned = replace(planned, row={**(planned.row or {}), vcol: sets[vcol]})
            versions[key] = self.planned[(table, key)] = replace(planned, sets=sets)
        if versions and self.apply:
            if where == "postgres":
                await governance_replay.write_pg(table, list(versions.values()))
                self.pg_written.add(table)
            else:
                rows = [p.row for p in versions.values() if p.row is not None]
                await governance_replay.write(table, rows, ch=self.ch)
        return _summary(plans, self.done())

    async def rebuild_mirrors(self) -> int:
        """The ClickHouse mirror of each Postgres head a replay wrote, rebuilt from the
        head: 1 when one did not."""
        from server.core import pg_code_repos, pg_registry

        # The Postgres heads with a ClickHouse mirror, which a replay's write leaves behind.
        mirrored = {
            "loom.code_repos": pg_code_repos.rebuild_mirror,
            "loom.namespaces": pg_registry.rebuild_mirror,
        }
        failed = 0
        for table, rebuild in mirrored.items():
            if table not in self.pg_written:
                continue
            try:
                rows = await rebuild(self.ch)
            except Exception as e:  # noqa: BLE001 — reported, and the run is run again
                print(
                    f"loom reconcile: the {table} mirror was not rebuilt: {error_with_code(e)}",
                    file=sys.stderr,
                )
                failed = 1
                continue
            print(f"  {table} mirror: rebuilt from the Postgres head ({rows} rows)")
        return failed

    def unreplayed(self, record: Opened) -> RecordOutcome:
        """A removal with no replay of its own: carried by the republication of its
        Postgres heads, outside the restored store, or for the operator."""
        tables = governance_journal.REMOVAL_PATHS[record.kind].tables
        held = {"postgres" if t.startswith("pg:") else "clickhouse" for t in tables}
        if governance_journal.ALL in tables:
            held = {"clickhouse", "postgres"} if pg.enabled() else {"clickhouse"}
        if pg.enabled() and self.restored == "clickhouse" and republished(tables):
            return "skipped", REPUBLISHED_HEADS
        if self.restored not in held:
            return "skipped", "its rows are in a store that was not restored"
        return "re-issue", NO_STEP

    async def erasure(self, record: Opened) -> RecordOutcome:
        """An erasure's record, with its receipt when the journal holds one: run again as
        completed under the receipt's requester and times; with none, the saga did not
        complete, and its entry is left to the recovery worker, but for one the reconcile
        names for a new request, which is skipped. On a deployment with no Postgres
        authority, a speaker erasure finds its decisions again: the restore took back the
        items its saga recorded, which no other store holds. Its saga erases by the
        preview record, so one whose record is gone or too old to copy, with no copy of
        the saga's, is listed for re-issue rather than run or left to the recovery
        worker."""
        from server.erasure.app import replay as erasure_replay
        from server.erasure.app import speaker_saga
        from server.erasure.store.steps_pg import threads_copy_unchecked

        body = record.body
        erasure_id = str(body.get("erasure_id") or "")
        if not erasure_id or not body.get("scope_type"):
            return "re-issue", UNREADABLE
        if erasure_id in self.from_ledger:
            return "skipped", "run from the erasure ledger"
        if "scope_value" not in body:
            return "re-issue", "the record holds the scope by its digest: erase it again"
        receipt = self.receipts.get((record.org, erasure_id))
        entry = erasure_replay.entry_from_journal(
            record.doc, receipt.doc if receipt is not None else None
        )
        completed = entry["completed_at"]
        if why := held_back(self.unplaced, record.org, completed):
            return "re-issue", why
        if erasure_id in self.to_request_again:
            return "skipped", "named by the reconcile for a new request"
        scope_type = entry["scope_type"]
        discover = scope_type == "speaker" and not pg.enabled()
        if discover and await speaker_saga.preview_lost(
            record.org, erasure_id, entry["scope_value"]
        ):
            return "re-issue", PREVIEW_LOST
        self.tallied["erasures" if completed is not None else "open_erasures"] += 1
        point = earliest(self.points)
        if completed is None:
            if self.apply:
                await erasure_replay.requeue(entry, self.restored, point)
            shown = f"erasure {erasure_id} ({scope_type}): no receipt, left to the recovery worker"
            return self.done(), shown
        shown = f"erasure {erasure_id} ({scope_type}{', discover' if discover else ''})"
        if not self.apply:
            return "would apply", shown
        with threads_copy_unchecked():
            status = await erasure_replay.replay(entry, self.restored, point, discover=discover)
        if status != "completed":
            return "failed", f"{shown}: {status}"
        self.erased.append(entry)
        return "applied", shown

    async def redaction(self, record: Opened) -> RecordOutcome:
        from server.memory.app import restore_reconcile

        body = record.body
        memory_id = str((body.get("ids") or [""])[0])
        version = int(body.get("version") or 0)
        if not memory_id or version <= 0:
            return "re-issue", UNREADABLE
        if (memory_id, version) in self.ledger_redactions:
            return "skipped", "run from the redaction records"
        if self.memory_store != self.restored:
            return "skipped", f"memory is in {self.memory_store}, which was not restored"
        if not self.apply:
            if self.memory_store == "clickhouse" and await _live_head(
                record.org, memory_id, version
            ):
                return "re-issue", REDACTED_HEAD
            self.tallied["redactions"] += 1
            return "would apply", f"memory {memory_id} v{version}"
        await self._read_registry()
        actor = str(record.doc.get("actor") or "")
        entry = {
            "org": record.org,
            "memory_id": memory_id,
            "version": version,
            "redaction_reason": f"|{actor}",
        }
        state = await restore_reconcile.replay_redaction(entry, self.memory_store)
        if state == "refused":
            return "re-issue", REDACTED_HEAD
        self.tallied["redactions"] += 1
        return "applied", f"memory {memory_id} v{version}: {state}"

    async def clear(self, record: Opened) -> RecordOutcome:
        import server.memory.store as memory_repo

        body = record.body
        user_id, agent = _axis(body.get("user_id")), _axis(body.get("agent"))
        # `memory.clear` names someone on one axis; a record that names no one would
        # tombstone the whole namespace.
        if all(v in (None, "-") for v in (user_id, agent)):
            return "re-issue", UNREADABLE
        if self.memory_store != self.restored:
            return "skipped", f"memory is in {self.memory_store}, which was not restored"
        try:
            before = datetime.fromisoformat(str(body.get("before")))
        except ValueError:
            return "re-issue", "the record holds no time the clear ran at"
        if not self.apply:
            return "would apply", "rows written before the clear"
        with governance_journal.journalled_by(CLEAR):
            counts = await memory_repo.bulk_tombstone_scope(
                org=record.org,
                namespace=record.namespace,
                user_id=user_id,
                agent=agent,
                written_before=before,
                ch=self.ch,
            )
        done = f"{counts.get('loom.memory', 0)} memory rows tombstoned"
        if left := counts.get("skipped_protected", 0):
            # The record does not say whether a person cleared, whose clear took these too.
            return "re-issue", f"{done}, {left} that only a person changes left"
        return "applied", done

    async def _read_registry(self) -> None:
        """A redaction checks the code registry (`require_registry_read`), which only a
        server's boot reads otherwise."""
        if self.registry_read:
            return
        from server.code.app.index import repo_registry

        if not await repo_registry.read_registry(self.ch):
            raise RuntimeError(repo_registry.REGISTRY_UNREAD_MESSAGE)
        self.registry_read = True


_REPLAYS: Final[Mapping[str, Callable[[_Run, Opened], Awaitable[RecordOutcome]]]] = {
    ERASURE: _Run.erasure,
    REDACTION: _Run.redaction,
    CLEAR: _Run.clear,
}


async def _live_head(org: str, memory_id: str, version: int) -> bool:
    """Whether `version` of `memory_id` is its key's live head, which `memory.redact`
    refuses (`curation.refuses_head`): a dry run's check, which an apply leaves to the
    redaction replay's own."""
    import server.memory.store as memory_repo
    from server.memory.app import curation

    target = await memory_repo.find_history_target(org, memory_id, version)
    if target is None:
        return False
    return curation.refuses_head(await curation.live_head(org, target), version)


def republished(tables: Iterable[str]) -> bool:
    """Whether the republication after a ClickHouse restore writes every ClickHouse table
    of a removal again from the removal's Postgres heads (`REPUBLISHED`)."""
    heads = {t for t in tables if t.startswith("pg:")}
    written = frozenset[str]().union(*(REPUBLISHED.get(h, frozenset()) for h in heads))
    return bool(written) and set(tables) - heads <= written


def _unfit(table: str, entry: Mapping[str, Any], org: str) -> str:
    """Why an entry is never written, or '': its key does not name every key column of its
    table, or its key or the row it carries names another org than its record."""
    key = entry.get("key")
    if not isinstance(key, Mapping) or not key.keys() >= set(TABLE_KEYS[table].names):
        return "the entry's key does not name its table's key"
    fragment = (entry.get("fields") or {}).get("row")
    carried = fragment.get("row") if isinstance(fragment, Mapping) else None
    named = [key, carried] if isinstance(carried, Mapping) else [key]
    if org and any(str(part.get("org", org)) != org for part in named):
        return "the entry names another org than its record"
    return ""


def _axis(value: Any) -> str | None:
    """A clear's agent or user axis: None when it named every one."""
    return None if value in (None, "*") else str(value)


def _summary(plans: Sequence[governance_replay.Planned], done: Status) -> RecordOutcome:
    """A governed write's record by its rows: re-issue when it holds none or one cannot be
    made again, else done when one is written, else held."""
    if not plans:
        return "re-issue", UNREADABLE
    counts = Counter(p.outcome for p in plans)
    reasons = sorted({p.detail for p in plans if p.detail})
    detail = ", ".join(f"{n} {o}" for o, n in sorted(counts.items()))
    if reasons:
        detail += ": " + "; ".join(reasons)
    if counts["re-issue"]:
        return "re-issue", detail
    return (done if counts["apply"] else "held"), detail


def as_report_points(points: Sequence[GroupPoint]) -> list[GroupPointOut]:
    margin = pg.write_margin()
    return [
        GroupPointOut(group=p.group, point=p.point, replay_from=p.point - margin, assumed=p.assumed)
        for p in points
    ]


def new_report(
    restored: Restored,
    points: Sequence[GroupPoint],
    *,
    apply: bool,
    store: Literal["bucket", "postgres", ""],
) -> RestoreReport:
    return RestoreReport(
        restored=restored,
        apply=apply,
        started_at=datetime.now(UTC),
        points=as_report_points(points),
        margin_s=pg.write_margin().total_seconds(),
        journal=JournalOut(kind=store),
    )
