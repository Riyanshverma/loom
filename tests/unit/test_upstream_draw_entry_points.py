"""Every module under `server/` that imports a drawing client, directly or through another
importer whose calls run under its caller's scope, names the scope its upstream calls run
under: a draw outside a scope raises, so an unclassified importer is an upstream call
nobody accounts for. A module that opens its own scope is checked to open one."""

from __future__ import annotations

import ast
import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_SERVER = _REPO / "server"

# The knowledge-source clients: every request they send draws from the upstream budget.
_DRAWING = frozenset(
    f"server.clients.{m}"
    for m in (
        "_vendor",
        "gdrive",
        "gdrive_push",
        "github_issues",
        "google_workspace",
        "linear",
        "notion",
        "recording",
        "slack",
    )
)

_OPENS = "opens"  # the module opens a scope around its own upstream calls
_UNDER = "under"  # its calls run under a caller's scope
_NONE = "none"  # it sends nothing that draws

# Each importer, how its calls are accounted for, and where.
_SCOPED: dict[str, tuple[str, str]] = {
    "server.clients.connected_oauth": (_NONE, "constants and a scope parser; token endpoints"),
    "server.clients.linear_feed": (_NONE, "the operator's feed: linear.graphql_undrawn"),
    "server.insights.app.compliance_sections": (_NONE, "each client's ORIGIN, a host a pack names"),
    "server.knowledge.app.archive_leg": (_NONE, "the turn's error classes; its judge's turn"),
    "server.knowledge.app.boilerplate": (
        _NONE,
        "dependency_checks.down on a re-strip's failure: it fetches nothing, so none names the "
        "upstream",
    ),
    "server.knowledge.app.catalog_stats": (_NONE, "a notice's digest: namespace title, controls"),
    "server.knowledge.app.connected_accounts": (_NONE, "account sign-in: connected_oauth"),
    "server.knowledge.app.connected_sources": (_OPENS, "_add; check, rotate, update: sources'"),
    "server.knowledge.app.connection_routes": (_NONE, "account sign-in: connected_oauth"),
    "server.knowledge.app.crawl_authority": (_UNDER, "source_sync._sync_turn, the op's scope"),
    "server.knowledge.app.crawl_delegation": (_UNDER, "crawl_sources' and the turn's scope"),
    "server.knowledge.app.crawl_expansion": (_UNDER, "crawl_sources' and the turn's scope"),
    "server.knowledge.app.crawl_sources": (_OPENS, "add; check, rotate, update: sources' scope"),
    "server.knowledge.app.dependency_checks": (_UNDER, "the upstream probe: the sync turn's"),
    "server.knowledge.app.github_boards": (_UNDER, "source_sync_github's board step: the turn's"),
    "server.knowledge.app.ingest_run": (
        _NONE,
        "dependency_checks.down with no source to probe; _vendor's errors",
    ),
    "server.knowledge.app.live_provider_search": (_UNDER, "the live broker's budget_scope"),
    "server.knowledge.app.live_search": (_OPENS, "_renew: budget_scope; legs: the broker's"),
    "server.knowledge.app.media_projection": (_UNDER, "sources' add and check op scopes"),
    "server.knowledge.app.media_sources": (_OPENS, "a source media job's: sync_scope per request"),
    "server.knowledge.app.person_directory": (
        _OPENS,
        "member_names: live_scope on the workspace's drawer",
    ),
    "server.knowledge.app.read_item_github": (_UNDER, "a fresh read's verify leg: the broker's"),
    "server.knowledge.app.read_item_native": (_UNDER, "a fresh read's verify leg: the broker's"),
    "server.knowledge.app.recording_discovery": (_UNDER, "source_sync._sync_turn; probe's scope"),
    "server.knowledge.app.recording_summaries": (_UNDER, "source_sync._sync_turn"),
    "server.knowledge.app.revalidation_github": (_UNDER, "source_sync._sync_turn's last phase"),
    "server.knowledge.app.scheduled_probes": (_OPENS, "_run_probe: sync_scope per source"),
    "server.knowledge.app.slack_sources": (_UNDER, "sources' op scopes, the sync turn's"),
    "server.knowledge.app.source_access": (_NONE, "crawl_authority's scope and approval only"),
    "server.knowledge.app.source_draw": (
        _NONE,
        "each kind's METHOD_CLASSES and recording.credential_key, which send nothing",
    ),
    "server.knowledge.app.source_gate": (_NONE, "a constant of source_sync_recording"),
    "server.knowledge.app.source_gates": (_NONE, "a credential's form: client_credentials"),
    "server.knowledge.app.source_gdrive_items": (_UNDER, "source_sync._sync_turn"),
    "server.knowledge.app.source_probes": (_UNDER, "sources' and connected_sources' op scopes"),
    "server.knowledge.app.source_push": (_OPENS, "handle_configure live, renew_drive sync"),
    "server.knowledge.app.source_rules": (_NONE, "constants and a token exchange"),
    "server.knowledge.app.source_set_rules": (_OPENS, "a chat rule's token check: live_scope"),
    "server.knowledge.app.source_sync": (_OPENS, "_sync_turn: sync_scope"),
    "server.knowledge.app.source_sync_connected": (_UNDER, "source_sync._sync_turn"),
    "server.knowledge.app.source_sync_crawl": (_UNDER, "source_sync._sync_turn"),
    "server.knowledge.app.source_sync_github": (_UNDER, "source_sync._sync_turn"),
    "server.knowledge.app.source_sync_linear": (_UNDER, "source_sync._sync_turn"),
    "server.knowledge.app.source_sync_linear_teams": (_UNDER, "source_sync._sync_turn"),
    "server.knowledge.app.source_sync_mirror": (_UNDER, "source_sync._sync_turn"),
    "server.knowledge.app.source_sync_notion": (_UNDER, "source_sync._sync_turn"),
    "server.knowledge.app.source_sync_notion_workspace": (_UNDER, "source_sync._sync_turn"),
    "server.knowledge.app.source_sync_notion_unshare": (_UNDER, "source_sync._sync_turn"),
    "server.knowledge.app.source_sync_recording": (_UNDER, "source_sync._sync_turn"),
    "server.knowledge.app.source_sync_slack": (_UNDER, "source_sync._sync_turn"),
    "server.knowledge.app.sources": (_OPENS, "add: adding_scope; update, check, rotate"),
    "server.knowledge.app.speaker_documents": (_OPENS, "resolve_slack_org: live_scope per token"),
    "server.knowledge.app.store_check": (_OPENS, "_slice: sync_scope"),
    "server.knowledge.app.turn_backfill": (_OPENS, "run_backfill: sync_scope per source"),
    "server.knowledge.app.worklist": (_NONE, "a notice's digest: namespace title, controls row"),
    "server.live.app.broker": (_OPENS, "_attempt: budget_scope around a leg's runner"),
    "server.memory.app.decision_extract": (_NONE, "copy_mining_hold: a sync state read"),
    "server.tracker.app.linear_feed": (_NONE, "the operator's feed: linear.graphql_undrawn"),
}

