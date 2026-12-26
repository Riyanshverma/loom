"""The boot-time migration step: applied under the deployment's KeeperMap lock
(`server.core.schema.migrate_lease.KeeperLock`, tested in test_migrate_keeper_lock),
the ledger re-read under it, and stopped on a server without a Keeper."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from server.core.schema import migrate as mig
from server.core.schema.migrate_lease import KeeperRequired, LeaseConfig


class FakeLease:
    def __init__(self, outcome: str, waited_s: float = 0.0) -> None:
        self.outcome = outcome
        self.held = outcome == "held"
        self.waited_s = waited_s
        self.holder = "fake:1:ff"
        self.renewals = 0
        self.released = False

    def renew_if_due(self) -> None:
        self.renewals += 1

    def release(self) -> None:
        self.released = True
        self.held = False


_ITEST = "CREATE TABLE IF NOT EXISTS loom.x (a UInt8) ENGINE = MergeTree ORDER BY a;\n"


def _runner(monkeypatch, tmp_path: Path, *, applied_reads: list[dict[str, str]], lease):
    d = tmp_path / "migrations"
    d.mkdir(parents=True)
    (d / "1999_itest.sql").write_text(_ITEST)
    applied: list[int] = []
    recorded: list[str] = []
    reads = list(applied_reads)
    monkeypatch.setattr(mig, "client", lambda: object())
    monkeypatch.setattr(mig, "ledger_uses_replicated_mergetree", lambda ch, configured: False)
    monkeypatch.setattr(
        mig, "applied_migrations", lambda ch: reads.pop(0) if len(reads) > 1 else reads[0]
    )
    monkeypatch.setattr(mig, "_apply_file", lambda ch, f, **kw: applied.append(1))
    monkeypatch.setattr(mig, "_record", lambda ch, name, cs, **_: recorded.append(name))
    monkeypatch.setattr(mig, "_nlp_available", lambda ch: True)
    monkeypatch.setattr(mig, "_codec_settings", lambda ch: mig.NO_CODEC)
    monkeypatch.setattr(mig, "_acquire_lease", lambda ch: lease)
    # the table holds the wanted merge exclusion (test_chunks_text_index_merges.py)
    monkeypatch.setattr(mig.chunks_text_index_merges, "pending", lambda ch: None)
    return d, applied, recorded


def test_main_re_reads_the_ledger_under_the_lease_and_applies_nothing_twice(
    monkeypatch, tmp_path, capsys
) -> None:
    """The waiter's view: pending before the lease, applied by the sibling
    once it holds — nothing runs, one ledger row, the lease is released."""
    lease = FakeLease("held", waited_s=3.2)
    d, applied, recorded = _runner(
        monkeypatch,
        tmp_path,
        applied_reads=[{}, {"1999_itest.sql": mig._checksum(_ITEST)}],
        lease=lease,
    )
    assert mig.main(["--migrations-dir", str(d)]) == 0
    assert applied == [] and recorded == []
    assert lease.released
    out = capsys.readouterr().out
    assert "1 migration(s) to apply" in out
    assert "applied by another process while this one waited 3.2 s" in out


@pytest.mark.parametrize("configured", [None, False])
def test_sibling_bootstraps_replicated_ledger_before_we_get_lease(
    monkeypatch, tmp_path, capsys, configured
):
    from server.core.schema.replicated_mergetree import (
        LEDGER_ENGINE_SQL,
        ledger_uses_replicated_mergetree,
    )
    from server.settings import settings

    lease = FakeLease("held")
    directory, _, recorded = _runner(monkeypatch, tmp_path, applied_reads=[{}], lease=lease)
    (directory / "000_migrations.sql").write_text("-- bootstrap")
    acquired = False
    applied = []

    def query(sql, *, parameters=None):
        if "system.databases" in sql:
            assert parameters["names"] == ["loom", "loom_telemetry"]
            return SimpleNamespace(
                result_rows=[(name, "Replicated") for name in parameters["names"]]
            )
        assert sql == LEDGER_ENGINE_SQL
        rows = [("ReplicatedReplacingMergeTree",)] if acquired else []
        return SimpleNamespace(result_rows=rows)

    def acquire(ch):
        nonlocal acquired
        acquired = True
        return lease

    def apply_file(ch, path, *, replicated, **kwargs):
        assert acquired and lease.held
        applied.append((path.name, replicated))

    monkeypatch.setattr(settings, "ch_replicated_mergetree", configured)
    monkeypatch.setattr(mig, "client", lambda: SimpleNamespace(query=query))
    monkeypatch.setattr(mig, "ledger_uses_replicated_mergetree", ledger_uses_replicated_mergetree)
    monkeypatch.setattr(mig, "_acquire_lease", acquire)
    monkeypatch.setattr(mig, "_apply_file", apply_file)

    rc = mig.main(["--migrations-dir", str(directory)])
    assert lease.released
    if configured is None:
        assert rc == 0
        assert applied == [("000_migrations.sql", True), ("1999_itest.sql", True)]
    else:
        assert rc == 1
        assert "conflicts with the existing _migrations engine" in capsys.readouterr().err
        assert applied == []
        assert recorded == []


@pytest.mark.parametrize(
    ("invalid", "engine"),
    [("loom", "Atomic"), ("loom_telemetry", "Atomic"), ("loom_telemetry", None)],
)
def test_replicated_mergetree_rejects_invalid_database(
    monkeypatch, tmp_path, capsys, invalid, engine
) -> None:
    from server.core.schema.replicated_mergetree import (
        LEDGER_ENGINE_SQL,
        ledger_uses_replicated_mergetree,
    )
    from server.settings import settings

    lease = FakeLease("held")
    directory, applied, recorded = _runner(monkeypatch, tmp_path, applied_reads=[{}], lease=lease)

    def query(sql, *, parameters=None):
        if sql == LEDGER_ENGINE_SQL:
            return SimpleNamespace(result_rows=[])
        assert "system.databases" in sql
        rows = [(name, "Replicated") for name in parameters["names"] if name != invalid]
        if engine:
            rows.append((invalid, engine))
        return SimpleNamespace(result_rows=rows)

    monkeypatch.setattr(settings, "ch_replicated_mergetree", True)
    monkeypatch.setattr(mig, "client", lambda: SimpleNamespace(query=query))
    monkeypatch.setattr(mig, "ledger_uses_replicated_mergetree", ledger_uses_replicated_mergetree)

    assert mig.main(["--migrations-dir", str(directory)]) == 1
    error = capsys.readouterr().err
    assert f"{invalid} to use ENGINE = Replicated" in error
    assert ("found Atomic" if engine else "missing or not visible") in error
    assert applied == [] and recorded == []
    assert lease.released


def test_main_applies_once_when_it_holds_the_lease_and_renews_between_files(
    monkeypatch, tmp_path, capsys
) -> None:
    resets: list[bool] = []
    monkeypatch.setattr("server.core.schema.status.reset_cache", lambda: resets.append(True))
    lease = FakeLease("held")
    d, applied, recorded = _runner(monkeypatch, tmp_path, applied_reads=[{}], lease=lease)
    assert mig.main(["--migrations-dir", str(d)]) == 0
    assert applied == [1] and recorded == ["1999_itest.sql"]
    assert lease.renewals == 1 and lease.released
    assert resets == [True]
    assert "done — 1 applied" in capsys.readouterr().out


def test_main_gives_up_on_a_lease_timeout_and_releases_its_row(
    monkeypatch, tmp_path, capsys
) -> None:
    lease = FakeLease("timeout", waited_s=900.0)
    d, applied, recorded = _runner(monkeypatch, tmp_path, applied_reads=[{}], lease=lease)
    assert mig.main(["--migrations-dir", str(d)]) == 1
    assert applied == [] and recorded == [] and lease.released
    assert "still held by another process after 900 s" in capsys.readouterr().err


def test_main_stops_without_a_keeper_and_names_the_fix(monkeypatch, tmp_path, capsys) -> None:
    def no_keeper(ch):
        raise KeeperRequired("code 139")

    d, applied, recorded = _runner(monkeypatch, tmp_path, applied_reads=[{}], lease=None)
    monkeypatch.setattr(mig, "_acquire_lease", no_keeper)
    assert mig.main(["--migrations-dir", str(d)]) == 1
    assert applied == [] and recorded == []
    assert "Loom needs a ClickHouse Keeper" in capsys.readouterr().err


def test_dry_run_takes_no_lease(monkeypatch, tmp_path, capsys) -> None:
    def boom(ch):
        raise AssertionError("dry-run must not touch the lease")

    d, applied, recorded = _runner(monkeypatch, tmp_path, applied_reads=[{}], lease=None)
    monkeypatch.setattr(mig, "_acquire_lease", boom)
    assert mig.main(["--dry-run", "--migrations-dir", str(d)]) == 0
    assert recorded == []  # the patched _apply_file is called with dry=True; nothing is recorded
    assert "nothing applied" in capsys.readouterr().out


FIRST = "CREATE TABLE IF NOT EXISTS loom.first (a UInt8) ENGINE = MergeTree ORDER BY a;\n"
BELOW = {"0005_first.sql": mig._checksum(FIRST)}
WHOLE = {**BELOW, "1999_itest.sql": mig._checksum(_ITEST)}


def _below_the_floor(
    monkeypatch, tmp_path: Path, *, under: dict[str, str], first_by: str = "builder"
):
    """The runner of `_runner` on a journal the upgrade floor judges, with 1999 its floor:
    a ledger read with no lease held holds only `0005_first.sql`, below the floor, and one
    read under a lease holds `under`."""
    d, applied, recorded = _runner(monkeypatch, tmp_path, applied_reads=[], lease=None)
    (d / "0005_first.sql").write_text(FIRST)
    monkeypatch.setattr(mig, "MIGRATIONS_DIR", d)
    monkeypatch.setattr(mig.upgrade_floor, "CLICKHOUSE", 1999)
    leases: list[FakeLease] = []

    def acquire(ch):
        leases.append(FakeLease("held"))
        return leases[-1]

    def ledger(ch):
        return under if any(lease.held for lease in leases) else BELOW

    monkeypatch.setattr(mig, "_acquire_lease", acquire)
    monkeypatch.setattr(mig, "applied_migrations", ledger)
    # the `applied_by` of the ledger's first file, `0005_first.sql`
    monkeypatch.setattr(mig, "_recorded_by", lambda ch, name: first_by if name in BELOW else None)
    return d, applied, recorded, leases


def test_a_ledger_a_sibling_is_writing_is_judged_under_the_lease(
    monkeypatch, tmp_path, capsys
) -> None:
    """A new deployment's processes boot together: one read the ledger after the lease
    holder recorded its first file. Under the lease that holder's run is over, the ledger
    is whole, and the run applies nothing rather than calling the store older than the
    release it upgrades from."""
    d, applied, recorded, leases = _below_the_floor(monkeypatch, tmp_path, under=WHOLE)
    assert mig.main(["--migrations-dir", str(d)]) == 0
    assert applied == [] and recorded == []
    assert len(leases) == 2 and all(lease.released for lease in leases)
    out, err = capsys.readouterr()
    assert "older than Loom" not in err
    assert "judging it again under the migration lock" in out
    assert "applied by another process" in out


def test_a_ledger_below_the_floor_under_the_lease_is_refused(monkeypatch, tmp_path, capsys) -> None:
    """Refused before anything else the run does, the Postgres files of `prepare` too."""
    prepared: list[int] = []
    d, applied, recorded, leases = _below_the_floor(monkeypatch, tmp_path, under=BELOW)
    assert mig.main(["--migrations-dir", str(d)], prepare=lambda: prepared.append(1) or 0) == 1
    assert applied == [] and recorded == [] and prepared == []
    assert len(leases) == 1 and leases[0].released
    assert "stops at migration 5, before 1999" in capsys.readouterr().err


def test_a_dry_run_judges_the_floor_on_the_ledger_it_read(monkeypatch, tmp_path, capsys) -> None:
    def boom(ch):
        raise AssertionError("a dry run takes no lease")

    d, applied, recorded, _ = _below_the_floor(monkeypatch, tmp_path, under=WHOLE)
    monkeypatch.setattr(mig, "_acquire_lease", boom)
    assert mig.main(["--dry-run", "--migrations-dir", str(d)]) == 1
    assert "stops at migration 5, before 1999" in capsys.readouterr().err


def test_a_floor_it_cannot_judge_under_the_lease_stops_the_run(
    monkeypatch, tmp_path, capsys
) -> None:
    """A lease still held past its wait, or a server without a Keeper, ends the run with
    that reason, not with the floor's."""
    d, applied, recorded, _ = _below_the_floor(monkeypatch, tmp_path, under=WHOLE)
    timeout = FakeLease("timeout", waited_s=900.0)
    monkeypatch.setattr(mig, "_acquire_lease", lambda ch: timeout)
    assert mig.main(["--migrations-dir", str(d)]) == 1
    err = capsys.readouterr().err
    assert "still held by another process after 900 s" in err and "older than" not in err
    assert timeout.released

    def no_keeper(ch):
        raise KeeperRequired("code 139")

    monkeypatch.setattr(mig, "_acquire_lease", no_keeper)
    assert mig.main(["--migrations-dir", str(d)]) == 1
    assert "Loom needs a ClickHouse Keeper" in capsys.readouterr().err
    assert applied == [] and recorded == []


