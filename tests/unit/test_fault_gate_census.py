"""The fault gate's census of mechanisms (scripts/gates/testsupport/fault_gate/census.py):
it holds against this tree, and in a temporary copy a planted UNLOGGED table, delivery table
or erasure scope type fails for want of a row, as do a row with no case and no reason, a row
whose code or test anchor is gone, a row naming a profile the gate does not run and a row
claiming a case its profile's timeline does not run. The rows name the weaker guarantee
ClickHouse-only documents, which its profile checks in its place.

Content shards: a planted shard table, content lease kind or content worker fails until a
content case lists it or a row names it. A content module imports the content directory, the
shard reader or a content module of its own domain; the closure stops at the domain. The
census reads the lease kinds declared in a tuple by every content module, every module of
its domain a content module imports (a lease helper) and every content worker's module. A
module that imports the leases must declare them when it imports the directory or the
reader, is a module of its domain such a module imports or is a content worker's module;
other modules are not asked. A row its owner's case covers must go, a case of another owner
does not replace it, and a mechanism the plan gives one owner needs that owner's case or
row, beside which other owners' cases may list it."""

from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path
from typing import get_args

import pytest

from scripts.gates.testsupport.fault_gate import census, schedule
from scripts.gates.testsupport.fault_gate.cases import CASES, Case
from server.erasure.api.erasure import ScopeType

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = "server/workers/registry.py"
# A content module: it imports the content directory, so its leases and workers are content
# mechanisms.
PLANTED = "server/knowledge/app/planted_content.py"


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """The parts of the tree the census reads, copied."""
    paths = {a.partition("::")[0] for m in census.MECHANISMS for a in (*m.code, *m.tests)}
    paths |= {"server/erasure/api/erasure.py", REGISTRY}
    for path in paths:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / path, tmp_path / path)
    migrations = tmp_path / "schemas" / "pg_migrations"
    shutil.copytree(ROOT / "schemas" / "pg_migrations", migrations, dirs_exist_ok=True)
    return tmp_path


def test_the_census_holds_against_this_tree() -> None:
    assert census.check(ROOT) == []


def test_the_copied_tree_passes(tree: Path) -> None:
    assert census.check(tree) == []


def test_a_planted_unlogged_table_fails_for_want_of_a_row(tree: Path) -> None:
    (tree / "schemas/pg_migrations/999_planted.sql").write_text(
        "CREATE UNLOGGED TABLE IF NOT EXISTS loom.planted_stage (id bigint);\n"
    )
    assert census.check(tree) == ["UNLOGGED table loom.planted_stage has no row"]


def test_a_planted_delivery_table_fails_for_want_of_a_row(tree: Path) -> None:
    (tree / "schemas/pg_migrations/999_planted.sql").write_text(
        "CREATE TABLE IF NOT EXISTS loom.planted_deliveries (id bigint);\n"
    )
    assert census.check(tree) == ["delivery table loom.planted_deliveries has no row"]


def test_a_planted_scope_type_fails_for_want_of_a_row(tree: Path) -> None:
    path = tree / "server/erasure/api/erasure.py"
    text = path.read_text()
    planted = text.replace('"speaker"]', '"speaker", "planted"]', 1)
    assert planted != text
    path.write_text(planted)
    assert census.check(tree) == ["erasure scope type planted has no row"]


def test_a_row_with_no_case_fails(tree: Path) -> None:
    rows = (replace(census.MECHANISMS[0], cases={}), *census.MECHANISMS[1:])
    assert census.check(tree, rows) == ["memory journal: no case of the gate covers it"]


def test_a_row_whose_code_or_test_anchor_is_gone_fails(tree: Path) -> None:
    (tree / "server/core/unconfirmed.py").write_text("# moved\n")
    (tree / "tests/integration/test_pg_lanes.py").unlink()
    problems = census.check(tree)
    assert "confirmed publication: anchor server/core/unconfirmed.py::marker no longer exists" in (
        problems
    )
    assert any("tests/integration/test_pg_lanes.py no longer exists" in p for p in problems)


def test_the_confirmed_publication_row_is_present() -> None:
    (row,) = [m for m in census.MECHANISMS if m.name == "confirmed publication"]
    assert {"F2", "F3", "F8a", "I2"} <= set(row.cases["postgres"])
    assert "loom.memory_unconfirmed" in row.tables


