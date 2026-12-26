"""`loom reconcile`: after a restore of ClickHouse or of the Postgres authority, run again
in the restored store what the other records past the restore point, so nothing erased
or redacted after it comes back (docs/operations/backup-and-recovery.md). It then asks
every document vector index to be built again, and searches scan until each is ready. An
applied run ends with a `restore.reconciled` record in the governance outbox.

Run it with every server and worker stopped: nothing it does waits for one, and a live
delivery worker would publish what it holds back before the erasures it predates. It
refuses while a worker reported a pass within two workers-lease terms
(`LOOM_SUPERVISOR_LEASE_TTL_S`, a minute by default), unless `--allow-live`, which it
refuses after a ClickHouse restore, since the bulk republication holds no lease an erasure
waits on, and whenever it replays the governance journal, since a live drainer appends
while the replay reads. After a Postgres restore it also refuses when Postgres holds a
write committed after an erasure it would run again completed, in that erasure's scope, or
its journal dropped a memory write of that scope committed then (`_later_writes`): the
promoted node of a failover holds what the deployment wrote on it before it stopped. After
a Postgres restore it empties `loom.leases`, the workers election's row included: under
`--allow-live` another process can then take the election while its holder still runs
the workers, until that holder's next renewal finds no row (a sixth of the TTL, then the
drain).

`loom restore-cleanup`: after a restore of a ClickHouse-only deployment or of a Loom Lite
directory, end the connected-account and crawl-source authority the restored copy
brought back. `loom reconcile` runs the same cleanup under the Postgres authority, and on
a ClickHouse-only deployment with a governance journal store. Both run the worker-source
step first (`server.knowledge.app.worker_restore`), which removes
again what an owner's deletion removed and refuses a worker row it cannot verify."""

from __future__ import annotations

import argparse
import contextlib
import json
import shlex
import sys
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from server.cli._apply import add_apply_flags
from server.cli._ch import ClickHouseUnreachable, OrgFree, reads, run_connected, writes
from server.core.retirement import unfinished

if TYPE_CHECKING:
    from server.cli.journal_replay import GroupPoint, JournalRun
    from server.cli.restore_report import RestoreReport
    from server.erasure.app.replay import Restored
    from server.knowledge.app.legal_holds_boot import Brought
    from server.knowledge.store.pg_documents import Uncovered

# Under the Postgres authority, the steps `--allow-live` leaves out, each failing the run.
THREADS_NOT_REBUILT_LIVE = (
    "loom reconcile: the conversation thread projection was not rebuilt under "
    "--allow-live; run again with every server and worker stopped"
)
SHARED_NOT_FOLLOWED_LIVE = (
    "loom reconcile: the shared copies' projection was not made to follow their heads under "
    "--allow-live; run again with every server and worker stopped"
)
OFFLOADS_NOT_RECONCILED_LIVE = (
    "loom reconcile: the context offload heads were not reconciled under --allow-live; run "
    "again with every server and worker stopped"
)
TRANSFERS_NOT_ENDED_LIVE = (
    "loom reconcile: the instance transfers the org index does not name for each of their "
    "orgs were not ended under --allow-live; run again with every server and worker stopped"
)
# The conversation state step runs only after the thread projection's rebuild, which waits
# for the erasures, redactions and index reset.
STATES_SKIPPED = "  conversation states: not reconciled, since a step before them failed"


def _add_reconcile_parser(sub: Any) -> None:
    p = sub.add_parser(
        "reconcile",
        help="After a restore, make again in the restored store the restrictive changes "
        "the governance journal holds past each table group's point, listing those it "
        "cannot, and the erasures and redactions the other store records, and (after a "
        "ClickHouse restore under the Postgres authority) republish in bulk every memory "
        "revision ClickHouse may lack, or (after a Postgres restore) delete the head of "
        "each document whose privacy removal is purged. "
        "Every document vector index is then built again, and searches scan until each is "
        "ready. Each widening change the restored store lacks is listed, and an applied run "
        "writes a governance.restore_not_reapplied audit event for each and records its "
        "outcome as the restored store's last_restore row of loom.deployment_config. "
        "Stop every server and worker first. Dry run by default.",
    )
    p.add_argument(
        "--restored",
        choices=["clickhouse", "postgres", "both"],
        required=True,
        help="the store restored from a backup; the other store's records and the governance "
        "journal are run again in it. both is refused: reconcile each store in turn",
    )
    p.add_argument(
        "--point",
        action="append",
        required=True,
        metavar="[GROUP=]TIME",
        help="the restored backup's time (ISO 8601, UTC when no offset): one bare time, or "
        "GROUP=TIME for each table group (governance, memory, content) as loom backup "
        "restore prints them; a group not named takes the earliest named time",
    )
    p.add_argument(
        "--report",
        metavar="FILE",
        help="write the restore report to FILE as JSON and to FILE.txt as text, owner-only; "
        "refused when either exists. Without it the text prints at the end",
    )
    p.add_argument(
        "--journal-read-only",
        action="store_true",
        help="read the governance journal and append nothing to it, as a restore drill "
        "does: the outbox rows it lacks are made again from the rows alone",
    )
    p.add_argument(
        "--allow-live",
        action="store_true",
        help="run although a worker reported a pass within two workers-lease terms "
        "(LOOM_SUPERVISOR_LEASE_TTL_S, a minute by default); refused with --restored "
        "clickhouse, whose bulk republication no erasure waits on, and on a cell "
        "(LOOM_CELL), where the org stop wait does not cover this command's publishes, and "
        "with a bucket governance journal store, whose live drainer appends while the replay "
        "reads. With --restored postgres the emptied lease rows let a second process run the "
        "workers beside the holder until its next renewal",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="print each step's start, end, seconds and rows as one JSON object on stdout, "
        "and the report on stderr",
    )
    add_apply_flags(
        p,
        writes="make again the journal's restrictive changes and the other store's erasures "
        "and redactions, write a governance.restore_not_reapplied audit event for each "
        "widening change the restored store lacks, ask every document vector index to be "
        "built again, publish, and record the run as the restored store's last_restore "
        "row of loom.deployment_config",
    )
    p.set_defaults(func=_cmd_reconcile)


def _add_restore_cleanup_parser(sub: Any) -> None:
    p = sub.add_parser(
        "restore-cleanup",
        help="After a restore of a ClickHouse-only deployment or a Loom Lite directory, end "
        "the connected-account and crawl-source authority the restored copy brought back. "
        "Stop every server and worker first. Dry run by default.",
    )
    add_apply_flags(
        p, writes="stop and purge this deployment's connected accounts and crawl sources"
    )
    p.set_defaults(func=_cmd_restore_cleanup)


def _cmd_restore_cleanup(args: argparse.Namespace) -> int:
    async def _go(ch: Any) -> int:
        await _restore_private_sources(ch, apply=not args.dry_run, restored=None, revoke=True)
        if not args.dry_run:
            print(
                "connected-account and crawl restore cleanup completed; connections and "
                "crawl sources must be registered again"
            )
        return 0

    step = "check" if args.dry_run else "cleanup"
    try:
        return run_connected(_go, org_free=_restore_cleanup_org_free(args))
    except ClickHouseUnreachable as e:  # a SystemExit, which `except Exception` misses
        reason = str(e).strip().removeprefix("✗ ")  # the address tried and the driver's reason
    except Exception as e:  # maintenance errors must not print credentials or stored metadata
        if unfinished(e):
            raise  # the command ran; `loom` prints the shutdown's line and its remedy
        from server.knowledge.app.connected_restore import failure_text

        reason = failure_text(e)
    print(
        f"connected-account or crawl restore {step} failed: {reason}; keep the deployment stopped",
        file=sys.stderr,
    )
    return 1


def _restore_cleanup_org_free(args: argparse.Namespace) -> OrgFree:
    if args.dry_run:
        return reads("plans this deployment's connection and crawl restore cleanup")
    return writes("purges this deployment's restored connection and crawl authority")


def _cmd_reconcile(args: argparse.Namespace) -> int:
    from server.cli import journal_replay
    from server.cli.restore_report import refusal
    from server.core import governance_journal_store as journal_store

    try:
        points = journal_replay.parse_points(args.point)
    except ValueError as e:
        print(f"loom reconcile: --point: {e}", file=sys.stderr)
        return 2
    report_path = Path(args.report) if args.report else None
    if report_path is not None and (why := refusal(report_path)):
        print(f"loom reconcile: --report: {why}", file=sys.stderr)
        return 2
    kind = journal_store.configured()
    report = journal_replay.new_report(args.restored, points, apply=not args.dry_run, store=kind)
    steps: list[StepTime] = []
    if not args.json:
        return _reconcile_reported(args, points, report, report_path, steps)
    # The step times are then the only thing on stdout, and they print when a step raises
    # too: a failed drill still reads the steps before it.
    try:
        with contextlib.redirect_stdout(sys.stderr):
            return _reconcile_reported(args, points, report, report_path, steps)
    finally:
        print(json.dumps({"steps": [asdict(step) for step in steps]}))


