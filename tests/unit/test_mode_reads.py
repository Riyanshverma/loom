"""The storage mode is read one way.

A mode decision calls `pg.enabled()`; code that needs the mode's name calls
`pg.authority()`, which `enabled()` decides. A test that patches `pg.enabled` then reaches
every mode decision, and the two reads cannot drift apart. The scan reads every module under
server/ with ast and fails on:

- a read of `storage_authority` (an attribute or a `getattr`) outside server/core/pg.py and
  server/settings/;
- `from server.core.pg import enabled`, a binding a patch of `pg.enabled` misses;
- `pg.authority()` compared or matched with a literal, a second spelling of
  `pg.enabled()`;
- `pg.enabled()` or `pg.authority()` in an `api/` or `domain/` package, which hold no
  mode. The scan sees a direct read alone: `core.hashing.served_row_value`, which
  `domain/` calls for the value a stored row serves, reads the mode in `core`, so every
  caller takes that value by one rule.

The tests after it patch `pg.enabled` against the setting and check that one mode
decision in each module that makes one follows the patch.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from server.cli import (
    authority_mover,
    cell_attach,
    cell_place,
    cell_prepare,
    cell_restore,
    cell_update,
)
from server.core import cell, pg, pg_profile
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "server"
ENABLED = "server.core.pg.enabled"
AUTHORITY = "server.core.pg.authority"


def _imports(tree: ast.Module) -> dict[str, str]:
    """Local name -> the dotted name it is bound to, over every import of the module."""
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    names[alias.asname] = alias.name
                else:
                    top = alias.name.partition(".")[0]
                    names[top] = top
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                names[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return names


def _dotted(node: ast.AST, names: dict[str, str]) -> str:
    if isinstance(node, ast.Name):
        return names.get(node.id, "")
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value, names)
        return f"{base}.{node.attr}" if base else ""
    return ""


def _is_literal(node: ast.AST) -> bool:
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(isinstance(e, ast.Constant) for e in node.elts)
    return isinstance(node, ast.Constant)


def _reads_setting(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute):
        return node.attr == "storage_authority"
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and any(isinstance(a, ast.Constant) and a.value == "storage_authority" for a in node.args)
    )


def _calls_authority(node: ast.AST, names: dict[str, str]) -> bool:
    return isinstance(node, ast.Call) and _dotted(node.func, names) == AUTHORITY


def _problems(rel: str, source: str) -> list[str]:
    if rel == "server/core/pg.py" or rel.startswith("server/settings/"):
        return []
    # Every rule needs one of these words in the text, so most modules skip the parse.
    if "authority" not in source and "enabled" not in source:
        return []
    tree = ast.parse(source)
    names = _imports(tree)
    modeless = {"api", "domain"} & set(rel.split("/")[:-1])
    found = []
    for node in sorted(ast.walk(tree), key=lambda n: getattr(n, "lineno", 0)):
        where = f"{rel}:{getattr(node, 'lineno', 0)}"
        if _reads_setting(node):
            found.append(f"{where} reads storage_authority: call pg.enabled() or pg.authority()")
        elif (
            isinstance(node, ast.ImportFrom)
            and node.module == "server.core.pg"
            and any(a.name == "enabled" for a in node.names)
        ):
            found.append(f"{where} imports enabled, which a patch misses: call pg.enabled()")
        elif isinstance(node, ast.Compare):
            sides = [node.left, *node.comparators]
            if any(_calls_authority(s, names) for s in sides) and any(
                _is_literal(s) for s in sides
            ):
                found.append(f"{where} compares pg.authority() with a literal: call pg.enabled()")
        elif isinstance(node, ast.Match) and _calls_authority(node.subject, names):
            found.append(f"{where} matches pg.authority() with literals: call pg.enabled()")
        elif modeless and _dotted(node, names) in (ENABLED, AUTHORITY):
            found.append(f"{where} reads the mode in a {sorted(modeless)[0]}/ package")
    return found


def test_the_mode_is_read_through_pg_alone() -> None:
    found = []
    for path in sorted(SERVER.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        found += _problems(rel, path.read_text(encoding="utf-8"))
    assert not found, "\n".join(found)


@pytest.mark.parametrize(
    ("rel", "source"),
    [
        ("server/x/app/a.py", "from server.settings import settings\nsettings.storage_authority\n"),
        ("server/x/app/a.py", "def f(s):\n    return s.storage_authority == 'postgres'\n"),
        ("server/x/app/a.py", "getattr(settings, 'storage_authority')\n"),
        ("server/x/app/a.py", "from server.core import pg\npg.authority() == 'postgres'\n"),
        ("server/x/app/a.py", "from server.core import pg as p\n'clickhouse' != p.authority()\n"),
        ("server/x/app/a.py", "from server.core.pg import authority\nauthority() in ('a',)\n"),
        ("server/x/app/a.py", "from server.core.pg import enabled\nif enabled():\n    pass\n"),
        (
            "server/x/app/a.py",
            "from server.core import pg\nmatch pg.authority():\n    case 'postgres':\n"
            "        pass\n",
        ),
        ("server/x/domain/a.py", "from server.core import pg\npg.enabled()\n"),
        ("server/x/api/a.py", "import server.core.pg\nserver.core.pg.authority()\n"),
    ],
)
def test_the_scan_finds_another_read_of_the_mode(rel: str, source: str) -> None:
    assert _problems(rel, source)


@pytest.mark.parametrize(
    ("rel", "source"),
    [
        ("server/core/pg.py", "settings.storage_authority == 'postgres'\n"),
        ("server/settings/catalog.py", "self.storage_authority == 'postgres'\n"),
        ("server/x/app/a.py", "from server.core import pg\nif not pg.enabled():\n    pass\n"),
        (
            "server/x/app/a.py",
            "from server.core import pg\nrecorded['authority'] != pg.authority()\n",
        ),
        ("server/x/app/a.py", "from server.core import pg\nx in (None, pg.authority())\n"),
        ("server/x/app/a.py", "SQL = 'SELECT authority FROM loom.storage_authority FINAL'\n"),
        ("server/x/app/a.py", "out = {'storage_authority': 1}\n"),
    ],
)
def test_the_scan_passes_the_one_way(rel: str, source: str) -> None:
    assert _problems(rel, source) == []


# -- a mode decision in each module follows a patched pg.enabled -----------------------


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    """Postgres mode by the patch alone: the setting still says ClickHouse."""
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(settings, "pg_dsn", "postgresql://cell.internal/loom")
    monkeypatch.setattr(pg, "enabled", lambda: True)


def test_pg_authority_follows_pg_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert pg.authority() == "postgres"
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert pg.authority() == "clickhouse"


def test_the_mover_refuses_under_a_patched_postgres(postgres: None) -> None:
    with pytest.raises(authority_mover.Refused, match="LOOM_STORAGE_AUTHORITY=clickhouse"):
        authority_mover.check_settings()


@pytest.mark.parametrize(
    "command", [cell_attach, cell_place, cell_prepare, cell_restore, cell_update]
)
def test_a_cell_command_takes_a_patched_postgres(
    postgres: None, monkeypatch: pytest.MonkeyPatch, command: ModuleType
) -> None:
    monkeypatch.setattr(settings, "cell", "first")
    args = argparse.Namespace(
        cell="first",
        org="acme",
        host="cell.example",
        credential_sha256="",
        wait=1.0,
        scan_budget=1.0,
        config=None,
        finish=False,
        revert=False,
        probe_url=None,
    )
    # Each command names LOOM_PG_DSN only in the problem its mode check returns.
    assert "LOOM_PG_DSN" not in command._args_problem(args)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert "LOOM_PG_DSN" in command._args_problem(args)


def test_the_cell_settings_check_takes_a_patched_postgres(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(settings, "self_signup_new_org", True)
    assert "LOOM_SELF_SIGNUP_NEW_ORG" in cell.settings_problem()


async def test_a_cli_command_checks_a_postgres_record_under_a_patched_postgres(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment = str(uuid4())

    class _Recorded:
        async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
            return {"authority": "postgres", "epoch": 3, "deployment_id": deployment}

    expected: list[Any] = []
    monkeypatch.setattr(pg, "expect_deployment", expected.append)
    await pg_profile.check_configured(_Recorded())
    assert expected == [(deployment, 3)]


async def test_health_names_a_patched_postgres(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import server.core.ch as ch_mod
    from server import health

    class _Up:
        async def query_one(self, *a: Any, **k: Any) -> Any:
            return {"one": 1}

    async def _pg_ok() -> bool:
        return True

    monkeypatch.setattr(ch_mod, "get_client", lambda: _Up())
    monkeypatch.setattr(health, "_pg_ok", _pg_ok)
    body = await health.health(Request({"type": "http", "headers": []}), Response())
    assert (body["storage_authority"], body["pg_ok"]) == ("postgres", True)


def test_workers_status_names_a_patched_clickhouse(monkeypatch: pytest.MonkeyPatch) -> None:
    # No worker runs under ClickHouse alone, so the status names the deployment's mode
    # only for a Postgres worker under ClickHouse: patched here against the setting.
    from server.insights.app.admin_routes import admin_router

    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "pg_delivery_enabled", True)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    app = FastAPI()
    app.include_router(admin_router)
    delivery = TestClient(app).get("/v1/admin/workers.status").json()["workers"]["pg_delivery"]
    assert delivery["disabled_detail"] == (
        "Runs only under the Postgres memory authority; "
        "this deployment runs under the ClickHouse memory authority."
    )


def test_a_postgres_worker_runs_under_a_patched_postgres(postgres: None) -> None:
    from server.workers import registry

    delivery = next(w for w in registry._WORKERS if w.name == "pg_delivery")
    assert delivery.runs_under == "postgres"
    assert registry._outside_mode(delivery) is None


async def test_retirement_under_a_patched_postgres_waits_for_an_unrecorded_authority(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.insights.app import provider_barrier

    async def _none(ch: Any) -> None:
        return None

    monkeypatch.setattr(pg_profile, "recorded_authority", _none)
    end = asyncio.get_running_loop().time() + 5
    # Under ClickHouse an unrecorded authority is uncertifiable; under Postgres it is
    # only not settled yet.
    settled = await provider_barrier._authority_settled(object(), uuid4(), "", end=end, own=True)
    assert settled is False


async def test_adoption_telemetry_reads_a_patched_postgres(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.insights.workers import adoption_telemetry

    async def _version(sql: str) -> str:
        return "17.5"

    monkeypatch.setattr(settings, "adoption_telemetry_postgres_hosting", "oss")
    monkeypatch.setattr(pg, "fetchval", _version)
    assert await adoption_telemetry._postgres_metadata() == {
        "postgres_hosting": "oss",
        "postgres_version": "17.5",
    }


async def test_the_audit_verifier_holds_windows_a_patched_postgres_owes(
    postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.insights.workers import audit_verifier
    from server.memory.app import pg_delivery

    now = 1_800_000_000.0
    owed = datetime.fromtimestamp(now - 3600, tz=UTC)

    async def _oldest() -> datetime:
        return owed

    monkeypatch.setattr(pg_delivery, "oldest_owed_audit_ts", _oldest)
    cfg = audit_verifier.AuditVerifierConfig()
    assert await audit_verifier._close_point(cfg, now) == owed.timestamp()
