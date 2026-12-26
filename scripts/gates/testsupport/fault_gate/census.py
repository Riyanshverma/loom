"""The mechanisms the fault gate covers: one row each, with what it protects, where its
code is, main's tests that already exercise it under failure, and the gate's cases that
fill what they lack.

Each row names its cases per profile, and where a mode documents a weaker guarantee than
the Postgres authority's, the bound its profile checks in its place.

`check(root)` names what is wrong with the census against a source tree: an anchor that no
longer exists, a row with no case and no reason, a profile the gate does not run or a case
its profile's timeline does not run, and a mechanism the tree has and the census lacks (an
UNLOGGED table or a `loom.*_deliveries` table in schemas/pg_migrations, a value of the
erasure ScopeType). A mechanism that is added later adds its row and its case in its own
change. Org move has no row: it has no design yet (docs/architecture/cells.md, "An org stays
in its cell").

Content shards add three triggers: every table the content-shard schema's migrations create
and no later one drops, every worker of server/workers/registry.py whose module is a content
module or imports one, and every lease kind in a `LEASE_KINDS` tuple (content_mechanisms
names the modules whose tuple is read and those that must assign one). A content module
imports the content directory or the shard reader (server/core/content_placement.py), one of
which every path to a shard reads, or a content module of its own domain (its package under
server/, such as server/knowledge/), since a worker or an app module sits a few imports
above the store module that reads a shard. Each mechanism needs a fault case of the content
profile that lists it (cases.py), or a row: one naming the change whose case will cover it
(`owner`), or one saying why no case is needed (`reason`). A case of the owner replaces an
owner row, and any case a reason row. A mechanism the plan gives to one owner (cases.OWNED)
needs that owner's case or row, and other owners' cases may list it too. Several passes hold
no lease of their own, so the worker list is what makes them visible.
"""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from collections.abc import Container, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from scripts.gates.testsupport.fault_gate import cases as content_cases
from scripts.gates.testsupport.fault_gate import schedule
from scripts.gates.testsupport.fault_gate.schedule import CASES, PROFILES


@dataclass(frozen=True)
class Mechanism:
    name: str
    protects: str
    # Code anchors: a path, or `path::symbol` for a name the file defines.
    code: tuple[str, ...]
    # Main's tests that already cover the mechanism under failure (paths).
    tests: tuple[str, ...]
    # Profile (schedule.PROFILES) -> the gate's cases (schedule.CASES) whose runs in that
    # profile cover it.
    cases: Mapping[str, tuple[str, ...]]
    # The Postgres tables the row stands for, as `loom.<name>`.
    tables: tuple[str, ...] = ()
    # The erasure scope type the row stands for.
    scope: str = ""
    # The weaker guarantee a mode documents for it, which that profile checks instead.
    bound: str = ""
    # The content-shard tables, lease kinds and workers the row stands for.
    shard_tables: tuple[str, ...] = ()
    leases: tuple[str, ...] = ()
    workers: tuple[str, ...] = ()
    # A row no case covers yet: the change whose case will (a key of cases.PLAN), or why the
    # mechanism needs no case.
    owner: str = ""
    reason: str = ""


_PG = ("postgres",)
_REPLICATED = ("postgres", "clickhouse")


def _on(profiles: tuple[str, ...], *cases: str) -> dict[str, tuple[str, ...]]:
    """The same cases in each of `profiles`."""
    return {p: cases for p in profiles}


_DRILLS = (
    "tests/integration/test_pg_online_index_durability.py",
    "tests/integration/test_cell_restore_durability.py",
    "tests/integration/test_cell_place_durability.py",
)
_REPLICAS = (
    "tests/integration/test_two_replica_recovery.py",
    "tests/integration/test_governance_journal_replicas.py",
)
_PROXY = (
    "tests/integration/test_ch_fault_injection.py",
    "tests/integration/test_graph_retirement_chaos.py",
    "tests/integration/test_past_time_faults.py",
)
_SAGA = (
    "server/erasure/app/saga.py::run_erasure_detached",
    "server/erasure/app/saga_steps.py",
    "server/erasure/workers/recovery.py",
    "server/erasure/store/census.py::residue_census",
)
_DELIVERY = "server/memory/app/pg_delivery.py::deliver_namespace"


