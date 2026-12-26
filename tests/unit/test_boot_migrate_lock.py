"""The boot-migration step behind LOOM_BOOT_MIGRATE. The runner it calls takes
the deployment's migration lock itself (test_migrate_lease.py, test_migrate_keeper_lock.py)."""

from __future__ import annotations

import pytest

from server.boot import run_boot_migrations_if_enabled


def test_boot_migrate_switch_skips_the_step_when_off(caplog) -> None:
    """LOOM_BOOT_MIGRATE=false applies nothing and returns 0."""
    calls: list[list[str]] = []

    def migrate(argv: list[str]) -> int:
        calls.append(argv)
        return 7

    assert run_boot_migrations_if_enabled(migrate, enabled=True) == 7
    assert calls == [[]]
    with caplog.at_level("WARNING"):
        assert run_boot_migrations_if_enabled(migrate, enabled=False) == 0
    assert calls == [[]]  # not called again
    assert any("boot migrations skipped" in r.message for r in caplog.records)


def test_boot_migrate_defaults_on() -> None:
    from server.settings import Settings

    assert Settings.model_fields["boot_migrate"].default is True


def test_boot_migrate_skip_names_the_pending_files(caplog) -> None:
    """The skip names what the service lacks, in the
    WARNING and in the module's snapshot for /v1/health."""
    import server.boot as boot_mod

    with caplog.at_level("WARNING"):
        rc = run_boot_migrations_if_enabled(
            lambda argv: 7,
            enabled=False,
            pending=lambda: ["800_namespace_classification.sql", "810_tracker_items_edges.sql"],
        )
    assert rc == 0
    msgs = [r.getMessage() for r in caplog.records if "boot migrations skipped" in r.getMessage()]
    assert msgs and "2 pending" in msgs[-1]
    assert "800_namespace_classification.sql, 810_tracker_items_edges.sql" in msgs[-1]
    assert boot_mod.SKIPPED_PENDING_MIGRATIONS == (
        "800_namespace_classification.sql",
        "810_tracker_items_edges.sql",
    )
    # Nothing pending: the line says so and the snapshot is empty.
    with caplog.at_level("WARNING"):
        assert run_boot_migrations_if_enabled(lambda argv: 7, enabled=False, pending=list) == 0
    assert boot_mod.SKIPPED_PENDING_MIGRATIONS == ()
    assert any("nothing is pending" in r.getMessage() for r in caplog.records)
    # Enabled: the snapshot is reset — the deployment applied everything.
    assert run_boot_migrations_if_enabled(lambda argv: 3, enabled=True, pending=lambda: ["x"]) == 3
    assert boot_mod.SKIPPED_PENDING_MIGRATIONS == ()


def test_boot_migrate_skip_pending_probe_fails_open(caplog) -> None:
    import server.boot as boot_mod

    def boom() -> list[str]:
        raise RuntimeError("ledger unreachable")

    with caplog.at_level("WARNING"):
        assert run_boot_migrations_if_enabled(lambda argv: 7, enabled=False, pending=boom) == 0
    assert boot_mod.SKIPPED_PENDING_MIGRATIONS == ()
    assert any("pending-migration check failed" in r.getMessage() for r in caplog.records)
    assert any("boot migrations skipped" in r.getMessage() for r in caplog.records)


def test_pending_names_reads_the_ledger_and_fails_open(tmp_path, monkeypatch) -> None:
    """`server.core.schema.migrate.pending_names`: repo files minus ledger rows; [] when the
    directory is empty or the service cannot be reached."""
    from server.core.schema import migrate as mig

    (tmp_path / "790_old.sql").write_text("SELECT 1")
    (tmp_path / "800_new.sql").write_text("SELECT 2")
    monkeypatch.setattr(mig, "client", lambda: object())
    monkeypatch.setattr(mig, "applied_migrations", lambda ch: {"790_old.sql": "abc"})
    assert mig.pending_names(tmp_path) == ["800_new.sql"]
    # a directory that does not exist has nothing pending (no guess at the cwd)
    assert mig.pending_names(tmp_path / "missing") == []
    empty = tmp_path / "empty"
    empty.mkdir()
    assert mig.pending_names(empty) == []

    def boom() -> object:
        raise ConnectionError("no service")

    monkeypatch.setattr(mig, "client", boom)
    assert mig.pending_names(tmp_path) == []


class _Held:
    """The deployment's migration lock, held."""

    outcome, held, waited_s = "held", True, 0.0

    def renew_if_due(self) -> None: ...

    def release(self) -> None: ...


class _TimedOut(_Held):
    outcome, held = "timeout", False