def test_an_empty_ledger_is_judged_without_the_lock(monkeypatch) -> None:
    def boom(ch):
        raise AssertionError("an empty ledger takes no lock for the floor")

    monkeypatch.setattr(mig, "_acquire_lease", boom)
    assert mig._floor_refusal(object(), {}, "000_migrations.sql", dry=False) is None


def test_a_new_deployment_whose_first_run_stopped_short_resumes(
    monkeypatch, tmp_path, capsys
) -> None:
    """Its first run, which began on an empty ledger, marked its first file's row with the
    migration it aimed at and stopped below the floor (a failed file, a killed boot). The
    next run applies the rest without judging the floor under the lock: nothing has served
    the store."""
    d, applied, recorded, leases = _below_the_floor(
        monkeypatch,
        tmp_path,
        under=BELOW,
        first_by="builder" + mig.upgrade_floor.new_deployment(1999),
    )
    assert mig.main(["--migrations-dir", str(d)]) == 0
    assert applied == [1] and recorded == ["1999_itest.sql"]
    assert len(leases) == 1  # the apply's alone
    out, err = capsys.readouterr()
    assert "a new deployment's first run, stopped short of migration 1999" in out
    assert "older than" not in err


def test_a_new_deployment_at_its_aim_is_judged_as_any_ledger(monkeypatch, tmp_path, capsys) -> None:
    """Its first run reached the migration it aimed at (`--target 5`, as a restore runs
    before it loads a backup), so the store may have served or hold a restored backup: a
    ledger below the floor is refused like one a release older than it wrote."""
    d, applied, recorded, _ = _below_the_floor(
        monkeypatch, tmp_path, under=BELOW, first_by="builder" + mig.upgrade_floor.new_deployment(5)
    )
    assert mig.main(["--migrations-dir", str(d)]) == 1
    assert applied == [] and recorded == []
    assert "stops at migration 5, before 1999" in capsys.readouterr().err


