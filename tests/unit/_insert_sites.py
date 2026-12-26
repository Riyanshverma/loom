"""The functions under server/ that hold a statement writing a table, for the censuses that
list them (`test_label_derivation_census.py`, `test_chunk_insert_sites.py`).

A statement is a `.insert(<table>, ...)` call or an SQL literal (`INSERT INTO <table>`, or
a statement a census names). A table is read from a string, an f-string, a module's
string constant or one imported from another server module. A ClickHouse client's
`.insert(` whose table none of those names is unresolved: it is listed in `UNRESOLVED`
with the tables it may write, and a census counts it for those, so a table passed in a
variable is never missed. A `.insert(` on any other receiver (a list, a store module's
own wrapper) is the statement it calls, which is matched where it is written.
"""

from __future__ import annotations

import ast
import functools
import re
from collections.abc import Collection, Mapping
from pathlib import Path

from server.core.governance_fields import TABLE_KEYS
from server.core.vectors.index.classes import CLASS_INDEXES

ROOT = Path(__file__).resolve().parents[2]

# (file under ROOT, function): a statement at module level under the name it is assigned to.
Site = tuple[str, str]

INSERT_INTO = re.compile(r"\bINSERT\s+INTO\s+(loom\.\w+)\b")
# The receiver of a ClickHouse client's insert: `ch`, `client`, `get_client()` and the like.
_CLIENT = re.compile(r"(?:^|[.(])(?:ch|client|_client|get_client|_default_client)\b")

_SECRETS = frozenset(
    {
        "loom.signing_keys",
        "loom.code_repos",
        "loom.qa_sources",
        "loom.knowledge_sources",
        "loom.knowledge_source_push",
        "loom.query_history_sources",
        "loom.live_sources",
        "loom.connected_accounts",
        "loom.provider_configuration",
        "loom.oauth_state",
        "loom.analysis_secrets",
    }
)
_MIRRORS = frozenset({"loom.code_repos", "loom.namespaces"})