def _delivery(table: str, migration: str, tests: tuple[str, ...]) -> Mechanism:
    return Mechanism(
        name=table.removeprefix("loom."),
        protects="what a Postgres commit still owes ClickHouse, sent once and fenced",
        code=(f"schemas/pg_migrations/{migration}", _DELIVERY),
        tests=tests,
        cases=_on(_PG, "F1a", "F1b", "F2", "F3", "F5", "R"),
        tables=(table,),
    )


def _saga(scope: str, tests: tuple[str, ...], *, during: bool) -> Mechanism:
    """F4 erases every scope type in the profiles that run it; `during`: the quiet
    erasures sent while a fault holds erase this one too."""
    cases: dict[str, tuple[str, ...]] = {}
    for profile in PROFILES:
        faults = schedule.erased_during(profile) if during else ()
        if "F4" in schedule.cases(profile):
            faults = ("F4", *faults)
        if faults:
            cases[profile] = (*faults, "I2")
    return Mechanism(
        name=f"erasure saga ({scope})",
        protects="no row of an erased scope stays or comes back",
        code=(*_SAGA, "server/erasure/api/erasure.py::ScopeType"),
        tests=("tests/integration/test_erasure.py", *tests),
        cases=cases,
        scope=scope,
    )


MECHANISMS: tuple[Mechanism, ...] = (
    Mechanism(
        name="memory journal",
        protects="an acknowledged memory commit is kept and published in order",
        code=("schemas/pg_migrations/042_memory_journal.sql", _DELIVERY),
        tests=("tests/integration/test_pg_journal_partitions.py", *_DRILLS),
        cases=_on(_PG, "F1a", "F1b", "F5", "I1", "R"),
        tables=("loom.memory_journal",),
    ),
    _delivery(
        "loom.memory_deliveries",
        "001_memory_authority.sql",
        ("tests/integration/test_pg_durable_publish.py", "tests/integration/test_pg_lanes.py"),
    ),
    _delivery(
        "loom.knowledge_deliveries",
        "002_knowledge_documents.sql",
        ("tests/integration/test_pg_sealed_documents.py",),
    ),
    _delivery(
        "loom.content_deliveries",
        "068_content_deliveries.sql",
        ("tests/integration/test_content_deliveries.py",),
    ),
    _delivery(
        "loom.mirror_deliveries",
        "079_mirror_deliveries.sql",
        ("tests/integration/test_pg_mirrors_pg.py",),
    ),
    _delivery(
        "loom.summary_deliveries",
        "057_summary_deliveries.sql",
        ("tests/integration/test_pg_authority.py",),
    ),
    Mechanism(
        name="vector stage",
        protects="a version's vectors reach ClickHouse, or a stub is sent and embedded again",
        code=("schemas/pg_migrations/042_memory_journal.sql", "server/memory/app/pg_delivery.py"),
        tests=("tests/integration/test_pg_delivery_barrier.py",),
        cases=_on(_PG, "F1a", "F1b", "F7", "R"),
        tables=("loom.memory_vector_stage",),
    ),
    Mechanism(
        name="publication lanes and lease",
        protects="one sender per lane; a late send is refused, a lapsed claim is sent again",
        code=(
            "server/memory/app/pg_lanes.py::Lanes",
            "server/core/pg_lease.py::PublicationPending",
            "server/core/rmt_carry.py",
        ),
        tests=("tests/integration/test_pg_lanes.py", *_PROXY),
        cases=_on(_PG, "F2", "F3", "F5", "R"),
    ),
    Mechanism(
        name="confirmed publication",
        protects="a row is served only once every replica shows it",
        code=(
            "server/core/unconfirmed.py::marker",
            "server/memory/store/visibility.py::confirm",
            "server/memory/store/visibility.py::sweep",
            "server/memory/app/pg_delivery.py::_sweep",
        ),
        tests=("tests/integration/test_pg_delivery_barrier.py", *_REPLICAS),
        cases=_on(_PG, "F2", "F3", "F8a", "I2", "R"),
        tables=("loom.memory_unconfirmed",),
    ),
    Mechanism(
        name="read barrier",
        protects="a read sees every write acknowledged before it began",
        code=("server/memory/store/pg_memory.py::barrier",),
        tests=("tests/integration/test_pg_delivery_barrier.py",),
        cases=_on(_PG, "F2", "F8a", "I1"),
    ),
    Mechanism(
        name="head validation",
        protects="a search hit is served only at its Postgres head's version",
        code=("server/memory/app/search/pg_validation.py::stale_flags",),
        tests=("tests/integration/test_pg_validation_probes.py",),
        cases=_on(_PG, "F2", "F3", "I1", "I2"),
    ),
    Mechanism(
        name="write admission",
        protects="a write's conflict check sees what was published before it",
        code=("server/memory/app/pg_admission.py::wait_confirmed",),
        tests=("tests/integration/test_pg_commit_generation.py",),
        cases=_on(_PG, "F2", "F5", "I1"),
    ),
    Mechanism(
        name="fenced leases and the election fence",
        protects="one workers holder at a time; a stale term's leader write matches nothing",
        code=(
            "server/core/leases.py",
            "server/core/election_fence.py::fence",
            "schemas/pg_migrations/045_leases.sql",
        ),
        tests=(
            "tests/integration/test_election_fence_pg.py",
            "tests/integration/test_lease_rows_pg.py",
            "tests/integration/test_lease_wave_live_ch.py",
        ),
        cases=_on(_REPLICATED, "F5", "F6"),
        tables=("loom.leases",),
        bound=(
            "ClickHouse-only holds a lease as a KeeperMap key, which has no fencing token: a"
            " statement a deposed holder sent still lands (server/core/leases.py). F6 releases"
            " the held statements after a takeover and judges the invariants, not the"
            " stale-term check"
        ),
    ),
    Mechanism(
        name="write fence",
        protects=(
            "a ClickHouse-only write never lands beneath a delete; a leased send that starts"
            " past its deadline writes nothing"
        ),
        code=(
            "server/core/lease_writes.py::fenced",
            "server/memory/app/write_fence.py",
            "server/core/ch.py::start_guard",
        ),
        tests=(
            "tests/integration/test_fence_admission_live_ch.py",
            "tests/integration/test_carry_fence_live_ch.py",
            *_PROXY,
        ),
        cases={"clickhouse": ("F2", "F5", "I1"), "lite": ("F5", "I1")},
    ),
    Mechanism(
        name="one replica per deployment",
        protects=(
            "every process reads the replica that acknowledged its writes; a replica lost and"
            " started again catches up to them"
        ),
        code=(
            "server/cli/doctor.py::_doctor_replica_consistency_check",
            "server/core/ch_writes.py::committed_insert_settings",
        ),
        tests=_REPLICAS,
        cases=_on(("clickhouse",), "F8a", "F8b", "I1", "R"),
    ),
    Mechanism(
        name="Lite engine directory",
        protects="an acknowledged write survives a crash of the one Lite process",
        code=("server/core/chdb.py::prepare",),
        tests=("tests/unit/test_chdb.py",),
        cases=_on(("lite",), "F5", "I1"),
    ),
    Mechanism(
        name="org scan slots",
        protects="an org's searches hold at most its slots; a failover empties them",
        code=("schemas/pg_migrations/043_org_scan_slots.sql", "server/core/scan_slots.py"),
        tests=("tests/integration/test_org_scan_slots_pg.py",),
        cases=_on(_PG, "F1a", "F1b"),
        tables=("loom.org_scan_slots",),
    ),
    _saga("user_id", ("tests/integration/test_erasure_memory_principals.py",), during=True),
    _saga("namespace", ("tests/integration/test_erasure_replicated_ch.py",), during=True),
    _saga("namespace_list", ("tests/integration/test_namespace_erasure_shadow.py",), during=False),
    _saga("session", ("tests/integration/test_pg_threads_pg.py",), during=True),
    _saga("speaker", ("tests/integration/test_speaker_erasure.py",), during=False),
    Mechanism(
        name="compaction",
        protects="an erased row's parts are rewritten without it",
        code=("server/erasure/store/reclaim.py", "server/erasure/workers/reclaim.py"),
        tests=("tests/integration/test_erasure_compaction_pass_ch.py",),
        cases=_on(_REPLICATED, "F4", "I2"),
    ),
    Mechanism(
        name="org deletion",
        protects="a deleted org's rows are erased after the stop wait",
        code=(
            "server/erasure/app/org_delete.py::stop_bound_s",
            "server/erasure/store/org_scope.py",
            "server/erasure/store/org_deletions.py",
        ),
        tests=("tests/integration/test_election_fence_pg.py",),
        cases=_on(_REPLICATED, "F4", "I2"),
    ),
    Mechanism(
        name="content-key retirement",
        protects="an erased content key's old wrap is deleted",
        code=("server/core/content_keys.py", "server/erasure/store/key_retirement.py"),
        tests=("tests/integration/test_pg_content_keys.py",),
        cases=_on(_PG, "F4", "I2"),
    ),
    Mechanism(
        name="router directory",
        protects="every org op goes through the router; an org is placed once",
        code=("server/router/app.py", "server/identity/app/orgs.py"),
        tests=("tests/integration/test_router_directory_pg.py",),
        cases=_on(_PG, "F1a", "F1b", "F4", "I3"),
    ),
    Mechanism(
        name="restore reconcile",
        protects="an unconfirmed failover is reconciled before Loom starts again",
        code=("server/cli/restore.py",),
        tests=("tests/integration/test_restore_reconcile.py", *_DRILLS),
        cases=_on(_PG, "F1b", "I1", "R"),
    ),
    # Content-shard workers no invariant rests on, which hold no lease of their own.
    Mechanism(
        name="content space pass",
        protects="storage: a partition's ciphertext whose key is already gone",
        code=(),
        tests=(),
        cases={},
        workers=("content_space",),
        reason="it touches only sealed rows whose keys are already gone",
    ),
    Mechanism(
        name="content metering",
        protects="per-namespace usage and byte quotas",
        code=(),
        tests=(),
        cases={},
        workers=("content_metering",),
        reason="it writes only usage counts, which it counts again each hour",
    ),
    Mechanism(
        name="content retired-version purge",
        protects="the retention of imported and deleted versions",
        code=(),
        tests=(),
        cases={},
        workers=("content_retired_purge",),
        reason=(
            "it deletes only versions past their retention that no hold keeps, so a purge"
            " killed midway leaves rows its next run deletes"
        ),
    ),
)