def _reconcile_reported(
    args: argparse.Namespace,
    points: list[GroupPoint],
    report: RestoreReport,
    path: Path | None,
    steps: list[StepTime],
) -> int:
    """`loom reconcile` once its report exists. However the run ends, the report is
    written, with the recovery target not met but for exit 0 and 3: a refusal, or a
    connection that failed, as exit 2 (no record was replayed); a step that raised as 1."""
    from server.cli import journal_replay
    from server.cli.hygiene import _bucket_client_installed
    from server.core import governance_journal_store as journal_store
    from server.core import pg

    code = 2
    try:
        if args.journal_read_only and not report.journal.kind:
            print(
                "loom reconcile: --journal-read-only: no governance journal store is configured",
                file=sys.stderr,
            )
            return code
        if args.restored != "clickhouse" and not pg.enabled():
            print(
                f"loom reconcile: --restored {args.restored}: this deployment keeps nothing "
                "in Postgres",
                file=sys.stderr,
            )
            return code
        if not report.journal.kind and not pg.enabled():
            code = _no_record(points, report)
            if code == 3 and not args.dry_run:
                _record_unjournalled(args, report)
            return code
        if not args.dry_run and not _bucket_client_installed():
            return code  # an erasure run again lists the document bucket; it said why
        store = journal_store.open_store(read_only=args.journal_read_only or args.dry_run)
        journal = journal_replay.JournalRun(points, report, store, read_only=args.journal_read_only)

        async def _go(ch: Any) -> int:
            nonlocal code
            code = 1  # a step that raises fails the run
            code = await reconcile(
                args.restored,
                journal_replay.earliest(points),
                apply=not args.dry_run,
                live=args.allow_live,
                ch=ch,
                steps=steps,
                journal=journal,
            )
            return code

        with bulk_deadline(dry_run=args.dry_run):
            return run_connected(_go, org_free=_reconcile_org_free(args))
    finally:
        end_report(report, path, steps, code)


def _no_record(points: list[GroupPoint], report: RestoreReport) -> int:
    """With no journal store and no Postgres authority, nothing records the changes a
    restore loses: the re-issue checklist, exit 3."""
    from server.cli import journal_replay

    if why := _future(max(p.point for p in points)):
        print(f"loom reconcile: refused: {why}", file=sys.stderr)
        return 2
    journal_replay.JournalRun(points, report, None).no_store()
    print(
        "loom reconcile: needs LOOM_STORAGE_AUTHORITY=postgres or a governance journal store "
        "(LOOM_GOVERNANCE_JOURNAL_STORE)",
        file=sys.stderr,
    )
    return 3


def _record_unjournalled(args: argparse.Namespace, report: RestoreReport) -> None:
    """An applied run with nothing that records what the restore lost is still the
    deployment's last restore, which missed its recovery target. A failed connection warns
    as a failed write does: the run's exit stays 3."""
    from server.core.error_summary import error_with_code

    async def _go(ch: Any) -> None:
        await _record_restore(ch, report, 3)

    try:
        run_connected(_go, org_free=_reconcile_org_free(args))
        return
    except ClickHouseUnreachable as e:  # a SystemExit, which `except Exception` misses
        why = str(e).strip().removeprefix("✗ ")
    except Exception as e:  # the run is done; only its readiness note is lost
        if unfinished(e):
            raise
        why = error_with_code(e)
    _not_recorded(why)


def _not_recorded(why: str) -> None:
    """The run is done; only its readiness note is lost."""
    print(
        f"loom reconcile: the last restore was not recorded for readiness: {why}", file=sys.stderr
    )


# What a run that ends with each exit code but 0 and 3 leaves of the recovery target.
_UNMET: dict[int, str] = {
    1: "a step or a record failed, or a census found rows in scope: run it again",
    2: "the run was refused or a store was unreachable: no record was replayed",
    4: "the governance journal does not verify: no record was replayed",
}


def _settle(report: RestoreReport, code: int) -> None:
    """The run's exit `code` leaves the recovery target not met but for 0 and 3."""
    if code not in (0, 3):
        report.not_met(_UNMET.get(code, f"the run ended with exit {code}"))


async def _record_restore(ch: Any, report: RestoreReport, code: int) -> None:
    """The applied run's outcome as the deployment's last restore, which readiness and
    `loom doctor` report while it missed its recovery target. A failed write warns: the
    restore itself is done."""
    from server.core import restore_state
    from server.core.error_summary import error_with_code

    _settle(report, code)
    try:
        await restore_state.record(
            ch,
            at=report.started_at,
            restored=report.restored,
            points={p.group: p.point for p in report.points},
            met=report.recovery_target_met,
            reasons=report.recovery_target_reasons,
        )
    except Exception as e:  # noqa: BLE001 — the restore is done; only its readiness note is lost
        _not_recorded(error_with_code(e))


def end_report(report: RestoreReport, path: Path | None, steps: list[StepTime], code: int) -> None:
    """The report with the steps' times and the run's exit `code`, which leaves the
    recovery target not met but for 0 and 3: written to `path`, else printed."""
    from server.cli.restore_report import StepOut, render_text, write

    _settle(report, code)
    report.steps = [StepOut(**asdict(step)) for step in steps]
    if path is None:
        print(render_text(report), end="")
        return
    write(report, path)
    print(f"restore report: {path} and {path}.txt")


def bulk_deadline(*, dry_run: bool) -> contextlib.AbstractContextManager[None]:
    """An applied reconcile connects inside the bulk statements' deadline, so the driver's
    read timeout covers them too: the republish after a ClickHouse restore, and after a
    Postgres restore the read of the removal entries the rows of every carrying table hold
    (`label_sets.carried_removals`)."""
    if dry_run:
        return contextlib.nullcontext()
    from server.core.ch import statement_timeout
    from server.memory.store.restore_backlog import STATEMENT_TIMEOUT_S

    return statement_timeout(STATEMENT_TIMEOUT_S)


def _future(point: datetime) -> str:
    """Why a restore point is refused for being later than now, or ''."""
    now = datetime.now(UTC)
    if point > now:
        return f"the restore point {point.isoformat()} is later than now ({now.isoformat()})"
    return ""


async def _refusal(
    restored: str,
    point: datetime,
    *,
    live: bool,
    ch: Any,
    store: str = "",
    latest: datetime | None = None,
) -> str:
    """Why the reconcile may not run, or ''. `point` is the earliest restore point and
    `latest` the latest, `store` the governance journal store's kind ('' for none)."""
    from server.cli.journal_replay import reads_journal
    from server.settings import settings

    if why := _future(latest or point):
        return why
    replays = reads_journal(store, restored)
    if replays and live:
        return (
            "--allow-live while the governance journal is replayed: a live drainer appends "
            "while the replay reads"
        )
    if restored == "both" and store == "bucket":
        return (
            "both stores restored: reconcile each store in turn, --restored postgres then "
            "--restored clickhouse, from the older of its restore points; each run makes the "
            "journal's changes again in its store, and the second republishes the heads the "
            "first made them again in"
        )
    if restored == "both":
        return (
            f"both stores restored: erasures and redactions made after {point.isoformat()} "
            "are in neither; issue them again from the audit export, then reconcile each "
            "store from the older of its restore points"
        )
    now = datetime.now(UTC)
    oldest = now - timedelta(days=settings.erasure_ledger_days)
    if not replays and point < oldest:
        return (
            f"the restore point {point.isoformat()} is older than the erasure ledger keeps "
            f"(LOOM_ERASURE_LEDGER_DAYS, back to {oldest.isoformat()}): erasures before then "
            "cannot be run again"
        )
    if live and restored == "clickhouse":
        return (
            "--allow-live with --restored clickhouse: the bulk republication holds no lease "
            "an erasure waits on, so stop every worker and wait two workers-lease terms "
            "(LOOM_SUPERVISOR_LEASE_TTL_S) instead"
        )
    if live and settings.cell:
        return (
            "--allow-live on a cell: the org stop wait does not cover this command's "
            "publishes, so stop every worker and wait two workers-lease terms "
            "(LOOM_SUPERVISOR_LEASE_TTL_S) instead"
        )
    if not live:
        from server.knowledge.app.connected_restore import offline_refusal

        if why := await offline_refusal(ch):
            return why
    from server.knowledge.app import worker_restore
    from server.knowledge.domain.restore import RestoreRefused

    # Checked before anything is held.
    try:
        await worker_restore.check("clickhouse" if restored == "clickhouse" else "postgres", ch)
    except RestoreRefused as e:
        return str(e)
    except Exception:  # noqa: BLE001 — unverified worker history refuses reconcile
        return "source worker history could not be verified"
    if restored == "postgres":
        return await _later_writes(point)
    return ""


async def _later_writes(point: datetime) -> str:
    """Why running again the erasures Postgres lost by a restore to `point` would delete a
    write committed after them, or ''. A restore holds none; the promoted node of a failover
    holds what the deployment committed on it before it stopped."""
    from server.erasure.app import replay as erasure_replay

    found = []
    for entry, count in await erasure_replay.later_writes(point):
        what = "writes the journal dropped" if count is None else f"{count} rows"
        found.append(f"{entry['id']} ({entry['scope_type']}, {what})")
    if not found:
        return ""
    return (
        "Postgres holds writes committed after an erasure it would run again completed, in "
        f"that erasure's scope: {', '.join(found)}. Running it again would delete them, "
        "which no writer asked for. A failover's promoted node took them before the "
        "deployment stopped: restore Postgres to the point from a backup instead. Where the "
        "journal dropped a memory row of the scope (for a user, of any namespace of the org) "
        "dated after the erasure, past its horizon, the writes cannot be counted. A memory "
        "revision committed before the erasure that the journal copied after it (a drop's "
        "carry-forward, a late delivery's among them) counts too once the partition of its "
        "commit hour has dropped; its audit ts shows when it was written "
        "(docs/operations/backup-and-recovery.md, after a Postgres failover)"
    )


