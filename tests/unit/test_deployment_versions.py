"""The version rules a deployment's stores set: an upgrade keeps the type and comes from the
release before, a move changes the type of a deployment already at this version, and a
consolidation brings in a deployment of this one's type and version
(server/identity/domain/deployment_versions.py, server/core/schema/upgrade_floor.py)."""

from __future__ import annotations

import argparse
import shlex
from pathlib import Path
from typing import Any

import pytest

from server.cli import deployment_move as dm
from server.cli import deployment_version as dv
from server.cli import instance_import
from server.cli.instance_bundle import TransferRefused
from server.cli.move_ch import MoveRefused
from server.core.paths import MIGRATIONS_DIR, PG_MIGRATIONS_DIR
from server.core.schema import upgrade_floor
from server.core.schema.journal import migration_number
from server.core.schema.pg_migrate import migration_files
from server.core.schema.status import repo_baselines, repo_migrations
from server.identity.domain import deployment_versions as rules
from server.identity.domain.deployment_shapes import CLICKHOUSE, LITE, POSTGRES

REPO = repo_migrations()
PG_REPO = [f.name for f in migration_files()]
CURRENT = rules.Standing("ClickHouse")
BEHIND = rules.Standing("ClickHouse", pending=("99_a.sql", "265_b.sql", "120_c.sql"))
AHEAD = rules.Standing("Postgres", newer=("900_next.sql",))


def test_a_store_that_applied_this_build_s_migrations_is_at_its_version() -> None:
    assert dv.clickhouse_standing(REPO).current
    assert dv.postgres_standing(PG_REPO).current
    assert dv.clickhouse_standing(REPO[:-1]).pending == (REPO[-1],)
    assert dv.clickhouse_standing([*REPO, "9999_next.sql"]).newer == ("9999_next.sql",)
    assert dv.postgres_standing(PG_REPO[:-2]).pending == tuple(sorted(PG_REPO[-2:]))


def test_a_deployment_upgraded_through_a_baseline_is_at_the_version_of_one_installed_new() -> None:
    """A deployment older than a baseline holds the files it replaced, not the baseline."""
    (baseline, covers), *_ = repo_baselines().items()
    upgraded = [n for n in REPO if n != baseline] + [f"{covers:03d}_replaced.sql", "001_old.sql"]
    assert dv.clickhouse_standing(upgraded).current


def test_the_newest_missing_migration_is_named_by_its_number() -> None:
    assert "the newest: 265_b.sql" in str(rules.source_refusal([BEHIND]))


def test_a_move_of_a_deployment_behind_this_version_says_to_upgrade_it_in_place_first() -> None:
    assert rules.move_refusal([CURRENT, rules.Standing("Postgres")]) is None
    text = str(rules.move_refusal([BEHIND, rules.Standing("Postgres")]))
    assert text.startswith("this deployment is not on this command's Loom version")
    assert "lacks 3 of them" in text
    assert "upgrade the deployment in place first" in text and "then move it" in text
    newer = str(rules.move_refusal([CURRENT, AHEAD]))
    assert "runs a newer Loom version than this command" in newer
    assert "Run the move with the version the deployment runs" in newer


def test_a_source_of_another_version_says_which_side_upgrades() -> None:
    assert rules.source_refusal([CURRENT]) is None
    older = str(rules.source_refusal([BEHIND]))
    assert "the source is on an older Loom version than this deployment" in older
    assert "upgrade the source in place to this version first" in older
    newer = str(rules.source_refusal([AHEAD]))
    assert "the source runs a newer Loom version than this deployment" in newer
    assert "Upgrade this deployment to the source's version first" in newer
    assert "not at this command's Loom version" in str(rules.here_refusal([BEHIND]))
    assert rules.here_refusal([CURRENT]) is None