_UNLOGGED = re.compile(r"CREATE\s+UNLOGGED\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(loom\.\w+)", re.I)
_DELIVERIES = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(loom\.\w+_deliveries)\b", re.I
)


def unlogged_tables(root: Path) -> set[str]:
    return _tables(root, _UNLOGGED)


def delivery_tables(root: Path) -> set[str]:
    return _tables(root, _DELIVERIES)


def _tables(root: Path, pattern: re.Pattern[str]) -> set[str]:
    found: set[str] = set()
    for path in sorted((root / "schemas" / "pg_migrations").glob("*.sql")):
        found.update(pattern.findall(path.read_text()))
    return found


def scope_types(root: Path) -> set[str]:
    """The values of ScopeType in server/erasure/api/erasure.py."""
    tree = ast.parse((root / "server" / "erasure" / "api" / "erasure.py").read_text())
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "ScopeType" for t in node.targets)
            and isinstance(node.value, ast.Subscript)
        ):
            values = node.value.slice
            items = values.elts if isinstance(values, ast.Tuple) else [values]
            return {str(i.value) for i in items if isinstance(i, ast.Constant)}
    raise AssertionError("server/erasure/api/erasure.py no longer assigns ScopeType")


CONTENT_MIGRATIONS = "schemas/content_migrations"
# The content directory and the shard reader: every path to a shard imports one of them.
CONTENT_ROOTS = frozenset({"server.core.content_directory", "server.core.content_placement"})
_LEASES = "server.core.leases"
# A module the census reads lease kinds from assigns this name a tuple of the kinds it
# takes, each a lease name's text before its first ':', written as a string or as the name
# of a string the module assigns.
LEASE_KINDS = "LEASE_KINDS"
_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_SHARD_DDL = re.compile(
    r"\b(CREATE|DROP)\s+(?:OR\s+REPLACE\s+)?TABLE\s+(?:IF\s+(?:NOT\s+)?EXISTS\s+)?"
    r"(?:(?:`[^`]+`|\{\w+\}|\w+)\.)?(?:`([^`]+)`|\"([^\"]+)\"|(\w+))",
    re.I,
)