def test_a_row_naming_an_unknown_profile_fails(tree: Path) -> None:
    first = census.MECHANISMS[0]
    rows = (replace(first, cases={**first.cases, "planted": ("F5",)}), *census.MECHANISMS[1:])
    assert census.check(tree, rows) == ["memory journal: unknown profile planted"]


def test_a_row_claiming_a_case_its_profile_does_not_run_fails(tree: Path) -> None:
    """Lite runs no insert outage, and ClickHouse-only no Postgres failover."""
    by_name = {m.name: m for m in census.MECHANISMS}
    fence = replace(by_name["write fence"], cases={"lite": ("F2", "F5")})
    leases = replace(
        by_name["fenced leases and the election fence"], cases={"clickhouse": ("F1a",)}
    )
    rows = tuple({fence.name: fence, leases.name: leases}.get(m.name, m) for m in census.MECHANISMS)
    assert census.check(tree, rows) == [
        "fenced leases and the election fence: clickhouse does not run F1a",
        "write fence: lite does not run F2",
    ]


def test_every_profile_covers_rows_and_the_clickhouse_only_bound_is_named() -> None:
    for profile in schedule.PROFILES:
        # The content profile covers the content mechanisms with its cases (cases.py).
        assert profile == "content" or [m for m in census.MECHANISMS if profile in m.cases]
    by_name = {m.name: m for m in census.MECHANISMS}
    leases = by_name["fenced leases and the election fence"]
    assert "clickhouse" in leases.cases and "fencing token" in leases.bound
    assert [m.name for m in census.MECHANISMS if m.bound] == [leases.name]
    assert list(by_name["memory journal"].cases) == ["postgres"]
    assert by_name["Lite engine directory"].cases == {"lite": ("F5", "I1")}
    assert by_name["write fence"].cases["lite"] == ("F5", "I1")
    replica = by_name["one replica per deployment"]
    assert replica.cases == {"clickhouse": ("F8a", "F8b", "I1", "R")}


def _row(name: str, **fields: object) -> census.Mechanism:
    base = census.Mechanism(name=name, protects="-", code=(), tests=(), cases={})
    return replace(base, **fields)  # type: ignore[arg-type]


def _case(name: str, owner: str, **covers: tuple[str, ...]) -> Case:
    return Case(name, owner, f"{name} is planted", ("process",), schedule.Phase(name, 1), **covers)


def _plant_migration(tree: Path, name: str, sql: str) -> None:
    migrations = tree / census.CONTENT_MIGRATIONS
    migrations.mkdir(parents=True, exist_ok=True)
    (migrations / name).write_text(sql)


def _plant_table(tree: Path, table: str) -> None:
    _plant_migration(
        tree,
        f"001_{table}.sql",
        f"CREATE TABLE IF NOT EXISTS {{database}}.{table} (org_id UInt64) ENGINE = MergeTree"
        " ORDER BY org_id;\n",
    )


def _plant(tree: Path, path: str, text: str) -> None:
    (tree / path).parent.mkdir(parents=True, exist_ok=True)
    (tree / path).write_text(text)


def _plant_module(tree: Path, body: str) -> None:
    _plant(tree, PLANTED, f"from server.core import content_directory, leases\n\n{body}")


def _plant_worker(
    tree: Path, name: str, module: str = "server.knowledge.app.planted_content"
) -> None:
    path = tree / REGISTRY
    text = path.read_text()
    head = "_WORKERS: tuple[_Worker, ...] = (\n"
    assert head in text
    path.write_text(text.replace(head, f"{head}    _Worker({name!r}, {module!r}, None, 60),\n", 1))


def test_a_row_with_a_reason_and_no_case_passes_and_one_with_neither_fails(tree: Path) -> None:
    first = census.MECHANISMS[0]
    reasoned = (replace(first, cases={}, reason="it holds nothing"), *census.MECHANISMS[1:])
    assert census.check(tree, reasoned) == []
    neither = (replace(first, cases={}), *census.MECHANISMS[1:])
    assert census.check(tree, neither) == ["memory journal: no case of the gate covers it"]