@pytest.mark.parametrize(
    ("source", "here", "says"),
    [
        (CLICKHOUSE, CLICKHOUSE, None),
        (POSTGRES, POSTGRES, None),
        (LITE, CLICKHOUSE, "`clickhouse-loom-lite --move --to-clickhouse URL` (`loom lite --move"),
        (LITE, POSTGRES, "`clickhouse-loom-lite --move --to-clickhouse URL --to-postgres DSN`"),
        (CLICKHOUSE, POSTGRES, "Move the source to ClickHouse and Postgres first"),
        (POSTGRES, CLICKHOUSE, "move this deployment to ClickHouse and Postgres first"),
        (
            CLICKHOUSE,
            LITE,
            "move this deployment to ClickHouse first (`clickhouse-loom-lite --move",
        ),
        (LITE, LITE, None),
    ],
)
def test_a_consolidation_names_the_move_that_brings_both_to_one_type(
    source: str, here: str, says: str | None
) -> None:
    got = rules.shape_refusal(source, here)
    if says is None:
        assert got is None
        return
    assert got is not None and says in got
    assert "consolidation brings in a deployment of this deployment's type and version" in got


def test_a_store_older_than_the_release_before_is_refused_with_that_release() -> None:
    floor = upgrade_floor.CLICKHOUSE
    assert upgrade_floor.refusal("ClickHouse", [], floor) is None  # a new deployment
    assert upgrade_floor.refusal("ClickHouse", [f"{floor}_x.sql", "002_y.sql"], floor) is None
    text = upgrade_floor.refusal("ClickHouse", ["002_y.sql", f"{floor - 1}_x.sql"], floor)
    assert text is not None
    assert f"older than Loom {upgrade_floor.UPGRADES_FROM}" in text
    assert f"stops at migration {floor - 1}, before {floor}" in text
    assert f"Upgrade it to {upgrade_floor.UPGRADES_FROM} first" in text


def test_a_new_deployment_s_mark_counts_until_its_ledger_reaches_the_run_s_aim() -> None:
    assert upgrade_floor.marked_aim("builder" + upgrade_floor.new_deployment(417)) == 417
    assert upgrade_floor.marked_aim("builder") is None  # a 1.4 build's row
    assert upgrade_floor.marked_aim("") is None  # an older build's default
    assert upgrade_floor.marked_aim(None) is None  # no first row
    assert upgrade_floor.marked_aim("builder (new deployment)") is None
    assert upgrade_floor.stopped_short(417, ["001_a.sql", "050_b.sql"])
    # at its aim the store may serve: a release later than the floor's line judges it
    assert not upgrade_floor.stopped_short(417, ["001_a.sql", "417_c.sql"])
    # `loom migrate --target 50`, as a restore runs before it loads a backup
    assert not upgrade_floor.stopped_short(50, ["001_a.sql", "050_b.sql"])
    assert not upgrade_floor.stopped_short(None, ["001_a.sql"])  # unmarked


def test_a_new_deployment_s_first_postgres_file_is_an_ordinary_one() -> None:
    """`pg_migrate._begin` runs it in a transaction with its marked row."""
    from server.core.schema import pg_online_index

    first = migration_files()[0]
    assert pg_online_index.declared(first.read_text()) is None


def test_the_release_before_names_migrations_this_build_carries() -> None:
    """Each floor is the newest file that release shipped, so this build holds it."""
    for directory, floor in (
        (MIGRATIONS_DIR, upgrade_floor.CLICKHOUSE),
        (PG_MIGRATIONS_DIR, upgrade_floor.POSTGRES),
    ):
        assert list(directory.glob(f"{floor:03d}_*.sql")), (directory, floor)


def _side(shape: str = CLICKHOUSE, pg_dsn: str = "") -> dm.Side:
    address = dm.ServerAddress("ch", 8123, "u", "", False, "loom")
    return dm.Side(shape, dm.move_ch.server_endpoint(address), address, pg_dsn)


def test_a_move_reads_every_store_of_the_deployment_and_refuses_one_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read: list[tuple[str, str]] = []

    def standings(client: Any, database: str, pg_dsn: str = "", **_: Any) -> list[Any]:
        read.append((database, pg_dsn))
        return [CURRENT, BEHIND] if pg_dsn else [CURRENT]

    monkeypatch.setattr(dm.move_ch, "connect", lambda endpoint: object())
    monkeypatch.setattr(dv, "standings", standings)
    dm.check_version(_side())
    with pytest.raises(MoveRefused, match="upgrade the deployment in place first"):
        dm.check_version(_side(POSTGRES, "postgres://pg/loom"))
    assert read == [("loom", ""), ("loom", "postgres://pg/loom")]