def shard_tables(root: Path) -> set[str]:
    """The tables the content-shard schema's migrations create and no later one drops."""
    found: set[str] = set()
    for path in sorted((root / CONTENT_MIGRATIONS).glob("*.sql")):
        text = _COMMENT.sub("", path.read_text())
        for verb, *names in _SHARD_DDL.findall(text):
            name = next(n for n in names if n)
            if verb.upper() == "CREATE":
                found.add(name)
            else:
                found.discard(name)
    return found


class _Source(NamedTuple):
    path: Path
    tree: ast.Module
    imports: set[str]


def _source(path: Path, text: str) -> _Source:
    tree = ast.parse(text)
    return _Source(path, tree, _imports(tree))


def _module(root: Path, path: Path) -> str:
    """A module's dotted name; a package's is its __init__.py's."""
    parts = path.relative_to(root).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _domain(module: str) -> str:
    """The package of server/ a module belongs to, such as server.knowledge."""
    return ".".join(module.split(".")[:2])


def _imports(tree: ast.Module) -> set[str]:
    """The modules a module imports, each `from a import b` as both a and a.b."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def _assigned(tree: ast.Module, name: str) -> ast.expr | None:
    """The value a module assigns `name` at its top level, or None."""
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if isinstance(target, ast.Name) and target.id == name:
            return value
    return None


def _reach(start: Iterable[str], edges: Mapping[str, Iterable[str]]) -> set[str]:
    """`start` and every module reached from it along `edges`."""
    seen: set[str] = set()
    todo = list(start)
    while todo:
        module = todo.pop()
        if module not in seen:
            seen.add(module)
            todo.extend(edges.get(module, ()))
    return seen


def content_sources(root: Path) -> dict[str, _Source]:
    """Every module of each domain (a package of server/, such as server/knowledge/) where a
    module imports the content directory or the shard reader, by dotted name."""
    domains: set[str] = set()
    for path in (root / "server").rglob("*.py"):
        text = path.read_text()
        # Only a module that names one can import it; most are not parsed.
        named = "content_directory" in text or "content_placement" in text
        if named and CONTENT_ROOTS & _source(path, text).imports:
            domains.add(_domain(_module(root, path)))
    sources: dict[str, _Source] = {}
    for domain in sorted(domains):
        base = root / Path(*domain.split("."))
        for path in sorted(base.rglob("*.py")) if base.is_dir() else [base.with_suffix(".py")]:
            sources[_module(root, path)] = _source(path, path.read_text())
    return sources


def _lease_kind(tree: ast.Module, node: ast.expr) -> str | None:
    """An element of LEASE_KINDS as a kind: a string, or the name of a string the module
    assigns; None for anything else."""
    if isinstance(node, ast.Name):
        node = _assigned(tree, node.id) or node
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        if node.value and ":" not in node.value:
            return node.value
    return None


def lease_kinds(
    root: Path, sources: Iterable[_Source], required: Container[Path]
) -> tuple[set[str], list[str]]:
    """The lease kinds `sources` declare in LEASE_KINDS, and what is wrong with a module's
    declaration: not a tuple of kinds, or missing where a module whose path is in `required`
    imports server/core/leases.py."""
    kinds: set[str] = set()
    problems: list[str] = []
    for path, tree, imports in sources:
        where = path.relative_to(root)
        value = _assigned(tree, LEASE_KINDS)
        if value is None:
            if path in required and _LEASES in imports:
                problems.append(f"{where} imports {_LEASES} and assigns no {LEASE_KINDS}")
            continue
        unreadable = f"{where}:{value.lineno}: {LEASE_KINDS} is not a tuple of lease kinds"
        if not isinstance(value, ast.Tuple):
            problems.append(unreadable)
            continue
        declared = [_lease_kind(tree, e) for e in value.elts]
        if None in declared:
            problems.append(unreadable)
            continue
        kinds.update(k for k in declared if k)
    return kinds, problems


def workers(root: Path) -> dict[str, str]:
    """The rows of server/workers/registry.py's `_WORKERS`: worker name -> its module."""
    tree = ast.parse((root / "server" / "workers" / "registry.py").read_text())
    value = _assigned(tree, "_WORKERS")
    if value is None:
        raise AssertionError("server/workers/registry.py no longer assigns _WORKERS")
    assert isinstance(value, ast.Tuple)
    rows = [e for e in value.elts if isinstance(e, ast.Call) and len(e.args) >= 2]
    return {str(ast.literal_eval(e.args[0])): str(ast.literal_eval(e.args[1])) for e in rows}