def test_a_dry_run_shows_the_plan_of_a_new_deployment_that_stopped_short(
    monkeypatch, tmp_path, capsys
) -> None:
    def boom(ch):
        raise AssertionError("a dry run takes no lease")

    d, applied, recorded, _ = _below_the_floor(
        monkeypatch,
        tmp_path,
        under=BELOW,
        first_by="builder" + mig.upgrade_floor.new_deployment(1999),
    )
    monkeypatch.setattr(mig, "_acquire_lease", boom)
    assert mig.main(["--dry-run", "--migrations-dir", str(d)]) == 0
    assert recorded == []
    out, err = capsys.readouterr()
    assert "1 migration(s) to apply" in out and "nothing applied" in out and "older than" not in err


def _marks(monkeypatch) -> list[tuple[str, int | None]]:
    marks: list[tuple[str, int | None]] = []
    monkeypatch.setattr(mig, "_record", lambda ch, name, cs, aim=None: marks.append((name, aim)))
    return marks


def test_a_run_on_an_empty_ledger_marks_its_first_file_with_its_aim(monkeypatch, tmp_path) -> None:
    d, applied, _ = _runner(monkeypatch, tmp_path, applied_reads=[{}], lease=FakeLease("held"))
    (d / "0005_first.sql").write_text(FIRST)
    marks = _marks(monkeypatch)
    assert mig.main(["--migrations-dir", str(d)]) == 0
    assert marks == [("0005_first.sql", 1999), ("1999_itest.sql", None)]