def test_a_dry_run_of_a_move_refuses_a_deployment_behind_this_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plan says it before anything is copied, and no step migrates the source. The
    source's build is older than the moves table and the authority record, so the
    moved-away check finds neither and lets it on to the version check."""

    class Unmigrated:
        def query(self, sql: str, parameters: object = None) -> object:
            raise RuntimeError("Code: 60. DB::Exception: Unknown table expression identifier")

    ran: list[list[str]] = []
    monkeypatch.setattr(dm, "source_side", lambda: _side())
    monkeypatch.setattr(dm.move_ch, "connect", lambda endpoint: Unmigrated())
    monkeypatch.setattr(dv, "standings", lambda *a, **k: [BEHIND])
    monkeypatch.setattr(dm, "_run", lambda step, env, what: ran.append(step))
    args = argparse.Namespace(
        to_clickhouse="https://other:8443", to_postgres=None, apply=False, allow_live=False
    )
    with pytest.raises(MoveRefused, match="not on this command's Loom version"):
        dm._move(args)
    assert ran == []


def test_a_consolidation_refusal_names_the_lite_directory_in_the_lite_move() -> None:
    """The flags of a Lite directory other than the default go into the move of the one on
    Loom Lite, the source's or this deployment's, and into no other move."""
    flags = " --path /data/team"
    up = rules.shape_refusal(LITE, POSTGRES, flags)
    assert (
        up is not None
        and (
            "(`clickhouse-loom-lite --move --path /data/team --to-clickhouse URL --to-postgres DSN` "
            "(`loom lite --move --path /data/team --to-clickhouse URL --to-postgres DSN` with the "
            "`loom` CLI), run on the source"
        )
        in up
    )
    down = rules.shape_refusal(CLICKHOUSE, LITE, flags)
    assert (
        down is not None
        and (
            "first (`clickhouse-loom-lite --move --path /data/team --to-clickhouse URL` (`loom lite "
            "--move --path /data/team --to-clickhouse URL` with the `loom` CLI);"
        )
        in down
    )
    assert "--path" not in str(rules.shape_refusal(CLICKHOUSE, POSTGRES, flags))
    assert rules.move_command(CLICKHOUSE, POSTGRES, flags) == (
        "`loom deployment move --to-postgres DSN`"
    )
    # An absorb lands on a server deployment: Lite names the whole move of its directory.
    assert rules.absorb_on_lite(flags).endswith(
        "first (`clickhouse-loom-lite --move --path /data/team --to-clickhouse URL` (`loom lite "
        "--move --path /data/team --to-clickhouse URL` with the `loom` CLI))"
    )
    # One that names the source's Postgres lands under the Postgres authority.
    to = "--to-clickhouse URL --to-postgres DSN"
    assert rules.absorb_on_lite(flags, postgres=True).endswith(
        f"first (`clickhouse-loom-lite --move --path /data/team {to}` (`loom lite "
        f"--move --path /data/team {to}` with the `loom` CLI))"
    )


def test_an_import_into_a_lite_directory_names_the_move_of_that_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A server deployment's bundle refuses on Loom Lite with the move of this Lite
    directory, `--path` naming it when it is not the default."""
    from server.settings import settings

    monkeypatch.setattr(settings, "storage", "chdb")
    monkeypatch.setattr(settings, "chdb_path", str(tmp_path / "team lite"))
    with pytest.raises(TransferRefused) as refused:
        instance_import.check_source_version(_source())
    path = shlex.quote(str(tmp_path / "team lite"))
    assert f"`clickhouse-loom-lite --move --path {path} --to-clickhouse URL` (`loom lite" in str(
        refused.value
    )