def test_an_owner_row_must_stand_for_a_content_mechanism(tree: Path) -> None:
    first = census.MECHANISMS[0]
    owed = (replace(first, cases={}, owner="content-writers"), *census.MECHANISMS[1:])
    assert census.check(tree, owed) == [
        "memory journal: names an owner but no shard table, lease kind or worker"
    ]


def test_the_census_takes_scope_types_from_scope_type() -> None:
    assert census.scope_types(ROOT) == set(get_args(ScopeType))


def test_planted_content_mechanisms_fail_for_want_of_a_case_or_row(tree: Path) -> None:
    _plant_table(tree, "planted_rows")
    _plant_module(
        tree,
        'LEASE_KINDS = ("planted-writer",)\n\n\n'
        "async def run_pass(ns: str) -> None:\n"
        '    async with leases.holding(f"planted-writer:{ns}", ttl_s=30):\n'
        "        pass\n",
    )
    _plant_worker(tree, "planted_pass")
    assert census.check(tree, registered=()) == [
        "lease planted-writer has no fault case or census row",
        "table planted_rows has no fault case or census row",
        "worker planted_pass has no fault case or census row",
    ]
    covering = _case(
        "writer-takeover-mid-batch",
        "content-writers",
        tables=("planted_rows",),
        leases=("planted-writer",),
        workers=("planted_pass",),
    )
    assert census.check(tree, registered=(covering,)) == []


def test_a_worker_and_a_lease_helper_a_few_imports_from_the_directory_count(tree: Path) -> None:
    """The layering the census follows: a store module reads the shard, an app module uses
    it and a worker runs the app module; the writer takes its lease through a helper."""
    _plant(
        tree, "server/knowledge/store/shard_rows.py", "from server.core import content_directory\n"
    )
    _plant(
        tree, "server/knowledge/app/masking.py", "from server.knowledge.store import shard_rows\n"
    )
    _plant(
        tree,
        "server/knowledge/workers/content_masking.py",
        "from server.knowledge.app import masking\n",
    )
    _plant_worker(tree, "content_masking", "server.knowledge.workers.content_masking")
    helper = "server/knowledge/app/writer_lease.py"
    _plant(tree, helper, "from server.core import leases\n")
    _plant(
        tree,
        "server/knowledge/app/writer.py",
        "from server.core import content_directory\nfrom server.knowledge.app import writer_lease\n",
    )
    assert census.check(tree, registered=()) == [
        f"{helper} imports server.core.leases and assigns no LEASE_KINDS",
        "worker content_masking has no fault case or census row",
    ]
    _plant(tree, helper, 'from server.core import leases\n\nLEASE_KINDS = ("content-writer",)\n')
    assert census.check(tree, registered=()) == [
        "lease content-writer has no fault case or census row",
        "worker content_masking has no fault case or census row",
    ]


def test_lease_kinds_are_required_near_the_directory_not_across_its_closure(tree: Path) -> None:
    """With the directory planted in a module much of its domain imports, LEASE_KINDS is
    required of that module, the modules of its domain it imports and the content workers'
    modules: not of the modules that import it, nor of those further below."""
    app = "server/knowledge/app"
    _plant(
        tree,
        f"{app}/planted_writes.py",
        "from server.core import content_directory\nfrom server.knowledge.app import planted_helper\n",
    )
    leases = "from server.core import leases\n"
    _plant(
        tree, f"{app}/planted_helper.py", f"{leases}from server.knowledge.app import planted_deep\n"
    )
    _plant(tree, f"{app}/planted_deep.py", leases)
    _plant(
        tree,
        f"{app}/planted_users.py",
        f"{leases}from server.knowledge.app import planted_writes\n",
    )
    _plant(
        tree,
        f"{app}/planted_suite.py",
        "from server.knowledge.app import planted_users, planted_checks\n",
    )
    _plant(tree, f"{app}/planted_checks.py", leases)
    worker = "server/knowledge/workers/planted_pass.py"
    _plant(tree, worker, f"{leases}from server.knowledge.app import planted_suite\n")
    _plant_worker(tree, "planted_pass", "server.knowledge.workers.planted_pass")
    assert census.check(tree, registered=()) == [
        f"{app}/planted_helper.py imports server.core.leases and assigns no LEASE_KINDS",
        f"{worker} imports server.core.leases and assigns no LEASE_KINDS",
        "worker planted_pass has no fault case or census row",
    ]