async def _private_sources(ch: Any, *, apply: bool, restored: Restored | None, revoke: bool) -> int:
    """The worker-source step and the connected-account and crawl cleanup, or their dry
    run: 0, or 1 with its failure on one line."""
    try:
        await _restore_private_sources(ch, apply=apply, restored=restored, revoke=revoke)
    except Exception as e:  # noqa: BLE001 — a failure is reported on one line, not a traceback
        from server.knowledge.app.connected_restore import failure_text

        step, after = ("cleanup", "; publication remains held") if apply else ("check", "")
        print(
            f"loom reconcile: connected-account or crawl {step} failed: {failure_text(e)}{after}",
            file=sys.stderr,
        )
        return 1
    return 0


async def _restore_private_sources(
    ch: Any, *, apply: bool, restored: Restored | None, revoke: bool
) -> None:
    """The worker-source step, then the connected-account cleanup, then the crawl
    cleanup. `restored` is the store a reconcile restored; None for a cleanup with no
    second store. Without `revoke`, each restored connection ends here alone and no
    provider is asked to revoke its grant (`connected_restore.restore_all`)."""
    from server.knowledge.app import worker_restore
    from server.knowledge.app.connected_restore import restore_all
    from server.knowledge.app.crawl_restore import restore_all as restore_crawls

    await worker_restore.restore_all(
        restored, apply=apply, ch=ch, say=lambda line: print(f"  {line}")
    )
    await restore_all(apply=apply, ch=ch, revoke=revoke)
    await restore_crawls(apply=apply, ch=ch)


async def reconcile(
    restored: str,
    point: datetime,
    *,
    apply: bool,
    live: bool = False,
    revoke: bool = True,
    ch: Any,
    steps: list[StepTime],
    journal: JournalRun | None = None,
) -> int:
    """The command's body; returns its exit code. Each step it runs is added to `steps`, and
    their times print at its end. `point` is the earliest restore point; `journal` the
    governance journal's side of the run, verified and drained before any other step and
    replayed before the other store's erasures (without the Postgres authority, alone). An
    applied run past its refusals, however it ends, is recorded as the deployment's last
    restore. Without `revoke` the connection cleanup asks no provider to revoke a restored
    grant: a restore drill's copy holds the grants production still serves on."""
    latest = max(p.point for p in journal.points) if journal is not None else None
    why = await _refusal(
        restored, point, live=live, ch=ch, store=journal.kind if journal else "", latest=latest
    )
    if why:
        print(f"loom reconcile: refused: {why}", file=sys.stderr)
        return 2
    code = 1  # a step that raises fails the run
    try:
        code = await _reconciled(
            restored,
            point,
            apply=apply,
            live=live,
            revoke=revoke,
            ch=ch,
            steps=steps,
            journal=journal,
        )
        return code
    finally:
        _print_times(steps)
        if apply and journal is not None:
            await _record_restore(ch, journal.report, code)


async def _reconciled(
    restored: str,
    point: datetime,
    *,
    apply: bool,
    live: bool,
    revoke: bool,
    ch: Any,
    steps: list[StepTime],
    journal: JournalRun | None,
) -> int:
    """`reconcile` past its refusals. A drill (`--journal-read-only`) runs under
    `governance_journal.drilling`: no step it runs, the erasures, redactions and its own
    `restore.reconciled` record among them, leaves an outbox row, which a drainer of its
    outbox would append to the journal it reads."""
    from server.core import governance_journal, pg

    store: Restored = "clickhouse" if restored == "clickhouse" else "postgres"
    drill = journal is not None and journal.read_only
    with governance_journal.drilling() if drill else contextlib.nullcontext():
        if journal is not None and (
            code := await _journal_ready(journal, restored, apply, ch, steps)
        ):
            return code
        if store == "postgres" and not await _originals_kept(ch, apply=apply, steps=steps):
            return 2
        if apply:
            code = await _applied(
                store, point, live=live, revoke=revoke, ch=ch, steps=steps, journal=journal
            )
        elif journal is not None and not pg.enabled():
            code = await _journal_alone(journal, apply=False, revoke=revoke, ch=ch, steps=steps)
        else:
            if store == "postgres":
                await _relink_originals(ch, apply=False, steps=steps)
            code = await _reconcile_dry_run(
                store, point, live=live, ch=ch, steps=steps, journal=journal
            )
        return journal.exit_code(code) if journal is not None else code


async def _applied(
    store: Restored,
    point: datetime,
    *,
    live: bool,
    revoke: bool,
    ch: Any,
    steps: list[StepTime],
    journal: JournalRun | None = None,
) -> int:
    """The applied run past its refusals, then its `restore.reconciled` record, written
    however the run ended: after a step that failed, stopped the run or raised too, with
    `completed` false, since the steps before it may have changed a store. A drill's
    record reaches no outbox (`_reconciled`)."""
    from server.core import pg

    tally = _Tally()
    code = 1
    try:
        if journal is not None and not pg.enabled():
            code = await _journal_alone(
                journal, apply=True, revoke=revoke, ch=ch, steps=steps, tally=tally
            )
        else:
            if store == "postgres":
                await _relink_originals(ch, apply=True, steps=steps)
                await _forget_leases(steps)
                await _copy_source_states(ch, steps)
                await _copy_source_registry(ch, steps)
                await _reassert_latch(ch, steps)
                await _rewind_link_cursors(steps)
            code = await _reconcile(
                store,
                point,
                live=live,
                revoke=revoke,
                ch=ch,
                steps=steps,
                tally=tally,
                journal=journal,
            )
    finally:
        mark = await _restore_mark(store, point, tally, completed=code == 0, journal=journal)
    return max(code, mark)


async def _journal_ready(
    journal: JournalRun, restored: str, apply: bool, ch: Any, steps: list[StepTime]
) -> int:
    """The governance journal verified and opened, the outbox drained, then the restored
    rows its widening changes name read: 0, or the exit code that stops the run before
    anything is applied. With no journal to read (no store, or the restored Postgres that
    holds it), the re-issue checklist alone, untimed."""
    from server.cli.journal_replay import reads_journal

    if not reads_journal(journal.kind, restored):
        return await journal.prepare(restored)
    with timed(steps, "journal_verify") as step:
        code = await journal.prepare(restored)
        step.rows = len(journal.records)
    if code:
        return code
    with timed(steps, "journal_drain") as step:
        code = await journal.drain(apply=apply, ch=ch)
        # The outbox records the journal lacked, one per id, not the outbox rows read.
        step.rows = sum(journal.report.drained.values())
    if code:
        return code
    # Before any step writes to the restored store: the source cleanup and the replay write
    # versions that would read as holding a lost widening change.
    with timed(steps, "journal_heads") as step:
        await journal.read_widening_heads(restored, ch=ch)
        step.rows = len(journal.heads or ())
    return 0


async def _journal_alone(
    journal: JournalRun,
    *,
    apply: bool,
    revoke: bool,
    ch: Any,
    steps: list[StepTime],
    tally: _Tally | None = None,
) -> int:
    """Without the Postgres authority no other store records what the restore lost: the
    journal alone, after the connected-account and crawl cleanup `loom restore-cleanup`
    runs, which no restored document may publish before. 0, or 1 when a step or a record
    failed; an applied run counts into `tally` the journal's erasures and redactions
    (`JournalRun.counts`) and the records that failed."""
    with timed(steps, "source_cleanup"):
        failed = await _private_sources(ch, apply=apply, restored=None, revoke=revoke)
    if failed and apply:
        return 1
    replayed = await _journal_replay(journal, "clickhouse", apply=apply, ch=ch, steps=steps)
    if tally is not None:
        tally.listed = journal.counts()
        tally.failed += replayed
    return min(failed + replayed, 1)


async def _journal_replay(
    journal: JournalRun,
    restored: Restored,
    *,
    apply: bool,
    ch: Any,
    steps: list[StepTime],
    erasures: Sequence[Mapping[str, Any]] = (),
    to_request_again: Sequence[Mapping[str, Any]] = (),
    redactions: Sequence[Mapping[str, Any]] = (),
    ahead: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
) -> int:
    """The journal's restrictive records made again (listed in a dry run), then each
    widening change the restored store lacks listed with its audit event, both over the
    rows `ahead` an apply writes first, then the erasure residue census: how many failed,
    the census's residue counting one. The record of an erasure in `erasures` (the
    ledger's) or in `to_request_again` (those the reconcile names for a new request) is
    skipped."""
    if not journal.replays:
        return 0
    with timed(steps, "journal_replay") as step:
        failed = await journal.replay(
            restored,
            apply=apply,
            ch=ch,
            from_ledger=[str(e["id"]) for e in erasures],
            to_request_again=[str(e["id"]) for e in to_request_again],
            ledger_redactions=[(str(r["memory_id"]), int(r["version"])) for r in redactions],
            ahead=ahead,
        )
        step.rows = len(journal.report.restrictive)
    if apply and journal.census_due:
        with timed(steps, "journal_census") as step:
            failed += await journal.census()
            step.rows = len(journal.report.census)
    return failed