def _source(**changes: Any) -> dict[str, Any]:
    return {
        "deployment_id": "d1",
        "authority": "clickhouse",
        "shape": CLICKHOUSE,
        "migrations": {"clickhouse": REPO},
        **changes,
    }


def test_an_import_takes_a_bundle_of_this_type_and_version_and_names_what_differs() -> None:
    instance_import.check_source_version(_source())
    with pytest.raises(TransferRefused, match="does not name the Loom version and type"):
        instance_import.check_source_version({"deployment_id": "d1", "authority": "clickhouse"})
    with pytest.raises(TransferRefused, match="older Loom version than this deployment"):
        instance_import.check_source_version(_source(migrations={"clickhouse": REPO[:-1]}))
    with pytest.raises(TransferRefused, match="`clickhouse-loom-lite --move --to-clickhouse URL`"):
        instance_import.check_source_version(_source(shape=LITE))
    # A type a later release adds is refused, before the version it would also differ in.
    with pytest.raises(TransferRefused, match="type this release does not know .'cloud'."):
        instance_import.check_source_version(_source(shape="cloud"))


def test_an_import_reads_the_postgres_ledger_of_a_source_on_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg

    monkeypatch.setattr(pg, "authority", lambda: "postgres")
    both = {"clickhouse": REPO, "postgres": PG_REPO}
    instance_import.check_source_version(_source(shape=POSTGRES, migrations=both))
    behind = {"clickhouse": REPO, "postgres": PG_REPO[:-1]}
    with pytest.raises(TransferRefused, match="its Postgres lacks 1 of them"):
        instance_import.check_source_version(_source(shape=POSTGRES, migrations=behind))


def test_loom_migrate_refuses_a_clickhouse_older_than_the_release_before(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.core.schema import migrate

    floor = upgrade_floor.CLICKHOUSE
    old = {n: "" for n in REPO if (migration_number(n) or 0) < floor}
    monkeypatch.setattr(migrate, "client", lambda: object())
    monkeypatch.setattr(migrate, "applied_migrations", lambda ch: old)
    # the first file's row as a build older than 1.4 wrote it: no new-deployment mark
    monkeypatch.setattr(migrate, "_recorded_by", lambda ch, name: "builder")
    assert migrate.main(["--dry-run"], check_server=False) == 1
    assert f"older than Loom {upgrade_floor.UPGRADES_FROM}" in capsys.readouterr().err


async def test_the_postgres_migrations_refuse_a_ledger_older_than_the_release_before() -> None:
    from server.core.schema import pg_migrate

    files = migration_files()
    old = [f for f in files if (migration_number(f.name) or 0) < upgrade_floor.POSTGRES]

    class Conn:
        def __init__(self, held: list[Any], aim: int | None = None) -> None:
            self.held, self.aim = held, aim

        async def fetch(self, sql: str) -> list[dict[str, str]]:
            return [{"filename": f.name, "checksum": pg_migrate.checksum(f)} for f in self.held]

        async def fetchval(self, sql: str, first: str) -> str | None:
            # the first file's `new_deployment_aim`, as `to_jsonb` reads it
            assert first == files[0].name
            return None if self.aim is None else str(self.aim)

    # a ledger an older build wrote: no aim
    with pytest.raises(SystemExit, match=f"older than Loom {upgrade_floor.UPGRADES_FROM}"):
        await pg_migrate._applied(Conn(old), "loom", files)
    # a new deployment's first run, stopped short of its aim, and one that reached it
    newest = migration_number(files[-1].name)
    assert len(await pg_migrate._applied(Conn(old, aim=newest), "loom", files)) == len(old)
    with pytest.raises(SystemExit, match="older than Loom"):
        await pg_migrate._applied(Conn(old, aim=migration_number(old[-1].name)), "loom", files)
    assert len(await pg_migrate._applied(Conn(files), "loom", files)) == len(files)
    # A new Postgres, and another database's ledger (the router's), are not upgrades.
    assert await pg_migrate._applied(Conn([]), "loom", files) == {}
    assert len(await pg_migrate._applied(Conn(old), "router", files)) == len(old)