def content_workers(
    root: Path, modules: set[str], sources: Mapping[str, _Source]
) -> dict[str, _Source]:
    """The workers whose module is one of `modules` or imports one, each with its module."""
    found: dict[str, _Source] = {}
    for name, module in workers(root).items():
        source = sources.get(module)
        if source is None:
            path = root / Path(*module.split(".")).with_suffix(".py")
            if not path.is_file():
                continue
            source = _source(path, path.read_text())
        if module in modules or source.imports & modules:
            found[name] = source
    return found


def content_mechanisms(root: Path) -> tuple[set[tuple[str, str]], list[str]]:
    """The content mechanisms in the tree as (kind, name), and what is wrong with a module's
    lease kinds.

    A content module imports the content directory or the shard reader, or a content module
    of its own domain: a worker or an app module sits a few imports above the store module
    that reads a shard. The closure stays within a domain, since across domains nearly every
    module reaches every other. LEASE_KINDS is read from every content module, from every
    module of its domain a content module imports at any depth (where a lease helper sits)
    and from the content workers' own modules: reading more only adds kinds a module
    declares. A module that imports the leases must assign it only near the directory and
    the reader: when it imports one of them, is a module of its domain that a module
    importing one of them imports or is a content worker's module. Other modules need not,
    since above a module much of its domain imports sits most of the domain."""
    sources = content_sources(root)
    # Each module's imports of its own domain's modules, and the reverse.
    below = {
        m: {n for n in s.imports if n in sources and _domain(n) == _domain(m)}
        for m, s in sources.items()
    }
    above: dict[str, set[str]] = defaultdict(set)
    for module, names in below.items():
        for name in names:
            above[name].add(module)
    seeds = [m for m, s in sources.items() if CONTENT_ROOTS & s.imports]
    modules = _reach(seeds, above)
    by_worker = content_workers(root, modules, sources)
    near = {n for m in seeds for n in (m, *below[m])}
    worker_sources = {s.path: s for s in by_worker.values()}
    read = {sources[m].path: sources[m] for m in _reach(modules, below)} | worker_sources
    required = {sources[m].path for m in near} | set(worker_sources)
    kinds, problems = lease_kinds(root, [read[p] for p in sorted(read)], required)
    found = {("table", t) for t in shard_tables(root)}
    found |= {("lease", k) for k in kinds}
    found |= {("worker", w) for w in by_worker}
    return found, problems