async def _originals_kept(ch: Any, *, apply: bool, steps: list[StepTime]) -> bool:
    """Whether the bucket walk would keep every document original, checked before the run
    changes anything: False, the reconcile refused, while the catalog's first-boot copy
    has not passed and the bucket holds an original no ClickHouse row holds; a dry run
    counts those. With no bucket, True."""
    from server.knowledge.app import originals_restore
    from server.settings import settings

    if not settings.document_s3_bucket:
        return True
    with timed(steps, "originals_check") as step:
        step.rows = unnamed = await originals_restore.unnamed_in_bucket(ch)
    if unnamed and apply:
        print(
            f"loom reconcile: refused: the bucket holds {unnamed} object(s) of originals "
            "no ClickHouse loom.document_blobs row holds, and this Postgres has not passed "
            f"the first boot's {originals_restore.CATALOG_STEP} step: a boot would copy "
            "no catalog row for them and the sweep would delete them. Restore Postgres "
            "from a backup taken after the first boot under this release",
            file=sys.stderr,
        )
        return False
    if not apply:
        print(f"  objects in the bucket of originals no ClickHouse row holds: {unnamed}")
    return True


async def _relink_originals(ch: Any, *, apply: bool, steps: list[StepTime]) -> None:
    """The catalog rows relinked to their moved originals, or with no `apply` counted
    (`originals_restore.relink`). With no bucket, nothing."""
    from server.knowledge.app import originals_restore
    from server.settings import settings

    if not settings.document_s3_bucket:
        return
    with timed(steps, "originals") as step:
        step.rows = await originals_restore.relink(apply=apply, ch=ch)
    verb = "relinked" if apply else "to relink"
    print(f"  catalog rows {verb} to their moved originals: {step.rows}")


async def _forget_leases(steps: list[StepTime]) -> None:
    """No process holds a lease across a Postgres restore (`leases.RowLease`)."""
    from server.core import leases

    with timed(steps, "leases"):
        await leases.forget_rows_after_restore()
    print("lease rows: emptied; tokens continue above any drawn before the restore")


async def _copy_source_states(ch: Any, steps: list[StepTime]) -> None:
    """The copy of the document sources' sync rows into Postgres, before anything reads or
    erases them: after a restore to before the copy ended, it runs again."""
    from server.knowledge.app import source_states_boot

    with timed(steps, "source_states") as step:
        step.rows = await source_states_boot.copy_at_boot(ch)
    print(f"source sync states: {step.rows} copied from ClickHouse")


async def _copy_source_registry(ch: Any, steps: list[StepTime]) -> None:
    """The first boot's copies of the document-source registry, its push setups and the
    mirrors, before anything reads them: after a restore to before one passed, it runs
    again."""
    from server.erasure.store import org_deletions
    from server.knowledge.app import sources_boot

    with timed(steps, "source_registry") as step:
        step.rows = await sources_boot.copy_after_restore(ch, org_deletions.past_batches)
    print(f"source registry: {step.rows} rows copied from ClickHouse")


async def _source_requests(after: datetime, *, apply: bool, ch: Any, steps: list[StepTime]) -> None:
    """After a Postgres restore, a full listing for each source ClickHouse shows changed
    since `after`, whose full request the restore lost; the dry run counts them."""
    from server.knowledge.app import restore_reconcile as knowledge_reconcile

    with timed(steps, "source_requests") as step:
        step.rows = await knowledge_reconcile.request_full_listings(after, apply=apply, ch=ch)
    verb = "full listings requested" if apply else "full listings to request"
    print(f"  sources changed since {after.isoformat()}, {verb}: {step.rows}")


async def _purged_heads(ch: Any, *, apply: bool, steps: list[StepTime]) -> bool:
    """After a Postgres restore, the head of each document whose privacy removal record
    reads `purged` deleted with its deliveries, its published copies and its source's
    content key, and taken from its org's document count
    (`restore_reconcile.delete_purged_heads`): the record is in ClickHouse, which the
    restore left as it was. The dry run counts the heads. Either names, after the count,
    the first twenty heads its commit time alone matched, each at the address of a record
    that holds no version of the head its removal read, and counts the rest
    (`_time_matched_lines`). False, with the failure printed, when the heads were not all
    deleted or counted; then nothing else runs."""
    from server.core import governance_journal
    from server.knowledge.app import restore_reconcile as knowledge_reconcile

    with (
        timed(steps, "purged_heads") as step,
        governance_journal.not_journalled("knowledge.document_purge"),
    ):
        found = await _run_entry(knowledge_reconcile.delete_purged_heads(ch, apply=apply))
        if found == "failed":
            left = "all deleted" if apply else "counted"
            print(
                f"loom reconcile: the heads of purged documents were not {left}; run again",
                file=sys.stderr,
            )
            return False
        step.rows = found.heads
    verb = "deleted" if apply else "to delete"
    print(f"  heads of documents whose privacy removal is purged, {verb}: {found.heads}")
    for line in _time_matched_lines(found.by_time, found.more_by_time):
        print(line)
    return True


def _time_matched_lines(heads: Sequence[tuple[str, str, str]], more: int) -> list[str]:
    """One line for each of `heads` (org, namespace, source address), the heads of the
    count above them that no purged record names by the document id they carry: each is
    at the address of a record that holds no version of the head its removal read, was
    committed before that record entered `purged`, and ClickHouse holds no
    row of the address at or above its version. A document written at such an address
    between the removal and the purge, whose delivery ClickHouse has not taken, is among
    them. Then how many `more` there are."""
    lines = [
        f"    matched by its commit time alone: org {org}, namespace {ns}, source_uri {uri}"
        for org, ns, uri in heads
    ]
    if more:
        lines.append(f"    and {more} more matched by their commit time alone")
    return lines


async def _carried_removals(steps: list[StepTime]) -> None:
    """After a Postgres restore, each removal entry a ClickHouse row carries is stored in
    the restored summary again (`restore_reconcile.record_carried_removals`): ClickHouse
    keeps the rows published after the point, which the summary must hide as written."""
    from server.memory.app import restore_reconcile
    from server.memory.app.provenance import writer_actor

    with timed(steps, "label_removals") as step:
        step.rows = await restore_reconcile.record_carried_removals(actor=writer_actor())
    print(f"  removal entries ClickHouse rows carry, held by the summary: {step.rows}")


async def _records(after: datetime, *, apply: bool, ch: Any, steps: list[StepTime]) -> None:
    """After the erasures, the record projection's active keyed records made the heads
    over the keys written since `after`; the dry run counts them."""
    from server.memory.app import records_boot

    with timed(steps, "records") as step:
        sent, closed = await records_boot.reconcile_after_restore(after, apply=apply, ch=ch)
        step.rows = sent + closed
    verbs = ("sent again", "closed") if apply else ("to send again", "to close")
    print(f"  record heads {verbs[0]}: {sent}; projection records {verbs[1]}: {closed}")


async def _reassert_latch(ch: Any, steps: list[StepTime]) -> None:
    """A Postgres restore takes back a knowledge mirror latch set after its point
    (`server.knowledge.app.latch_boot`)."""
    from server.knowledge.app import latch_boot

    with timed(steps, "mirror_latch"):
        if await latch_boot.reassert_after_restore(ch):
            print("knowledge mirror latch: set, since a mirror's documents may remain")
        else:
            print("knowledge mirror latch: as restored; no mirror is live or left documents")


async def _rewind_link_cursors(steps: list[StepTime]) -> None:
    """The code-link cursors above their namespace's restored generation are deleted, each
    namespace's rescan written first (`code_link_cursors.rewind_after_restore`)."""
    from server.memory.app import code_link_cursors

    with timed(steps, "link_cursors") as step:
        step.rows = await code_link_cursors.rewind_after_restore()
    print(f"code-link cursors above their restored generation: {step.rows} deleted, rescanned")


def _counted_from(point: datetime) -> datetime:
    """Where the revisions and redactions a restore lost are counted from:
    `pg.write_margin()` before the point, since one could draw its time before the point
    and commit after it, and running either again changes nothing else. Erasures count from
    the point alone: every step of one ran before its completion, so one completed before
    the point is in the restored store, and running it again would delete what the user
    wrote after it."""
    from server.core import pg

    return point - pg.write_margin()


async def _reconcile_dry_run(
    store: Restored,
    point: datetime,
    *,
    live: bool,
    ch: Any,
    steps: list[StepTime],
    journal: JournalRun | None = None,
) -> int:
    """What the applied run past the steps of one store (`_reconcile`) would do, listed;
    its exit code."""
    after = _counted_from(point)
    erasures, still_open, to_request_again, redactions, _indexes = await _listed(
        store, point, after, steps
    )
    if store == "clickhouse":
        await _print_republication(after)
    await _documents_dry_run(store, after, ch, steps)
    return await _dry_run(
        ch,
        store,
        after,
        live=live,
        steps=steps,
        journal=journal,
        erasures=erasures,
        still_open=still_open,
        to_request_again=to_request_again,
        redactions=redactions,
    )


