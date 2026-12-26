"""Domain packages keep their import contract.

server/ is organised by domain (server/<domain>/) and, inside a domain, by
layer:

  api      the operations' wire contract (Operation declarations, models)
  app      handlers and orchestration
  domain   pure logic and typed values: no I/O
  store    ClickHouse repositories and row builders
  workers  background loops

This test reads every module under server/ with ast (function-level imports
included), classifies both ends of each server import by path, and checks the
rules below. Imports that break a rule today are listed in
package_contract_allowlist.txt; the test fails on a new violation and on an
allow-list line that no longer occurs, so the list only shrinks. It also
imports the memory read paths and the source profile modules first in a fresh
process, where an import cycle shows that a test session, which imports them
after other modules, hides.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "server"
ALLOWLIST = Path(__file__).with_name("package_contract_allowlist.txt")

DOMAINS = frozenset(
    {
        "memory",
        "code",
        "tracker",
        "erasure",
        "tasks",
        "knowledge",
        "identity",
        "insights",
        "assistant",
        "help",
        "live",
    }
)
LAYERS = ("api", "app", "domain", "store", "workers")
# Platform packages: shared services every domain may use.
PLATFORM = frozenset(
    {
        "auth",
        "clients",
        "embedding",
        "llm",
        "observability",
        "settings",
        "storage",
        "transport",
        "cli",
        "operations",
        "workers",
        "router",
    }
)
# core modules that do I/O: domain code must not import them.
CORE_IO = (
    "server.core.ch",
    "server.core.schema",
    "server.core.idempotency",
    "server.core.ratelimit_shared",
    "server.core.namespace_write_marks",
    "server.core.unconfirmed",
    "server.core.hosts",
    "server.core.webhooks",
    "server.core.leases",
    "server.core.sealed_keys",
    "server.core.governance_journal",
    "server.core.governance_journal_store",
    "server.core.store",
    "server.core.object_store",
    "server.core.vectors.index.state",
    "server.core.vectors.index.pg_state",
    "server.core.vectors.index.build",
    "server.core.vectors.index.budget",
    "server.core.vectors.index.methods",
    "server.core.audit_keys",
    "server.core.pg_audit_keys",
    "server.core.vectors.index.staging",
    "server.core.vectors.index.class_store",
    "server.core.vectors.index.class_index",
)
# Core modules a CORE_IO prefix names by spelling alone, which do no I/O: the bound
# parameter renderers a domain's SQL builder binds a list with.
CORE_PURE = frozenset({"server.core.ch_params"})


def _module_name(path: Path) -> str:
    rel = path.relative_to(ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def classify(module: str) -> tuple[str, str]:
    """(package, layer) for a server module; layer is '' outside a domain."""
    parts = module.split(".")
    if len(parts) < 2 or parts[0] != "server":
        return ("external", "")
    top = parts[1]
    if top in DOMAINS:
        layer = parts[2] if len(parts) > 2 and parts[2] in LAYERS else ""
        return (top, layer)
    if top == "core":
        return ("core", "")
    if top in PLATFORM:
        return (top, "")
    return ("root", "")  # server.main, server/__init__


def _is_wire_models(module: str) -> bool:
    """A domain's wire models module: `server.<domain>.api.models` or `.models_<group>`."""
    parts = module.split(".")
    return len(parts) >= 4 and parts[2] == "api" and parts[3].startswith("models")