def test_a_run_to_a_target_on_an_empty_ledger_aims_at_the_target(monkeypatch, tmp_path) -> None:
    d, applied, _ = _runner(monkeypatch, tmp_path, applied_reads=[{}], lease=FakeLease("held"))
    (d / "0005_first.sql").write_text(FIRST)
    marks = _marks(monkeypatch)
    assert mig.main(["--target", "5", "--migrations-dir", str(d)]) == 0
    assert marks == [("0005_first.sql", 5)]


def test_a_run_on_a_ledger_with_rows_marks_nothing(monkeypatch, tmp_path) -> None:
    held = {"0005_first.sql": mig._checksum(FIRST)}
    d, applied, _ = _runner(monkeypatch, tmp_path, applied_reads=[held], lease=FakeLease("held"))
    (d / "0005_first.sql").write_text(FIRST)
    marks = _marks(monkeypatch)
    assert mig.main(["--migrations-dir", str(d)]) == 0
    assert marks == [("1999_itest.sql", None)]


def test_record_names_a_new_deployment_s_aim_in_the_first_file_s_row() -> None:
    ch = LedgerCH(None)
    mig._record(ch, "000_migrations.sql", "0" * 64, aim=417)
    mig._record(ch, "002_task_leases.sql", "1" * 64)
    assert ch.asked == ["000_migrations.sql", "002_task_leases.sql"]
    first, second = (rows[0][2] for _table, rows, _cols in ch.inserted)
    assert first.endswith(" (new deployment to 417)") and " (" not in second
    assert mig.upgrade_floor.marked_aim(first) == 417