def test_a_content_module_above_the_directory_that_declares_kinds_is_read(tree: Path) -> None:
    """A store module reads the shard and an app writer above it takes the lease, itself or
    through a helper. Neither needs to declare its kinds, but those they declare are content
    leases and a malformed declaration fails."""
    _plant(
        tree, "server/knowledge/store/shard_heads.py", "from server.core import content_directory\n"
    )
    writer = "server/knowledge/app/shard_writer.py"
    imports = "from server.core import leases\nfrom server.knowledge.store import shard_heads\n"
    _plant(tree, writer, imports)
    assert census.check(tree, registered=()) == []
    _plant(tree, writer, f'{imports}LEASE_KINDS = ("planted-writer",)\n')
    assert census.check(tree, registered=()) == [
        "lease planted-writer has no fault case or census row"
    ]
    _plant(tree, writer, f'{imports}LEASE_KINDS = ["planted-writer:x"]\n')
    assert census.check(tree, registered=()) == [
        f"{writer}:3: LEASE_KINDS is not a tuple of lease kinds"
    ]

    helper = "server/knowledge/app/writer_lease.py"
    reads = "from server.knowledge.store import shard_heads\n"
    _plant(tree, writer, f"{reads}from server.knowledge.app import writer_lease\n")
    leases = "from server.core import leases\n"
    _plant(tree, helper, leases)
    assert census.check(tree, registered=()) == []
    _plant(tree, helper, f'{leases}LEASE_KINDS = ("planted-writer",)\n')
    assert census.check(tree, registered=()) == [
        "lease planted-writer has no fault case or census row"
    ]
    _plant(tree, helper, f'{leases}LEASE_KINDS = ["planted-writer:x"]\n')
    assert census.check(tree, registered=()) == [
        f"{helper}:2: LEASE_KINDS is not a tuple of lease kinds"
    ]


def test_the_import_closure_stops_at_the_domain(tree: Path) -> None:
    """Across domains nearly every module reaches every other, so where two domains import
    the directory, a module of one that imports a content module of the other is no content
    module, and a lease module of one that a content module of the other imports is not
    asked for its kinds. A worker's own module may import a content module of any domain."""
    _plant_module(tree, "LEASE_KINDS = ()\nfrom server.memory.app import other_lease\n")
    _plant(tree, "server/memory/app/shard_reads.py", "from server.core import content_directory\n")
    _plant(tree, "server/memory/app/other_lease.py", "from server.core import leases\n")
    _plant(
        tree, "server/memory/app/reader.py", "from server.knowledge.app import planted_content\n"
    )
    _plant(tree, "server/memory/workers/reader.py", "from server.memory.app import reader\n")
    _plant_worker(tree, "memory_reader", "server.memory.workers.reader")
    assert census.check(tree, registered=()) == []
    _plant_worker(tree, "content_reader", "server.memory.app.reader")
    assert census.check(tree, registered=()) == [
        "worker content_reader has no fault case or census row"
    ]


def test_a_module_that_imports_the_shard_reader_is_a_content_module(tree: Path) -> None:
    """A module that reaches shards through the shard reader, without importing the
    directory, is a content module near it: it declares the lease kinds it takes."""
    reader = "server/core/planted_reader.py"
    _plant(tree, reader, "from server.core import content_placement, leases\n")
    assert census.check(tree, registered=()) == [
        f"{reader} imports server.core.leases and assigns no LEASE_KINDS"
    ]
    _plant(tree, reader, "from server.core import content_placement, leases\n\nLEASE_KINDS = ()\n")
    assert census.check(tree, registered=()) == []


@pytest.mark.parametrize(
    "imports",
    [
        "from server.core import content_directory, leases",
        "from server.core import content_directory\nfrom server.core.leases import holding",
        "import server.core.content_directory\nimport server.core.leases as lk",
    ],
)
def test_a_content_module_that_imports_leases_declares_its_kinds(tree: Path, imports: str) -> None:
    _plant(tree, PLANTED, f"{imports}\n")
    assert census.check(tree, registered=()) == [
        f"{PLANTED} imports server.core.leases and assigns no LEASE_KINDS"
    ]
    _plant(tree, PLANTED, f"{imports}\nLEASE_KINDS: tuple[str, ...] = ()\n")
    assert census.check(tree, registered=()) == []