def allowed(importer: str, imported: str) -> bool:
    ipkg, ilayer = classify(importer)
    tpkg, tlayer = classify(imported)
    if tpkg == "external" or ipkg == "root":
        return True  # server.main is the composition root: it wires every package
    if ipkg in DOMAINS:
        same = tpkg == ipkg
        if tpkg in DOMAINS:
            rules = {
                "domain": {"domain"},
                "store": {"domain"},
                "api": {"domain", "api"} | ({"app"} if same else set()),
                "app": ({"api", "app", "domain", "store"} if same else {"app", "domain"}),
                "workers": ({"app", "domain", "store"} if same else {"app", "domain"}),
                "": set(LAYERS),
            }
            if not same and ilayer in {"app", "workers"} and _is_wire_models(imported):
                # Calling another domain's handler takes its input model: the wire
                # models are data, never its Operation declarations (api.ops*).
                return True
            return (tlayer or "") in rules.get(ilayer, set()) or (same and ilayer == tlayer)
        if tpkg == "core":
            io = imported.startswith(CORE_IO) and imported not in CORE_PURE
            return not (ilayer == "domain" and io)
        if ilayer == "domain":
            return tpkg == "settings"
        if ilayer == "store":
            return tpkg in {"settings", "observability", "storage"}
        if ilayer == "api":
            return tpkg in {"operations", "settings"}
        return tpkg not in {"transport", "cli", "root"}
    # Platform and core packages never reach into a domain package.
    if tpkg in DOMAINS:
        # The registry reads a domain's api (its operations); the worker registry
        # names its loops. The CLI and the transports are outer adapters: the
        # transports bind a request to a domain's handlers and policies, so they
        # read its api, app and domain, never its store or workers directly.
        if ipkg == "cli":
            return True
        if ipkg == "transport":
            return tlayer in {"api", "app", "domain"}
        if ipkg == "operations":
            return tlayer == "api"
        if ipkg == "workers":
            return tlayer == "workers"
        return False
    if ipkg == "core":
        return tpkg == "core" or tpkg == "settings"
    if ipkg == "settings":
        return tpkg in {"core", "settings"}
    return True