_OPENS_SCOPE = re.compile(
    r"\b(?:sync_scope|live_scope|adding_scope|budget_scope|upstream_draw\.scope)\("
)


def _modules() -> dict[str, Path]:
    found = {}
    for path in _SERVER.rglob("*.py"):
        parts = path.relative_to(_REPO).with_suffix("").parts
        found[".".join(parts[:-1] if parts[-1] == "__init__" else parts)] = path
    return found


def _imports(text: str, known: dict[str, Path]) -> set[str]:
    """The server modules `text` imports anywhere in its body, a function's included; the
    server imports by absolute name only."""
    out: set[str] = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.add(node.module)
            out.update(f"{node.module}.{a.name}" for a in node.names)
    return out & known.keys()


def _importers() -> set[str]:
    known = _modules()
    # A client module that imports a drawing client, and a module whose calls run under its
    # caller's scope, reach the client for their own importers.
    passes = {m for m, (how, _) in _SCOPED.items() if how == _UNDER}
    # Only a module that names the package of one of those can import one.
    packages = {"server.clients"} | {m.rpartition(".")[0] for m in passes}
    texts = {name: path.read_text() for name, path in known.items()}
    graph = {
        name: _imports(text, known)
        for name, text in texts.items()
        if any(package in text for package in packages)
    }
    reach = set(_DRAWING)
    while (
        grown := {
            n
            for n, deps in graph.items()
            if (n.startswith("server.clients.") or n in passes) and deps & reach
        }
        - reach
    ):
        reach |= grown
    return {n for n, deps in graph.items() if deps & reach and n not in _DRAWING}


def test_every_importer_of_a_drawing_client_names_its_scope() -> None:
    importers = _importers()
    unnamed = sorted(importers - _SCOPED.keys())
    assert not unnamed, "\n".join(
        f"classify {m}: name the scope its upstream calls run under" for m in unnamed
    )
    assert not (stale := sorted(_SCOPED.keys() - importers)), f"no longer importers: {stale}"


def test_a_module_that_opens_its_scope_opens_one() -> None:
    known = _modules()
    for module, (how, _where) in _SCOPED.items():
        if how == _OPENS:
            assert _OPENS_SCOPE.search(known[module].read_text()), f"{module} opens no scope"


def test_only_the_tracker_feed_sends_undrawn() -> None:
    callers = {
        str(path.relative_to(_REPO))
        for path in _SERVER.rglob("*.py")
        if re.search(r"(?<!def )\bgraphql_undrawn\(", path.read_text())
    }
    assert callers == {"server/clients/linear_feed.py"}