def _content_keys(
    tables: Iterable[str], leases: Iterable[str], names: Iterable[str]
) -> list[tuple[str, str]]:
    return [
        *(("table", t) for t in tables),
        *(("lease", k) for k in leases),
        *(("worker", w) for w in names),
    ]


def check_content(
    root: Path,
    mechanisms: tuple[Mechanism, ...],
    registered: Iterable[content_cases.Case],
) -> list[str]:
    """What the content census lacks: a content mechanism with no case or row, an owner row
    that stands for no content mechanism, a row a case replaced, and a mechanism the plan
    gives one owner listed by other owners' cases while that owner has no case or row."""
    found, problems = content_mechanisms(root)
    by_case: dict[tuple[str, str], list[content_cases.Case]] = defaultdict(list)
    for case in registered:
        for key in _content_keys(case.tables, case.leases, case.workers):
            by_case[key].append(case)
    by_row: dict[tuple[str, str], list[Mechanism]] = defaultdict(list)
    for m in mechanisms:
        keys = _content_keys(m.shard_tables, m.leases, m.workers)
        for key in keys:
            by_row[key].append(m)
        if not m.owner:
            continue
        if m.owner not in content_cases.PLAN:
            problems.append(f"{m.name}: owner {m.owner} has no cases in the plan")
        if m.reason:
            problems.append(f"{m.name}: names both an owner and a reason")
        if not keys:
            problems.append(f"{m.name}: names an owner but no shard table, lease kind or worker")
    for key in sorted(found | set(by_case) | set(by_row)):
        what = " ".join(key)
        covering = by_case.get(key, [])
        rows = by_row.get(key, [])
        owner = content_cases.OWNED.get(key)
        case_owners = {c.owner for c in covering}
        for row in rows:
            # A case of the mechanism's owner (the plan's, else the row's) replaces the row,
            # and any case a reason row on a mechanism nobody owns. Other owners' cases may
            # list it while the row stands.
            replaced_by = owner or row.owner
            if covering and (not replaced_by or replaced_by in case_owners):
                problems.append(f"{what}: covered by a case, so row {row.name} goes")
            elif owner and row.owner != owner:
                problems.append(f"{what}: row {row.name} must name {owner}, which owns it")
        if covering and owner and owner not in case_owners and all(r.owner != owner for r in rows):
            problems.append(f"{what}: {owner} owns it and has no case or row for it")
        if key in found and not covering and not rows:
            problems.append(f"{what} has no fault case or census row")
    return problems