def _imports(path: Path, module: str) -> set[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    pkg = module if path.name == "__init__.py" else module.rpartition(".")[0]
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = pkg.split(".")
                anchor = anchor[: len(anchor) - (node.level - 1)]
                base = ".".join([*anchor, base] if base else anchor)
            out.add(base)
            out.update(f"{base}.{a.name}" for a in node.names)
    return {m for m in out if m.startswith("server.")}


def _known(modules: set[str], name: str) -> str | None:
    while name and name not in modules:
        name = name.rpartition(".")[0]
    return name or None


def violations() -> set[str]:
    paths = {_module_name(p): p for p in SERVER.rglob("*.py") if "__pycache__" not in p.parts}
    modules = set(paths)
    found: set[str] = set()
    for module, path in paths.items():
        for name in _imports(path, module):
            target = _known(modules, name)
            if target and target != module and not allowed(module, target):
                found.add(f"{module} -> {target}")
    return found


def _allowlist() -> set[str]:
    return {
        line.strip()
        for line in ALLOWLIST.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    }


def test_no_new_contract_violation() -> None:
    new = sorted(violations() - _allowlist())
    assert not new, "imports that break the package contract:\n" + "\n".join(new)


def test_the_allowlist_only_shrinks() -> None:
    stale = sorted(_allowlist() - violations())
    assert not stale, (
        "allow-listed imports no longer occur; delete these lines from "
        f"{ALLOWLIST.name}:\n" + "\n".join(stale)
    )


def test_classify_reads_the_layout() -> None:
    assert classify("server.erasure.store.census") == ("erasure", "store")
    assert classify("server.core.ch") == ("core", "")
    assert classify("server.operations.base") == ("operations", "")
    assert classify("server.workers.registry") == ("workers", "")
    assert not allowed("server.erasure.domain.x", "server.core.ch")
    assert allowed("server.memory.domain.x", "server.core.ch_params")
    assert not allowed("server.memory.domain.x", "server.core.ch_writes")
    assert allowed("server.erasure.app.saga", "server.erasure.store.census")
    assert not allowed("server.tasks.app.transitions", "server.erasure.store.census")
    assert not allowed("server.core.budgets", "server.tasks.app.transitions")
    assert allowed("server.transport.gates", "server.identity.app.policy_gate")
    assert not allowed("server.transport.http", "server.memory.store.rows")
    assert not allowed("server.operations.registry", "server.memory.app.search")
    assert allowed("server.memory.app.fanout", "server.knowledge.api.models_knowledge")
    assert not allowed("server.memory.app.fanout", "server.knowledge.api.ops_knowledge")
    assert not allowed("server.memory.domain.x", "server.knowledge.api.models_knowledge")
    # One plane's pure logic may build on another's: the tracker feed's shared composer.
    assert allowed("server.tracker.domain.github_feed", "server.knowledge.domain.kinds.issues")


def _all_imports(path: Path) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            out.add(node.module)
    return out


def _importers(root: Path, banned: tuple[str, ...]) -> list[str]:
    return sorted(
        f"{p.relative_to(ROOT)} imports {name}"
        for p in root.rglob("*.py")
        if "__pycache__" not in p.parts
        for name in _all_imports(p)
        if name in banned or name.startswith(tuple(f"{b}." for b in banned))
    )


# The one knowledge module that reads a container: a workspace export's ZIP, opened with
# the standard library under bounds checked before each step, and never extracted
# (docs/architecture/document-extraction.md, "The service boundary").
_ARCHIVE_READER = "server/knowledge/app/archive_parts.py imports zipfile"
# The one knowledge module that reads mail: an `.eml` or `.mbox` upload, with the standard
# library's parser over a bounded count of messages, decoding no attachment (the same page).
_MAIL_READER = [
    "server/knowledge/domain/mail_upload.py imports email",
    "server/knowledge/domain/mail_upload.py imports email.message",
    "server/knowledge/domain/mail_upload.py imports email.utils",
]


def test_the_server_parses_no_original_and_the_extractor_reads_no_server_code() -> None:
    """Every original is parsed in an extractor service (extractor/loom_extractor/);
    the server reads only the artifact it returns. The knowledge plane also uses
    no parser library of its own, apart from the workspace export's ZIP reader and
    the mail upload reader."""
    assert not _importers(SERVER, ("loom_extractor", "sqlglot", "pypdf"))
    banned = ("tomllib", "html.parser", "zipfile", "xml", "email", "mailbox")
    assert _importers(SERVER / "knowledge", banned) == [_ARCHIVE_READER, *_MAIL_READER]
    assert not _importers(ROOT / "extractor", ("server",))


def test_the_rename_domain_reads_only_the_code_domain_and_the_standard_library() -> None:
    """A rename plan's pure parts take tree-sitter objects and file bytes as arguments,
    so a plan can be built and tested from any facts without a parser or a store."""
    code = SERVER / "code" / "domain"
    modules = [code / "identifiers.py", *sorted((code / "rename").glob("*.py"))]
    outside = sorted(
        f"{p.relative_to(ROOT)} imports {name}"
        for p in modules
        for name in _all_imports(p)
        if name.partition(".")[0] not in sys.stdlib_module_names
        and not name.startswith("server.code.domain.")
    )
    assert len(modules) > 2 and not outside


def test_the_follow_engine_imports_only_the_code_plane_and_the_core() -> None:
    """The engine follows any anchor table through its subject and reads no setting; the
    domain rules let one plane's app import another's, so this names the engine's modules."""
    engine = [
        SERVER / "code" / "app" / "anchor_follow.py",
        SERVER / "code" / "app" / "anchor_reads.py",
        SERVER / "code" / "domain" / "anchor_rows.py",
    ]
    assert not [
        f"{p.relative_to(ROOT)} imports {name}"
        for p in engine
        for name in _all_imports(p)
        if name.partition(".")[0] == "server"
        and not name.startswith(("server.code.", "server.core."))
    ]


def test_the_memory_read_paths_import_first_in_a_fresh_process() -> None:
    # `attribution_settings` imports `attribution_optout` where it calls it: imported at
    # module load, it closed a cycle through the memory read paths and the namespace
    # registry, and `consolidate` imported first failed on a partially initialized module.
    done = subprocess.run(
        [sys.executable, "-c", "import server.memory.app.consolidate"],
        cwd=ROOT,
        env={**os.environ, "LOOM_ENV_FILE": ""},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]


def test_the_source_profile_modules_import_first_in_a_fresh_process() -> None:
    # `source_profile` imports `item_links_read` where it reads it: at module load it
    # would close a cycle through `findings` and `item_links_write`, which reads
    # `source_profile` as it loads, and either module imported first would fail on a
    # partially initialized module.
    for module in ("server.knowledge.app.source_profile", "server.knowledge.app.boilerplate"):
        done = subprocess.run(
            [sys.executable, "-c", f"import {module}"],
            cwd=ROOT,
            env={**os.environ, "LOOM_ENV_FILE": ""},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert done.returncode == 0, (module, done.stderr[-2000:])