async def _reconcile(
    store: Restored,
    point: datetime,
    *,
    live: bool,
    revoke: bool,
    ch: Any,
    steps: list[StepTime],
    tally: _Tally,
    journal: JournalRun | None = None,
) -> int:
    """The applied run past the steps of one store, which counts into `tally` for its
    record (`_applied`)."""
    from server.memory.app import restore_reconcile

    after = _counted_from(point)
    erasures, still_open, to_request_again, redactions, indexes = await _listed(
        store, point, after, steps
    )
    if store == "clickhouse":
        await _print_republication(after)
    tally.listed = {
        "erasures": len(erasures),
        "open_erasures": len(still_open),
        "redactions": len(redactions),
    }
    from server.code.app.index import repo_registry

    await _code_repos_mirror(ch, steps)
    # A redaction checks the code registry (`require_registry_read`), which only a
    # server's boot reads otherwise.
    if not await repo_registry.read_registry(ch):
        print(f"loom reconcile: refused: {repo_registry.REGISTRY_UNREAD_MESSAGE}", file=sys.stderr)
        return 2
    await _access_heads(ch, steps)
    # Held first: nothing republished lands before the erasures it predates run.
    past = await _hold_documents(after, ch, steps) if store == "clickhouse" else []
    # Connection cleanup is fail-fast: no restored document may publish with
    # retained provider authority, even when an unrelated erasure replay can retry.
    with timed(steps, "source_cleanup"):
        if await _private_sources(ch, apply=True, restored=store, revoke=revoke):
            return 1
    if store == "postgres":
        await _source_requests(after, apply=True, ch=ch, steps=steps)
    # Each fails the run: the heads of purged documents deleted, then the refusal rows
    # copied back.
    if store == "postgres" and not (
        await _purged_heads(ch, apply=True, steps=steps)
        and await _copy_refusals_back([*erasures, *still_open], point, steps)
    ):
        return 1
    # Before the erasures: a replay runs beside the legal holds the restored store holds.
    if (holds := await _legal_holds(ch, store, apply=True, steps=steps)) is None:
        return 1
    unfinished = 0
    if journal is not None:
        # Before the ledger's erasures, so the holds and revocations it makes again are in
        # force first, and one of an org whose hold it could not make again is held back.
        # Its own records of the ledger's erasures and redactions are skipped: those run
        # from the ledger's richer entries. So is its record of an erasure named for a new
        # request, which nothing runs. Before anything is published again.
        unfinished = await _journal_replay(
            journal,
            store,
            apply=True,
            ch=ch,
            steps=steps,
            erasures=[*erasures, *still_open],
            to_request_again=to_request_again,
            redactions=redactions,
            ahead={"loom.legal_holds": holds.rows},
        )
        tally.failed += unfinished
        erasures = journal.hold_back(erasures)
    # Counted as they go, so the restore's record has them however the run ends.
    unfinished += await _erasures(ch, store, point, erasures, still_open, steps, tally)
    tally.failed += await _index_reset(steps, journal, indexes)
    if store == "clickhouse":
        # After the erasures: a row republished before one ran would be deleted with it.
        await _republish(after, ch, steps, held=not unfinished, past=past)
    else:
        await _carried_removals(steps)
    await _records(after, apply=True, ch=ch, steps=steps)
    with timed(steps, "redactions") as step:
        step.rows = len(redactions)
        for entry in redactions:
            state = await _run_entry(restore_reconcile.replay_redaction(entry, store))
            print(f"  redaction {entry['memory_id']} v{entry['version']}: {state}")
            tally.failed += state == "failed"
    if store == "clickhouse":
        await _reopen_org_deletions(point, steps)
    failed = tally.failed
    if failed:
        print(
            f"loom reconcile: {failed} of the journal's records, the erasures, the redactions "
            "and the index reset did not complete; run again",
            file=sys.stderr,
        )
    # A head queued after a failed erasure or redaction would publish what it left.
    if store == "postgres" and not failed:
        await _documents_ahead(after, ch, steps, apply=True)
    shared = 0 if failed else await _shared_heads(ch, store, live=live, steps=steps)
    offloads = 0 if failed else await _context_offloads(ch, store, live=live, steps=steps)
    conversations = await _conversations(ch, store, after, failed=failed, live=live, steps=steps)
    # Last, whether or not an erasure failed: the org index alone decides which jobs stay.
    return max(
        shared,
        offloads,
        conversations,
        await _transfers(ch, store, apply=True, live=live, steps=steps),
    )


async def _documents_dry_run(
    store: Restored, after: datetime, ch: Any, steps: list[StepTime]
) -> None:
    """What the applied run's document steps would do, read without a write: after a
    ClickHouse restore the heads it holds behind and those past the restore horizon, after
    a Postgres restore the heads ClickHouse holds a newer row of."""
    from server.knowledge.app import restore_reconcile as knowledge_reconcile

    if store == "clickhouse":
        behind = await knowledge_reconcile.hold_documents_behind(ch, apply=False)
        _print_past_horizon(await knowledge_reconcile.past_horizon(after, behind.uncovered, ch))
    else:
        await _documents_ahead(after, ch, steps, apply=False)


async def _hold_documents(after: datetime, ch: Any, steps: list[StepTime]) -> list[Uncovered]:
    """Hold for publication each head committed since `after` and each ClickHouse holds at
    an older version: the heads it could not hold, their text past the restore horizon."""
    from server.knowledge.app import restore_reconcile as knowledge_reconcile

    # No rows: a head held both from `after` and as a head behind counts twice.
    with timed(steps, "hold"):
        knowledge = await knowledge_reconcile.hold(after, ch)
        behind = await knowledge_reconcile.hold_documents_behind(ch)
        print(
            f"  knowledge heads held for publication: {knowledge} committed since, "
            f"{behind.held} ClickHouse holds at an older version"
        )
        past = await knowledge_reconcile.past_horizon(after, behind.uncovered, ch)
        _print_past_horizon(past)
        # A document's chunks live in ClickHouse alone: the restore lost those of every
        # live head held here, which `loom rechunk` cuts again from the stored text, and
        # for an uploaded file a new ingest of its original.
        for line in _held_source_lines(await knowledge_reconcile.held_sources()):
            print(line)
    return past


@dataclass(slots=True)
class _Tally:
    """What an applied run's `restore.reconciled` record counts, filled in as its steps
    run: the erasures it listed to run again, the open ones it left to the recovery worker
    and the redactions (None until it lists them; with no other store, the journal's,
    `JournalRun.counts`), and how many of those, the journal's records made again and the
    index reset did not complete."""

    listed: dict[str, int] | None = None
    failed: int = 0


async def _restore_mark(
    store: Restored,
    point: datetime,
    tally: _Tally,
    *,
    completed: bool,
    journal: JournalRun | None = None,
) -> int:
    """The applied run's `restore.reconciled` governance record, ids and counts only: the
    store restored and its point, the run's `tally`, whether every step completed, the
    journal's head when the run verified it (`journal_head`, None when it read no
    journal), when the run ended and the audit key's note over its run, point and end
    (`_signed`). Written at the end, so the journal shows the restore after the outbox
    rows the run drained, which predate it, and before the checkpoints the audit verifier
    seals again after the point; `loom compliance verify-chain` takes a window sealed
    again after it as restored. A drill (`--journal-read-only`) signs and writes none, as
    `reconcile` keeps its records out of the outbox: a drainer that appended it to the
    journal it read would let verify-chain take a window of the deployment sealed again
    as restored. 0, or 1 with the refusal printed."""
    from server.core import governance_journal
    from server.core.datetimes import iso_utc_ms
    from server.core.errors import GovernanceOutboxUnavailable
    from server.erasure.app.replay import REPLAY_ACTOR

    if journal is not None and journal.read_only:
        return 0
    run_id, ended = str(uuid.uuid4()), datetime.now(UTC)
    note, kid = await _signed(run_id, point, ended)
    change = governance_journal.evidence_change(
        "restore.reconciled",
        run_id,
        filed_on="deployment",
        body={
            "run_id": run_id,
            "points": [[store, iso_utc_ms(point)]],
            "listed": tally.listed,
            "failed": tally.failed,
            "completed": completed,
            "journal_head": (journal.report.journal.last_record_seq or None) if journal else None,
            "reconciled_at": iso_utc_ms(ended),
            "note": note,
            "key_id": kid,
        },
        actor=REPLAY_ACTOR,
    )
    try:
        await governance_journal.record(change)
    except GovernanceOutboxUnavailable:
        print(
            "loom reconcile: the governance outbox refused the restore's record; run again",
            file=sys.stderr,
        )
        return 1
    return 0


async def _signed(run_id: str, point: datetime, ended: datetime) -> tuple[str, str]:
    """The restore record's note and its key: the audit key's signature over the run, the
    point and the run's end (`audit_chain.mark_text`). The outbox takes a record from any
    writer, so `loom compliance verify-chain` takes a window sealed again as restored only
    after a record so signed, and only for a record of the window committed between that
    point and that end. ('', '') with a line printed when the key does not sign: the
    record is written, and verify-chain takes no window sealed again after it as
    restored. The line names the cause and its remedy (`_unsigned_remedy`)."""
    from server.insights.app import audit_signing
    from server.insights.domain import audit_chain as chain

    text = chain.mark_text(run_id, chain.epoch(point), chain.epoch(ended))
    try:
        return await audit_signing.sign(text)
    except audit_signing.AuditKeyUnavailable as e:
        print(
            f"loom reconcile: the audit key did not sign the restore's record ({e}): `loom "
            "compliance verify-chain` takes no window sealed again after the point as "
            f"restored. {_unsigned_remedy(e)}",
            file=sys.stderr,
        )
        return "", ""