@pytest.fixture
def booting(monkeypatch, tmp_path):
    """The server's lifespan run into the runner's own control flow (`migrate.main`,
    `_apply_under_lease`, `_apply_pending`) on the files under `tmp_path`, against an
    empty ledger. The statements, the ledger reads and writes, the lock, the server
    probes, the provider fence, and the lifespan's checks that need a deployment's
    settings or a server are stubbed; the TLS and retirement-topology checks run as they
    are. A file in `fail` fails its first statement. `refusal()` boots once and answers
    the error that stopped it; `ran` lists the files whose statements ran, `leases` each
    lock asked for."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from server import boot, main
    from server.auth import jwt
    from server.core import object_store
    from server.core.schema import migrate as mig
    from server.observability import instance
    from server.settings import settings

    state = SimpleNamespace(dir=tmp_path, fail=set(), ran=[], leases=[], lease=_Held())

    def statements(ch, f, **kw) -> None:
        if f.name in state.fail:
            raise RuntimeError("Code: 36. BAD_ARGUMENTS")
        state.ran.append(f.name)

    def acquire(ch) -> _Held:
        state.leases.append(state.lease)
        return state.lease

    monkeypatch.setattr(mig, "FAILED_MIGRATION", "")
    monkeypatch.setattr(mig, "MIGRATIONS_DIR", tmp_path)
    monkeypatch.setattr(mig, "client", lambda: object())
    monkeypatch.setattr(mig, "applied_migrations", lambda ch: {})
    monkeypatch.setattr(mig, "_acquire_lease", acquire)
    monkeypatch.setattr(mig, "_nlp_available", lambda ch: True)
    monkeypatch.setattr(mig, "_codec_settings", lambda ch: mig.NO_CODEC)
    monkeypatch.setattr(mig, "_sync_settings_accepted", lambda ch: frozenset())
    monkeypatch.setattr(mig, "_dimensions_setting_known", lambda ch: False)
    monkeypatch.setattr(mig, "ledger_uses_replicated_mergetree", lambda ch, configured: False)
    monkeypatch.setattr(mig, "_run_file", statements)
    monkeypatch.setattr(mig, "_record", lambda ch, name, cs, **_: None)

    async def unfenced(ch, migrate, *, enabled, pending):
        # The provider fence has its own tests (test_boot_provider_fence.py).
        return run_boot_migrations_if_enabled(migrate, enabled=enabled, pending=pending)

    monkeypatch.setattr(instance, "require_instance_label", lambda *args, **kwargs: None)
    monkeypatch.setattr(jwt, "require_real_signing_secret", lambda **kwargs: None)
    monkeypatch.setattr(boot, "require_identity_settings", lambda: None)
    monkeypatch.setattr(boot, "require_safe_bind", lambda **kwargs: None)
    monkeypatch.setattr(object_store, "require_client", lambda: None)
    monkeypatch.setattr(main, "get_client", lambda: SimpleNamespace(connect=AsyncMock()))
    monkeypatch.setattr(boot, "require_clickhouse_ready", AsyncMock())
    monkeypatch.setattr(boot, "register_readiness_checks", lambda ch: None)
    # The moved-away check has its own tests (test_deployment_move.py).
    monkeypatch.setattr(boot, "refuse_moved_away", AsyncMock())
    monkeypatch.setattr(boot, "run_fenced_boot_migrations", unfenced)
    monkeypatch.setattr(settings, "boot_migrate", True)

    async def refusal() -> str:
        with pytest.raises(RuntimeError) as failed:
            async with main.lifespan(main.app):
                pytest.fail("a failed migration must stop the boot")
        return str(failed.value)

    state.refusal = refusal
    return state


def _write(d, *names: str) -> None:
    for name in names:
        (d / name).write_text("ALTER TABLE loom.x ADD COLUMN IF NOT EXISTS a UInt8;\n")


@pytest.mark.asyncio
async def test_the_boot_refusal_names_the_migration_that_failed(booting) -> None:
    """The runner's own line about the failed file can scroll out of a log tail; the
    refusal the server raises names it too. A later run that fails before any file
    names none: the name is the failure of this run only."""
    _write(booting.dir, "031_a.sql", "032_table_settings.sql", "033_c.sql")
    booting.fail.add("032_table_settings.sql")

    refusal = await booting.refusal()
    assert booting.ran == ["031_a.sql"]
    assert "schema migrations failed on boot at 032_table_settings.sql (exit code 1)" in refusal

    booting.lease = _TimedOut()
    refusal = await booting.refusal()
    assert "schema migrations failed on boot (exit code 1)" in refusal
    assert ".sql" not in refusal


@pytest.mark.asyncio
async def test_the_boot_refusal_names_the_ledger_file_when_it_fails(booting) -> None:
    """On a fresh database the runner takes the lock, then runs the ledger's own file
    first in journal order; a failure there stops the boot with the same refusal, naming
    that file, and nothing else runs."""
    _write(booting.dir, "000_migrations.sql", "001_a.sql")
    booting.fail.add("000_migrations.sql")

    refusal = await booting.refusal()
    assert "schema migrations failed on boot at 000_migrations.sql (exit code 1)" in refusal
    assert booting.ran == [] and booting.leases == [booting.lease]