def _defines(path: Path, symbol: str) -> bool:
    text = path.read_text()
    return bool(
        re.search(rf"^(?:async\s+def|def|class)\s+{re.escape(symbol)}\b", text, re.M)
        or re.search(rf"^{re.escape(symbol)}\s*[:=]", text, re.M)
    )


def _anchor_gone(root: Path, anchor: str) -> bool:
    path, _, symbol = anchor.partition("::")
    file = root / path
    return not file.is_file() or bool(symbol) and not _defines(file, symbol)


def check(
    root: Path,
    mechanisms: tuple[Mechanism, ...] = MECHANISMS,
    registered: Iterable[content_cases.Case] | None = None,
) -> list[str]:
    """What is wrong with the census against the tree at `root`; empty when nothing.
    `registered`: the content profile's cases, cases.CASES by default."""
    problems: list[str] = []
    runs = {p: schedule.cases(p) for p in PROFILES}
    for m in mechanisms:
        if not any(m.cases.values()) and not m.reason and not m.owner:
            problems.append(f"{m.name}: no case of the gate covers it")
        for profile, cases in m.cases.items():
            if profile not in PROFILES:
                problems.append(f"{m.name}: unknown profile {profile}")
                continue
            for c in cases:
                if c not in CASES:
                    problems.append(f"{m.name}: unknown case {c}")
                elif c not in runs[profile]:
                    problems.append(f"{m.name}: {profile} does not run {c}")
        for anchor in (*m.code, *m.tests):
            if _anchor_gone(root, anchor):
                problems.append(f"{m.name}: anchor {anchor} no longer exists")
    tables = {t for m in mechanisms for t in m.tables}
    for table in sorted(unlogged_tables(root) - tables):
        problems.append(f"UNLOGGED table {table} has no row")
    for table in sorted(delivery_tables(root) - tables):
        problems.append(f"delivery table {table} has no row")
    scopes = {m.scope for m in mechanisms}
    for scope in sorted(scope_types(root) - scopes):
        problems.append(f"erasure scope type {scope} has no row")
    content = content_cases.CASES.values() if registered is None else registered
    return problems + check_content(root, mechanisms, content)