def _unsigned_remedy(e: Exception) -> str:
    """What gets a restore record signed after `e`. A key the journal's key history was
    read and does not list yet, or marks rotated for compromise, signs nothing until the
    drainer, a worker of the deployment, records a rotation. Otherwise a store did not
    answer or the key did not open, and a run again signs; a signed record of a later run
    excuses only the windows sealed again after it, so that run comes before the
    deployment starts."""
    from server.core.errors import BackendUnavailableError
    from server.insights.app import audit_signing

    if isinstance(e, audit_signing.KeyNotInHistory) and not isinstance(
        e.__cause__, BackendUnavailableError
    ):
        return (
            "The key signs only once the drainer, a worker of the deployment, records a "
            "rotation (to a new key from `loom secrets rotate --audit-key` after a "
            "compromise): the windows sealed again before the next signed restore record "
            "then read `journal_rewrite`"
        )
    return "Run `loom reconcile --apply` again before starting the deployment"


async def _transfers(
    ch: Any, store: Restored, *, apply: bool, live: bool, steps: list[StepTime]
) -> int:
    """After a Postgres restore, each instance transfer job that names an org the org index
    holds no row of that transfer for is ended (`transfers_restore`), or counted by the dry
    run: 0, or 1 with its failure printed or when `--allow-live` skips the ending."""
    from server.core import pg

    if store != "postgres" or not pg.enabled():
        return 0
    if apply and live:
        # A transfer queued under the comparison has its job before its index rows.
        print(TRANSFERS_NOT_ENDED_LIVE, file=sys.stderr)
        return 1
    with timed(steps, "transfers") as step:
        found = await _run_entry(_unindexed_transfers(ch, apply=apply))
        if found == "failed":
            state = "ended" if apply else "counted"
            print(f"loom reconcile: instance transfers not {state}; run again", file=sys.stderr)
            return 1
        step.rows = len(found.ids)
        verb = "ended" if apply else "to end"
        print(
            "  instance transfers the org index does not name for each of their orgs, "
            f"{verb}: {step.rows}"
        )
        for transfer_id in found.unparsed:  # the id alone: a map names subjects
            print(f"    among them, with a map that does not parse: {transfer_id}")
    return 0


async def _unindexed_transfers(ch: Any, *, apply: bool) -> Any:
    """The transfers `transfers_restore.unindexed` finds, each ended when `apply` as an
    erasure's step ends one, under the path that records an erasure's removals."""
    from server.core import governance_journal
    from server.core.ch import sequential_reads
    from server.core.ch_params import chunks
    from server.erasure.store import steps_ledgers
    from server.identity.app import transfers_restore

    found = await transfers_restore.unindexed(ch)
    if apply:
        with sequential_reads(), governance_journal.journalled_by("erasure.request"):
            for ids in chunks(found.ids):
                await steps_ledgers.end_instance_transfers(ids, ch=ch)
    return found


async def _dry_run(
    ch: Any,
    store: Restored,
    after: datetime,
    *,
    live: bool,
    steps: list[StepTime],
    journal: JournalRun | None = None,
    erasures: Sequence[Mapping[str, Any]] = (),
    still_open: Sequence[Mapping[str, Any]] = (),
    to_request_again: Sequence[Mapping[str, Any]] = (),
    redactions: Sequence[Mapping[str, Any]] = (),
) -> int:
    """What a dry run lists past the erasures and redactions: the source cleanup, after a
    Postgres restore the sources to list in full again and the heads of purged documents
    to delete, the legal holds the restored store is behind on, the record heads and
    projection records to send again or close, the journal's records to make again with
    the listed `erasures` a missing legal hold holds back, and after a Postgres restore
    the instance transfers to end. Its exit code. The journal's replay skips the record
    of an erasure in `to_request_again`, as an apply's does."""
    with timed(steps, "source_cleanup"):
        # A dry run asks no provider anything.
        failed = await _private_sources(ch, apply=False, restored=store, revoke=False)
    if store == "postgres" and not failed:
        await _source_requests(after, apply=False, ch=ch, steps=steps)
        if not await _purged_heads(ch, apply=False, steps=steps):
            return 1
    holds = await _legal_holds(ch, store, apply=False, steps=steps)
    if holds is None:
        return 1
    await _records(after, apply=False, ch=ch, steps=steps)
    if journal is not None:
        failed += await _journal_replay(
            journal,
            store,
            apply=False,
            ch=ch,
            steps=steps,
            erasures=[*erasures, *still_open],
            to_request_again=to_request_again,
            redactions=redactions,
            # The holds an apply writes back before its replay: read as restored, so the
            # list is the apply's.
            ahead={"loom.legal_holds": holds.rows},
        )
        journal.hold_back(erasures)
    return max(min(failed, 1), await _transfers(ch, store, apply=False, live=live, steps=steps))


async def _republish(
    after: datetime,
    ch: Any,
    steps: list[StepTime],
    *,
    held: bool,
    past: Sequence[Uncovered] = (),
) -> None:
    """After a ClickHouse restore: the memory rows committed since `after` published
    again, then, with `held`, the heads past the restore horizon `past` settled and the
    knowledge documents held for publication. Without it, when an erasure did not
    complete, they stay held: the erasure runs again at the next run, and its record of
    held documents reads which addresses ClickHouse lists, so it must list then what the
    restore brought back and no head committed since."""
    from server.core import governance_journal
    from server.knowledge.app import restore_reconcile as knowledge_reconcile
    from server.memory.app import restore_reconcile

    with timed(steps, "republish") as step:
        sent = await restore_reconcile.republish(after, ch)
        step.rows = sent.rows
        print(
            f"  republished: {sent.rows} memory rows; older vectors retired under "
            f"{sent.retired} heads that serve no search document"
        )
    if not held:
        print("  published: no knowledge document, since an erasure did not complete")
        return
    if past:
        with (
            timed(steps, "past_horizon") as step,
            governance_journal.not_journalled("knowledge.reconcile"),
        ):
            settled = await knowledge_reconcile.settle_past_horizon(past, ch)
            step.rows = sum(settled)
            live = sum(not h.deleted for h in past)
            print(
                f"  past the restore horizon: {settled.held} of {len(past) - live} deleted "
                f"heads published again without text; of {live} live heads, "
                f"{settled.followed} moved onto ClickHouse's row of their source and "
                f"{settled.dropped} deleted where it holds none"
            )
    with timed(steps, "publish") as step:
        step.rows = await knowledge_reconcile.publish_held()
        print(f"  published: {step.rows} knowledge documents")


def _print_past_horizon(past: Sequence[Uncovered]) -> None:
    """The heads whose text is older than the restore horizon, and for each live one what
    its writer does: neither store holds the text it committed."""
    if not past:
        return
    gone = sum(h.deleted for h in past)
    print(
        f"  knowledge heads past the restore horizon: {gone} deleted, published again "
        f"without text; {len(past) - gone} live, each moved onto ClickHouse's row of its "
        "source, or dropped where it holds none"
    )
    for h in past:
        if not h.deleted:
            print(
                f"  to write again (its text is past the restore horizon): org {h.org}, "
                f"namespace {h.namespace}, source_uri {h.source_uri}, writer {h.user_id}"
            )


async def _documents_ahead(after: datetime, ch: Any, steps: list[StepTime], *, apply: bool) -> None:
    """After a Postgres restore, the document heads ClickHouse holds a newer row of, moved
    onto it; the dry run counts those an applied run moves, without the heads of purged
    documents."""
    from server.core import governance_journal
    from server.knowledge.app import restore_reconcile as knowledge_reconcile

    with (
        timed(steps, "documents_ahead") as step,
        governance_journal.not_journalled("knowledge.reconcile"),
    ):
        step.rows = await knowledge_reconcile.documents_ahead(after, ch, apply=apply)
    verb = "moved onto it" if apply else "to move onto it"
    print(f"  document heads behind ClickHouse's row, {verb}: {step.rows}")


async def _reopen_org_deletions(point: datetime, steps: list[StepTime]) -> None:
    """A deleted org's rows the restore brought back: in a cell, its deletion runs its
    ClickHouse delete again at the next org_delete pass."""
    from server.settings import settings

    if not settings.cell:
        return
    from server.erasure.store import org_deletions

    with timed(steps, "org_deletions") as step:
        reopened = await org_deletions.reopen_completed_since(point)
        step.rows = len(reopened)
        for org in reopened:
            print(f"  org deletion reopened: {org}")


async def _access_heads(ch: Any, steps: list[StepTime]) -> None:
    """The namespace registry's mirror rebuilt from its head, then the grants', groups' and
    collection tree's heads copied again where the restore undid their copies. After a
    Postgres restore the mirror is rebuilt again once the erasures ran, when it is owed a
    delivery (`_land_namespaces_mirror`)."""
    await _rebuild_namespaces_mirror(ch, steps)
    await _copy_access_heads(ch, steps)


async def _rebuild_namespaces_mirror(ch: Any, steps: list[StepTime]) -> None:
    """The registry's head is the authority whichever store went back: its mirror is
    rebuilt from it, and the deliveries it owed are met. A Postgres restored to before the
    head's copy copies it first."""
    from server.boot import COPY_NAMESPACES
    from server.core import mode_steps, pg_registry

    with timed(steps, "namespaces_mirror") as step:
        await mode_steps.run_once(COPY_NAMESPACES, pg_registry.copy_step(ch))
        step.rows = await pg_registry.rebuild_mirror(ch)
    print(f"  namespaces mirror: rebuilt from the Postgres head ({step.rows} rows)")