# Each ClickHouse client insert whose table is not named where it is written: the tables
# it may write (none a census lists, when empty), and why.
UNRESOLVED: dict[Site, tuple[frozenset[str], str]] = {
    ("server/cli/deployment_move.py", "_release_source"): (
        frozenset({"loom.deployment_moves"}),
        "a move's record in the database of the deployment it releases",
    ),
    ("server/cli/deployment_move.py", "_write_move"): (
        frozenset({"loom.deployment_moves"}),
        "a move's record in the source's or the target's database",
    ),
    ("server/cli/instance_absorb.py", "_record_move"): (
        frozenset({"loom.deployment_moves"}),
        "an absorb's record in the source's or the target's database",
    ),
    ("server/cli/instance_import.py", "_carry"): (
        frozenset(
            {
                "loom.namespace_types",
                "loom.namespace_policies",
                "loom.namespace_guides",
                "loom.entity_decisions",
            }
        ),
        "an imported namespace's types, policies, guide revisions and identity decisions",
    ),
    ("server/cli/move_ch.py", "_record"): (
        frozenset({"loom.move_partitions"}),
        "a copied partition's record in the database a move keeps its records in",
    ),
    ("server/cli/secrets.py", "_reseal_clickhouse"): (
        _SECRETS,
        "a sealed column of a table that holds secrets, sealed again under a new key",
    ),
    ("server/cli/secrets.py", "reseal_all"): (
        _SECRETS,
        "a sealed column of a table that holds secrets, sealed again under a new key",
    ),
    ("server/core/ch.py", "_q"): (
        frozenset(),
        "the client's own insert, which every statement this module lists is sent through",
    ),
    ("server/core/chdb.py", "_fenced_insert"): (
        frozenset(),
        "the temporary table a fenced insert stages its rows in",
    ),
    ("server/core/governance_replay.py", "write"): (
        frozenset(TABLE_KEYS),
        "a reconcile's planned version rows of a journalled table",
    ),
    ("server/core/pg_mirrors.py", "_send"): (
        _MIRRORS,
        "a Postgres mirror's rows: the code repositories and the namespace registry",
    ),
    ("server/core/pg_mirrors.py", "rebuild"): (
        _MIRRORS,
        "the twin a mirror's rebuild fills and exchanges for its table",
    ),
    ("server/core/sealed_keys.py", "insert"): (
        frozenset({"loom.entity_hash_key", "loom.knowledge_hold_key"}),
        "a sealed key's one row, in the key's own table",
    ),
    ("server/core/vectors/index/class_index.py", "write_rows"): (
        frozenset(index.index_table for index in CLASS_INDEXES.values()),
        "a class's index rows, copied from a batch of one of its base tables",
    ),
    ("server/identity/app/policy_witness.py", "_write"): (
        frozenset({"loom.agent_events", "loom.memory_exposures"}),
        "a history policy's event and exposure rows",
    ),
    ("server/insights/store/usage.py", "write"): (
        frozenset({"loom.usage_meter"}),
        "usage meter rows",
    ),
    ("server/insights/store/audit_markers.py", "write_expired"): (
        frozenset({"loom.audit_removal_markers"}),
        "the audit chain's expiry markers",
    ),
    ("server/knowledge/store/document_marks.py", "insert"): (
        frozenset({"loom.document_marks", "loom.document_open_marks", "loom.document_mark_events"}),
        "a document's mark tables",
    ),
    ("server/knowledge/store/thread_turns.py", "replace_table"): (
        frozenset({"loom.conversation_threads"}),
        "the twin a thread projection's rebuild fills and exchanges for it",
    ),
    ("server/llm/cache.py", "_bg"): (
        frozenset(),
        "the model response cache, whose table a setting names",
    ),
    ("server/memory/app/projections.py", "_insert_triples"): (
        frozenset({"loom.entity_triples", "loom.entity_triple_memories"}),
        "a memory's graph triples",
    ),
    ("server/memory/app/reembed.py", "_rewrite_page"): (
        frozenset({"loom.entity_vectors", "loom.conversation_embeddings"}),
        "a re-embed's vector rows, each with every other column of the row it rewrites",
    ),
    ("server/memory/app/search/telemetry.py", "_bg"): (
        frozenset({"loom.search_trace_log", "loom.query_nodes"}),
        "a search's trace and query nodes",
    ),
    ("server/memory/store/entity_repair.py", "insert_rederived"): (
        frozenset(
            {
                "loom.entity_edge_rows",
                "loom.entity_edges",
                "loom.entity_edge_memories",
                "loom.entity_triple_rows",
                "loom.entity_triples",
                "loom.entity_triple_memories",
            }
        ),
        "re-derived graph link rows",
    ),
    ("server/memory/store/read_receipts.py", "insert"): (
        frozenset({"loom.read_receipts", "loom.read_receipts_private"}),
        "a read batch's receipts",
    ),
    ("server/memory/store/read_receipts.py", "insert_committed"): (
        frozenset({"loom.read_receipts", "loom.read_receipts_private"}),
        "a read's receipts, written before its reply",
    ),
    ("server/observability/otel_exporters.py", "export"): (
        frozenset(),
        "the telemetry export tables",
    ),
    ("server/tracker/store/github_feed.py", "put_items"): (
        frozenset({"feed_issues", "feed_prs", "feed_comments"}),
        "a tracker feed's records",
    ),
    ("server/workers/pg_publish_jobs.py", "insert"): (
        frozenset(
            {
                "loom.memory_records",
                "loom.memory_record_fields",
                "loom.memory_record_conflicts",
                "loom.conversation_states",
            }
        ),
        "a projection the Postgres authority publishes: rows a request committed",
    ),
}


@functools.cache
def _module_constants(rel: str) -> Mapping[str, str]:
    """The string constants assigned at the top of the module at `rel`, by name."""
    path = ROOT / rel
    if not path.is_file():
        return {}
    return _assigned(ast.parse(path.read_text()))