@pytest.mark.parametrize(
    "declared",
    [
        '["planted-a"]',
        '"planted-a"',
        '("planted-a:x",)',
        '("",)',
        "tuple(KINDS)",
        "(OTHER,)",
        "(COUNT,)",
    ],
)
def test_a_lease_kinds_declaration_the_census_cannot_read_fails(tree: Path, declared: str) -> None:
    _plant_module(tree, f'KIND = "planted-a"\nLEASE_KINDS = {declared}\nCOUNT = 2\n')
    assert census.check(tree, registered=()) == [
        f"{PLANTED}:4: LEASE_KINDS is not a tuple of lease kinds"
    ]


def test_a_lease_kind_may_name_the_constant_its_lease_names_are_built_from(tree: Path) -> None:
    _plant_module(
        tree,
        'WRITER = "planted-writer"\nWARM: str = "planted-warm"\nLEASE_KINDS = (WRITER, WARM)\n\n\n'
        "async def run_pass(ns: str) -> None:\n"
        '    async with leases.holding(f"{WRITER}:{ns}", ttl_s=30):\n'
        "        pass\n",
    )
    assert census.check(tree, registered=()) == [
        "lease planted-warm has no fault case or census row",
        "lease planted-writer has no fault case or census row",
    ]


def test_a_content_module_without_leases_needs_no_declaration(tree: Path) -> None:
    _plant(tree, PLANTED, "from server.core import content_directory\n")
    assert census.check(tree, registered=()) == []


def test_the_shard_tables_are_read_from_every_create_and_drop(tree: Path) -> None:
    _plant_migration(
        tree,
        "001_init.sql",
        "-- CREATE TABLE old_thing (x UInt8);\n"
        "/* CREATE TABLE older_thing (x UInt8); */\n"
        "CREATE TABLE IF NOT EXISTS {database}.heads (x UInt8) ENGINE = MergeTree ORDER BY x;\n"
        "CREATE OR REPLACE TABLE {database}.segments (x UInt8) ENGINE = Memory;\n"
        "create table `{database}`.`vector codes` (x UInt8) ENGINE = Memory;\n"
        'CREATE TABLE "batch log" (x UInt8) ENGINE = Memory;\n'
        "CREATE TABLE scratch (x UInt8) ENGINE = Memory;\n",
    )
    _plant_migration(tree, "002_drop.sql", "DROP TABLE IF EXISTS {database}.scratch SYNC;\n")
    assert census.shard_tables(tree) == {"heads", "segments", "vector codes", "batch log"}


@pytest.mark.parametrize("worker", ["content_space", "content_metering", "content_retired_purge"])
def test_the_reason_rows_pass_their_workers(tree: Path, worker: str) -> None:
    _plant_module(tree, "LEASE_KINDS = ()\n")
    _plant_worker(tree, worker)
    (row,) = [m for m in census.MECHANISMS if worker in m.workers]
    assert row.reason and not any(row.cases.values())
    assert census.check(tree, registered=()) == []