async def _land_namespaces_mirror(ch: Any, steps: list[StepTime]) -> None:
    """After a Postgres restore, once the erasures ran: the registry's mirror rebuilt from
    its head again when it is owed a delivery, parked or not. A replayed user erasure
    rewrites registry rows (the user's personal collection, the collections they made, a
    namespace whose attribution opt-out list they added an entry to) and only a sender
    lands their mirror rows. A reconcile of a stopped deployment runs beside no sender, so
    that run ends with the mirror equal to the head. It runs whatever an
    erasure did; with `--allow-live`, beside live processes, it runs as the first rebuild
    does, with that rebuild's exposure to a registry write committed while it runs."""
    from server.core import pg_mirrors, pg_registry

    backlog = await pg_mirrors.backlog(pg_registry.TABLE)
    if backlog.owed or backlog.parked:
        await _rebuild_namespaces_mirror(ch, steps)


async def _code_repos_mirror(ch: Any, steps: list[StepTime]) -> None:
    """The repository registry's head is the authority whichever store went back, and the
    registry read that follows reads it. A Postgres restored to before the head's copy runs
    the copy again, which rebuilds the mirror before it records its pass; otherwise the
    mirror is rebuilt from the head. Either way the mirror ends without the sealed tokens
    (a ClickHouse restored from before the upgrade holds them), and the deliveries it owed
    are met."""
    from server.core import mode_steps, pg_code_repos
    from server.erasure.store import org_deletions

    with timed(steps, "code_repos_mirror") as step:
        if await mode_steps.open_steps([pg_code_repos.STEP]):
            copy = pg_code_repos.copy_step(ch, org_deletions.past_batches)
            step.rows = await mode_steps.run_once(pg_code_repos.STEP, copy)
            print(f"  code_repos head: {step.rows} rows copied from ClickHouse, mirror rebuilt")
        else:
            step.rows = await pg_code_repos.rebuild_mirror(ch)
            print(f"  code_repos mirror: rebuilt from the Postgres head ({step.rows} rows)")


async def _shared_heads(ch: Any, store: Restored, *, live: bool, steps: list[StepTime]) -> int:
    """The shared copies' projection made to follow their heads, once the first boot under
    the Postgres authority has copied them there: 0, or 1 when `--allow-live` skips it."""
    from server.core import governance_journal
    from server.memory.app import restore_reconcile

    if not await restore_reconcile.shared_heads_follow():
        return 0
    if live:
        # A serving deployment changes the heads and loom.shared under the comparison.
        print(SHARED_NOT_FOLLOWED_LIVE, file=sys.stderr)
        return 1
    with (
        timed(steps, "shared_heads") as step,
        governance_journal.not_journalled("shared.reconcile"),
    ):
        enqueued, deleted = await restore_reconcile.shared_follow_heads(ch, store)
        step.rows = enqueued + deleted
        print(
            f"  shared copies: {enqueued} heads to publish again, {deleted} projection rows deleted"
        )
    return 0


async def _copy_access_heads(ch: Any, steps: list[StepTime]) -> None:
    """The grants', groups' and collection tree's heads are the authority whichever store
    went back. A Postgres restored to before a head's copy ended copies again the
    ClickHouse rows that copy left, frozen; nothing reads those rows but the copy, so a
    ClickHouse restore leaves them as it finds them."""
    from server.boot import COPY_COLLECTIONS, COPY_GROUPS
    from server.core import mode_steps, pg_grants, pg_groups

    copies = {
        pg_grants.STEP: pg_grants.copy_step(ch),
        COPY_GROUPS: pg_groups.groups_copy_step(ch),
        COPY_COLLECTIONS: pg_groups.collections_copy_step(ch),
    }
    with timed(steps, "access_heads"):
        for name, step in copies.items():
            await mode_steps.run_once(name, step)


async def _erasures(
    ch: Any,
    store: Restored,
    point: datetime,
    erasures: list[dict[str, Any]],
    still_open: list[dict[str, Any]],
    steps: list[StepTime],
    tally: _Tally,
) -> int:
    """The completed erasures run again, then the open ones left to the recovery worker:
    how many did not complete, each added to `tally` as it ends. An entry whose run raises
    is counted and the rest run: the republication of memory rows runs whatever an
    erasure did, and the knowledge documents held for publication are published only when
    every entry completed (`_republish`). After a Postgres restore the registry's mirror
    then takes the deliveries the replays owe it (`_land_namespaces_mirror`)."""
    from server.erasure.app import replay as erasure_replay
    from server.erasure.store.steps_pg import threads_copy_unchecked

    failed = 0
    # Every process is stopped, so no copy of the thread rows runs beside a replay.
    with timed(steps, "erasures") as step, threads_copy_unchecked():
        step.rows = len(erasures)
        for entry in erasures:
            status = await _run_entry(erasure_replay.replay(entry, store, point))
            print(f"  erasure {entry['id']} ({entry['scope_type']}): {status}")
            if status != "completed":
                failed += 1
                tally.failed += 1
    with timed(steps, "open_erasures") as step:
        step.rows = len(still_open)
        for entry in still_open:
            if await _run_entry(erasure_replay.requeue(entry, store, point)) == "failed":
                failed += 1
                tally.failed += 1
    if store == "postgres":
        await _land_namespaces_mirror(ch, steps)
    return failed


async def _index_reset(
    steps: list[StepTime], journal: JournalRun | None = None, indexes: int = 0
) -> int:
    """Every document vector index asked to be built again, after the erasures: 1 when that
    did not complete. Once it did, the journal's report counts the `indexes` reset."""
    from server.knowledge.app import restore_reconcile as knowledge_reconcile
    from server.knowledge.domain.vector_index import DOCUMENT_INDEX

    with timed(steps, "index_reset"):
        if await _run_entry(knowledge_reconcile.reset_document_indexes()) == "failed":
            print("  document vector indexes: failed")
            return 1
        print("  document vector indexes: reset")
    if journal is not None:
        journal.report.index_resets[DOCUMENT_INDEX.index_table] = indexes
    return 0


async def _thread_projection(ch: Any, *, live: bool, steps: list[StepTime]) -> int:
    """Under the Postgres authority, ClickHouse's conversation thread projection rebuilt
    from the heads once the erasures ran again (`thread_rebuild`): 0, or 1 with its failure
    on one line."""
    from server.core import pg
    from server.knowledge.app import thread_rebuild

    if not pg.enabled():
        return 0
    if live:
        # An erasure while the twin fills could bring an erased thread back into it.
        print(THREADS_NOT_REBUILT_LIVE, file=sys.stderr)
        return 1
    with timed(steps, "thread_projection") as step:
        try:
            rebuilt = await thread_rebuild.rebuild(ch)
        except Exception as e:  # noqa: BLE001 — a failure is reported on one line, not a traceback
            print(f"loom reconcile: thread projection rebuild failed: {e}", file=sys.stderr)
            return 1
        step.rows = rebuilt.rows or 0
        print(f"  {rebuilt.line}")
    return 0


async def _conversations(
    ch: Any, store: Restored, since: datetime, *, failed: int, live: bool, steps: list[StepTime]
) -> int:
    """Once the erasures, redactions and index reset completed: the conversation thread
    projection rebuilt, then the message states brought together. 1 when one of those
    failed, or a step here."""
    from server.core import pg

    # The rebuild would copy a head a failed erasure left.
    if failed or await _thread_projection(ch, live=live, steps=steps):
        if pg.enabled():
            print(STATES_SKIPPED)
        return 1
    return await _conversation_states(ch, store, since, steps=steps)


async def _conversation_states(
    ch: Any, store: Restored, since: datetime, *, steps: list[StepTime]
) -> int:
    """Under the Postgres authority, the conversation message heads and their projection
    brought together once the erasures ran again (`state_restore`): 0, or 1 with its
    failure on one line."""
    from server.core import governance_journal, pg
    from server.knowledge.app import state_restore

    if not pg.enabled():
        return 0
    with timed(steps, "conversation_states") as step:
        try:
            with governance_journal.not_journalled("conversation.state_reconcile"):
                done = await state_restore.reconcile(ch, store, since)
        except Exception as e:  # noqa: BLE001 — a failure is reported on one line, not a traceback
            print(f"loom reconcile: conversation state reconcile failed: {e}", file=sys.stderr)
            return 1
        step.rows = done.rows
        print(f"  {done.line()}")
    return 0


async def _context_offloads(ch: Any, store: Restored, *, live: bool, steps: list[StepTime]) -> int:
    """Under the Postgres authority, the context offload heads whose bytes the restore left
    in no store deleted once the erasures ran again (`offload_restore`): 0, or 1 with its
    failure on one line or when `--allow-live` skips it."""
    from server.core import governance_journal, pg
    from server.memory.app import offload_restore

    if not pg.enabled():
        return 0
    if live:
        # An offload written between the bucket listing and the read of the heads would lose
        # its head.
        print(OFFLOADS_NOT_RECONCILED_LIVE, file=sys.stderr)
        return 1
    with timed(steps, "context_offloads") as step:
        try:
            with governance_journal.not_journalled("context_offload.reconcile"):
                done = await offload_restore.reconcile(store, ch=ch)
        except Exception as e:  # noqa: BLE001 — a failure is reported on one line, not a traceback
            print(f"loom reconcile: context offload reconcile failed: {e}", file=sys.stderr)
            return 1
        step.rows = done.deleted
        print(f"  {done.line()}")
    return 0