def _assigned(tree: ast.Module) -> dict[str, str]:
    out: dict[str, str] = {}
    for node in tree.body:
        targets = (
            node.targets
            if isinstance(node, ast.Assign)
            else [node.target]
            if isinstance(node, ast.AnnAssign)
            else []
        )
        value = getattr(node, "value", None)
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            out |= {t.id: value.value for t in targets if isinstance(t, ast.Name)}
    return out


def constants(tree: ast.Module) -> dict[str, str]:
    """The module's string constants and those it imports by name from a server module."""
    out = _assigned(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not (node.module or "").startswith("server"):
            continue
        base = str(node.module).replace(".", "/")
        held = {**_module_constants(f"{base}/__init__.py"), **_module_constants(f"{base}.py")}
        for alias in node.names:
            if alias.name in held:
                out[alias.asname or alias.name] = held[alias.name]
    return out


def text(node: ast.AST, consts: Mapping[str, str]) -> str:
    """A string literal's text, a named constant's, or an f-string's with each named
    constant in place and every other expression as `{source}`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return consts.get(node.id, "")
    if isinstance(node, ast.JoinedStr):
        parts = []
        for part in node.values:
            if isinstance(part, ast.Constant):
                parts.append(str(part.value))
            elif isinstance(part, ast.FormattedValue) and isinstance(part.value, ast.Name):
                parts.append(consts.get(part.value.id, "{" + part.value.id + "}"))
            else:
                parts.append("{" + ast.unparse(part) + "}")
        return "".join(parts)
    return ""


def _resolved(table: str) -> bool:
    return bool(table) and "{" not in table


def sites(
    source: str,
    rel: str,
    tables: Collection[str],
    *,
    statement: re.Pattern[str] | None = None,
    unresolved: Mapping[Site, tuple[frozenset[str], str]] = UNRESOLVED,
) -> tuple[set[Site], set[Site]]:
    """The sites of the module `source` (at `rel`) that write one of `tables`, and those
    holding a client insert whose table is unresolved and not in `unresolved`. A listed
    unresolved insert writes the tables it is listed with. `statement`: another SQL
    statement that counts as a write."""
    tree = ast.parse(source)
    consts = constants(tree)
    found: set[Site] = set()
    unknown: set[Site] = set()

    def writes(node: ast.AST, where: str) -> bool:
        if not isinstance(node, ast.Call):
            sql = text(node, consts)
            return any(t in tables for t in INSERT_INTO.findall(sql)) or bool(
                statement and statement.search(sql)
            )
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "insert" and node.args):
            return False
        table = text(node.args[0], consts)
        if _resolved(table):
            return table in tables
        if not _CLIENT.search(ast.unparse(func.value)):
            return False
        if (rel, where) not in unresolved:
            unknown.add((rel, where))
            return False
        return bool(unresolved[(rel, where)][0] & set(tables))

    def visit(node: ast.AST, where: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            where = node.name
        elif isinstance(node, ast.Assign | ast.AnnAssign) and not where:
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            where = target.id if isinstance(target, ast.Name) else ""
        if writes(node, where):
            found.add((rel, where))
        if isinstance(node, ast.JoinedStr):
            return  # its parts are fragments of the one statement
        for child in ast.iter_child_nodes(node):
            visit(child, where)

    visit(tree, "")
    return found, unknown


def server_sites(
    tables: Collection[str],
    *,
    statement: re.Pattern[str] | None = None,
    unresolved: Mapping[Site, tuple[frozenset[str], str]] = UNRESOLVED,
) -> tuple[set[Site], set[Site]]:
    """`sites` over every module under server/."""
    found: set[Site] = set()
    unknown: set[Site] = set()
    for path in sorted((ROOT / "server").rglob("*.py")):
        rel = str(path.relative_to(ROOT))
        f, u = sites(path.read_text(), rel, tables, statement=statement, unresolved=unresolved)
        found |= f
        unknown |= u
    return found, unknown