@pytest.mark.parametrize(
    ("kind", "name", "owner", "case"),
    [
        ("worker", "content_recount", "postings-per-namespace", "recount-killed-midway"),
        ("worker", "content_masking", "content-erasure-scopes", "masking-killed"),
        ("worker", "content_compaction", "content-erasure-scopes", "compaction-killed"),
        ("worker", "content_warmth", "resident-vector-search", "warm-up-killed"),
        ("lease", "content-warm", "resident-vector-search", "warm-up-killed"),
        ("table", "hold_waits", "legal-holds-on-content-shards", "hold-after-erasure"),
        ("table", "pass_sets", "content-erasure-scopes", "masking-killed-after-staging"),
    ],
)
def test_an_owned_mechanism_passes_only_on_its_owners_case(
    tree: Path, kind: str, name: str, owner: str, case: str
) -> None:
    if kind == "table":
        _plant_table(tree, name)
    elif kind == "lease":
        _plant_module(tree, f"LEASE_KINDS = ({name!r},)\n")
    else:
        _plant_module(tree, "LEASE_KINDS = ()\n")
        _plant_worker(tree, name)
    covers = {"tables": (name,)} if kind == "table" else {f"{kind}s": (name,)}
    what = f"{kind} {name}"
    assert census.check(tree, registered=()) == [f"{what} has no fault case or census row"]
    reason = _row("planted", **{f"{'shard_table' if kind == 'table' else kind}s": (name,)})
    rows = (replace(reason, reason="planted"),)
    assert census.check(tree, census.MECHANISMS + rows, registered=()) == [
        f"{what}: row planted must name {owner}, which owns it"
    ]
    other = "content-writers" if owner != "content-writers" else "access-groups"
    stray = _case("writer-takeover-mid-batch", other, **covers)
    assert census.check(tree, registered=(stray,)) == [
        f"{what}: {owner} owns it and has no case or row for it"
    ]
    owners = _case(case, owner, **covers)
    assert census.check(tree, registered=(owners,)) == []
    # Another owner's case may list it too, beside its owner's case or row.
    assert census.check(tree, registered=(owners, stray)) == []
    owed = replace(reason, owner=owner)
    assert census.check(tree, census.MECHANISMS + (owed,), registered=(stray,)) == []
    # Its owner's case replaces the row, whatever it names.
    assert census.check(tree, census.MECHANISMS + rows, registered=(owners,)) == [
        f"{what}: covered by a case, so row planted goes"
    ]


def test_two_owners_cases_may_fault_the_writer_lease() -> None:
    writer = _case("writer-takeover-mid-batch", "content-writers", leases=("content-writer",))
    revocation = _case(
        "lease-lost-during-revocation", "permission-feed-evidence", leases=("content-writer",)
    )
    registered = tuple(CASES.values())
    assert census.check(ROOT, registered=(*registered, writer, revocation)) == []
    assert census.check(ROOT, registered=(*registered, revocation)) == [
        "lease content-writer: content-writers owns it and has no case or row for it"
    ]


def test_a_table_named_only_by_its_owners_row_passes_until_a_case_replaces_it(
    tree: Path,
) -> None:
    _plant_table(tree, "heads")
    owed = (_row("shard table heads", shard_tables=("heads",), owner="content-writers"),)
    assert census.check(tree, census.MECHANISMS + owed, registered=()) == []
    covering = _case("crash-before-sync-entries", "content-writers", tables=("heads",))
    assert census.check(tree, census.MECHANISMS + owed, registered=(covering,)) == [
        "table heads: covered by a case, so row shard table heads goes"
    ]
    assert census.check(tree, registered=(covering,)) == []


def test_a_case_of_another_owner_does_not_replace_an_owner_row(tree: Path) -> None:
    """Whichever change lands first lists every table its case exercises; the rows of the
    tables' owners stay until the owners' cases land."""
    _plant_table(tree, "heads")
    _plant_migration(
        tree,
        "002_vector_codes.sql",
        "CREATE TABLE {database}.vector_codes (list UInt16) ENGINE = MergeTree ORDER BY list;\n",
    )
    owed = (
        _row("shard table heads", shard_tables=("heads",), owner="content-writers"),
        _row(
            "shard table vector_codes",
            shard_tables=("vector_codes",),
            owner="resident-vector-search",
        ),
    )
    stray = _case(
        "restored-vectors-of-erased-document",
        "content-backup-restore",
        tables=("vector_codes", "heads"),
    )
    assert census.check(tree, census.MECHANISMS + owed, registered=(stray,)) == []
    writers = _case("crash-before-sync-entries", "content-writers", tables=("heads",))
    assert census.check(tree, census.MECHANISMS + owed, registered=(stray, writers)) == [
        "table heads: covered by a case, so row shard table heads goes"
    ]


def test_a_row_naming_an_owner_outside_the_plan_or_two_answers_fails(tree: Path) -> None:
    rows = (
        _row("planted owner", shard_tables=("planted",), owner="no-such-change"),
        _row("planted both", shard_tables=("other",), owner="content-writers", reason="x"),
    )
    assert census.check(tree, census.MECHANISMS + rows, registered=()) == [
        "planted owner: owner no-such-change has no cases in the plan",
        "planted both: names both an owner and a reason",
    ]