async def _copy_refusals_back(
    entries: list[dict[str, Any]], point: datetime, steps: list[StepTime]
) -> bool:
    """After a Postgres restore to `point`, before any erasure runs again: the refusals
    the restore undid, copied back from ClickHouse's twin for the erasures listed and
    those abandoned since the point or left pending by a replay. False, with the failure
    printed, when they are not all back; then nothing else runs."""
    from server.erasure.app import replay as erasure_replay

    with timed(steps, "refusals") as step:
        copied = await _run_entry(erasure_replay.copy_refusals(entries, point))
        if copied == "failed":
            print("loom reconcile: refusals not copied back; run again", file=sys.stderr)
            return False
        step.rows = copied
        print(f"  refusal rows in ClickHouse's twin: {copied}, each copied where missing")
    return True


async def _legal_holds(
    ch: Any, store: Restored, *, apply: bool, steps: list[StepTime]
) -> Brought | None:
    """The restored store brought up to the other's newer row of each legal hold, before
    any erasure runs again: after a ClickHouse restore the recorded rows ClickHouse lacks
    or holds at an older version are inserted there, after a Postgres restore the
    ClickHouse rows the record lacks or holds at an older version are recorded
    (`server.knowledge.app.legal_holds_boot`). The dry run lists them. What it found, or
    None, with the failure printed, when they were not all brought forward; then nothing
    else runs."""
    from server.erasure.store import org_deletions
    from server.knowledge.app import legal_holds_boot

    with timed(steps, "legal_holds") as step:
        found: Brought | str
        if store == "clickhouse":
            found = await _run_entry(legal_holds_boot.write_back(ch, apply=apply))
        else:
            found = await _run_entry(
                legal_holds_boot.record_behind(ch, org_deletions.past_batches, apply=apply)
            )
        if isinstance(found, str):  # "failed"
            print(
                "loom reconcile: the legal holds were not brought forward, and no erasure "
                "was run again; run again",
                file=sys.stderr,
            )
            return None
        step.rows = len(found.behind)
        for line in legal_holds_boot.lines(found, store, apply=apply):
            print(line)
    return found


async def _listed(
    store: Restored, point: datetime, after: datetime, steps: list[StepTime]
) -> tuple[
    list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], int
]:
    """The erasures to run again, each named with its scope, those still open, those to
    request again, the redactions to run again and how many document vector indexes to
    build again, printed with the sources to ingest again. After a Postgres restore it
    also prints each erasure abandoned since the point, which the operator runs again.
    After a ClickHouse restore the open ones are those with no terminal state, or
    abandoned since the point, that were requested within the days the recovery worker
    resumes, and it prints each older one of either kind, which the operator requests
    again: those are the ones to request again, none after a Postgres restore. Each of
    the two lines counts the abandoned ones among its erasures."""
    from server.erasure.app import replay as erasure_replay
    from server.erasure.domain.scopes import shown_scope
    from server.knowledge.app import restore_reconcile as knowledge_reconcile
    from server.memory.app import restore_reconcile

    with timed(steps, "list") as step:
        erasures = await erasure_replay.completed_since(store, point)
        still_open = await erasure_replay.still_open(store, point)
        for_operator = await erasure_replay.left_to_the_operator(store, point)
        redactions = await restore_reconcile.redactions_lost_by(store, after)
        indexes = await knowledge_reconcile.count_document_indexes()
        # A dataset's rows live in ClickHouse alone too, and only an ingest builds them.
        lost: list[dict[str, Any]] = []
        if store == "clickhouse":
            lost = await knowledge_reconcile.dataset_sources_lost(after)
        step.rows = (
            len(erasures) + len(still_open) + len(for_operator) + len(redactions) + len(lost)
        )

    def named(entries: list[dict[str, Any]]) -> None:
        for e in entries:
            scope = shown_scope(e["scope_type"], e["scope_value"])
            print(f"    erasure {e['id']}: org {e['org']}, {e['scope_type']} {scope}")

    print(f"restored: {store}, point {point.isoformat()}, counting from {after.isoformat()}")
    print(f"  erasures completed since, to run again: {len(erasures)}")
    named(erasures)

    def abandoned_of(entries: list[dict[str, Any]]) -> str:
        """How many of `entries` the Postgres ledger records as abandoned since the
        point, for their line: read after a ClickHouse restore alone."""
        if store == "postgres":
            return ""
        count = sum(1 for e in entries if e.get("abandoned_at"))
        return f" {count} of them abandoned since the point,"

    print(
        f"  erasures still open: {len(still_open)},{abandoned_of(still_open)} left to the "
        "recovery worker unless the restored ledger shows them ended"
    )
    if store == "postgres":
        print(
            f"  erasures abandoned since: {len(for_operator)}, each to run again with "
            "`loom erasure-re-verify --id <id> --resume` once the deployment runs"
        )
    else:
        print(
            "  erasures requested before the days the recovery worker resumes: "
            f"{len(for_operator)},{abandoned_of(for_operator)} each to request again"
        )
    named(for_operator)
    print(f"  redactions to run again: {len(redactions)}")
    print(
        f"  document vector indexes to build again: {indexes}, searches scanning until each "
        "is ready"
    )
    for s in lost:
        print(
            f"  to ingest again (its datasets may miss rows): org {s['org']}, "
            f"namespace {s['namespace']}, source_uri {s['source_uri']}"
        )
    return erasures, still_open, for_operator if store == "clickhouse" else [], redactions, indexes


async def _print_republication(after: datetime) -> None:
    """What the republication reads: the journal's window, and every head when the
    journal may lack part of it."""
    from server.memory.app import restore_reconcile
    from server.memory.store import restore_backlog

    start = restore_backlog.window_start(after)
    print(
        f"  memory republication: the journal's rows committed after {start.isoformat()} "
        f"and those delivered late after {after.isoformat()}"
    )
    if not await restore_reconcile.covers(after):
        print(
            "  the journal may lack rows committed after that (older than its horizon): "
            "every head is republished too, and its search document re-embedded where "
            "ClickHouse holds another text"
        )


@dataclass(slots=True)
class StepTime:
    """One step of a reconcile, as `--json` prints it: its start and end in UTC, its
    seconds, and the rows it handled where it counts them."""

    step: str
    started: str
    ended: str = ""
    seconds: float = 0.0
    rows: int | None = None


@contextlib.contextmanager
def timed(steps: list[StepTime], name: str) -> Iterator[StepTime]:
    """Adds step `name` to `steps` once the block ends; the block sets its `rows` where it
    counts them. A block that raises is not added."""
    step = StepTime(step=name, started=_utc_now())
    start = time.monotonic()
    yield step
    step.ended = _utc_now()
    step.seconds = round(time.monotonic() - start, 3)
    steps.append(step)


def _utc_now() -> str:
    # One width for every time: isoformat() drops the fraction when it is zero.
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _print_times(steps: list[StepTime]) -> None:
    if not steps:
        return
    print("step times:")
    for step in steps:
        rows = "" if step.rows is None else f", rows: {step.rows}"
        print(f"  {step.step}: {step.seconds:.3f} s{rows}")


# Up to this many sources of one namespace are named one by one; past it, the namespace.
_RECHUNK_SOURCES = 20


def _held_source_lines(held: list[dict[str, Any]]) -> list[str]:
    """What to run, once the deployment is up, for each held source: for an uploaded file,
    which `loom rechunk` skips, a new ingest of its original; for any other, `loom rechunk`
    by `--source-uri`, or for a namespace with many, the namespace (which rewrites only the
    documents whose live chunks differ from a cut of their text)."""
    by_ns: dict[tuple[str, str], list[str]] = {}
    lines = []
    for h in held:
        if not h["uploaded"]:
            by_ns.setdefault((h["org"], h["namespace"]), []).append(h["source_uri"])
            continue
        file = f", file {h['original_filename']}" if h["original_filename"] else ""
        lines.append(
            f"  to ingest again (an uploaded file, its chunks lost): org {h['org']}, "
            f"namespace {h['namespace']}, source_uri {h['source_uri']}{file}"
        )
    for (org, ns), uris in by_ns.items():
        base = f"loom rechunk --org {shlex.quote(org)} --namespace {shlex.quote(ns)}"
        if len(uris) <= _RECHUNK_SOURCES:
            lines += [f"  to re-chunk: {base} --source-uri {shlex.quote(u)} --apply" for u in uris]
        else:
            lines.append(
                f"  to re-chunk: {base} --apply  ({len(uris)} sources; reads every live "
                "document of the namespace and rewrites the ones without their chunks)"
            )
    return lines


async def _run_entry(run: Any) -> Any:
    """`run`'s result, or "failed" with the error printed."""
    try:
        out = await run
    except Exception as e:  # noqa: BLE001 — one entry's failure must not strand the held rest
        from server.core.error_summary import error_with_code

        print(f"  failed: {error_with_code(e)}", file=sys.stderr)
        return "failed"
    return out


def _reconcile_org_free(args: argparse.Namespace) -> OrgFree:
    """What this run does to the cell's stores: its read-only mode reads."""
    if args.dry_run:
        return reads("lists what a reconcile would write")
    return writes("reconciles a restore of the cell's own stores")