def test_lease_config_reads_settings(monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "boot_migrate_lease_ttl_s", 120)
    monkeypatch.setattr(settings, "boot_migrate_lease_wait_s", 30.0)
    cfg = mig._lease_config()
    assert cfg == LeaseConfig(ttl_s=120, wait_s=30.0)


def test_lease_settings_defaults() -> None:
    from server.settings import Settings

    f = Settings.model_fields
    assert f["boot_migrate_lease_ttl_s"].default == 300
    assert f["boot_migrate_lease_wait_s"].default == 900.0


# -- the belt ---------------------------------------------------------------------


class LedgerCH:
    def __init__(self, existing: str | None) -> None:
        self.existing = existing
        self.inserted: list = []
        self.asked: list[str] = []
        self.query_settings = None

    def query(self, sql, parameters=None, settings=None):
        assert "loom._migrations FINAL" in sql and set(parameters) == {"f"}
        self.asked.append(parameters["f"])
        self.query_settings = settings
        return SimpleNamespace(result_rows=[(self.existing,)] if self.existing else [])

    def insert(self, table, rows, column_names):
        self.inserted.append((table, rows, column_names))


def test_record_skips_a_filename_a_sibling_already_recorded(capsys) -> None:
    ch = LedgerCH("57bb565a79b9")
    mig._record(ch, "1999_itest.sql", "0" * 64)
    assert ch.inserted == [] and ch.asked == ["1999_itest.sql"]
    assert ch.query_settings == {"select_sequential_consistency": 1}
    assert "already holds 1999_itest.sql (applied_by 57bb565a79b9)" in capsys.readouterr().out


def test_record_inserts_when_the_ledger_lacks_the_filename() -> None:
    ch = LedgerCH(None)
    mig._record(ch, "1999_itest.sql", "0" * 64)
    assert len(ch.inserted) == 1 and ch.asked == ["1999_itest.sql"]
    table, rows, cols = ch.inserted[0]
    assert table == "loom._migrations" and cols == ["filename", "checksum", "applied_by"]
    assert rows[0][:2] == ["1999_itest.sql", "0" * 64]


def test_record_belt_fails_open_when_the_ledger_read_fails() -> None:
    class Broken(LedgerCH):
        def query(self, *a, **k):
            raise RuntimeError("Code: 60. no ledger yet")

    ch = Broken(None)
    mig._record(ch, "1999_itest.sql", "0" * 64)
    assert len(ch.inserted) == 1


def test_first_migration_runs_once_after_the_lease_is_taken(monkeypatch, tmp_path) -> None:
    lease = FakeLease("held")
    d, applied, recorded = _runner(monkeypatch, tmp_path, applied_reads=[{}], lease=lease)
    (d / "000_migrations.sql").write_text(
        "CREATE TABLE IF NOT EXISTS loom._migrations (a UInt8) ENGINE = MergeTree ORDER BY a;\n"
    )
    order: list[str] = []
    monkeypatch.setattr(mig, "_apply_file", lambda ch, f, **kw: order.append(f.name))

    def acquire(ch):
        order.append("<acquire>")
        return lease

    monkeypatch.setattr(mig, "_acquire_lease", acquire)
    assert mig.main(["--migrations-dir", str(d)]) == 0
    assert order == [
        "<acquire>",
        "000_migrations.sql",  # in numeric order, recorded
        "1999_itest.sql",
    ]
    assert recorded == ["000_migrations.sql", "1999_itest.sql"]
