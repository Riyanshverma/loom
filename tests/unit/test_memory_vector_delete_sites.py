"""Every statement under server/ that deletes or mutates rows of `loom.memory_embeddings`
or `loom.memory_chunks` is listed in one class, each of which removes the rows' vector
copies from `loom.memory_vectors` or `loom.memory_chunk_vectors` or needs no change there.

A defect this fails on: a new delete of search documents or chunks whose vectors stay in
the index with no drop or purge request to remove them, and a tombstone that changes more
than `tombstoned_at`, which keeps the row's version but changes what it holds.
"""

from __future__ import annotations

import ast
import inspect
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from server.erasure.app import saga_steps
from server.erasure.store import mutations, reclaim
from server.insights.domain.provider_rebuild import REBUILD_TABLES
from server.insights.store import provider_index
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX, MEMORY_INDEX
from server.memory.store import decision_purge, lifecycle, redaction, refusals
from server.storage import retention_overrides

ROOT = Path(__file__).resolve().parents[2]

# A step of a saga that runs `memory_vectors.drop` after it: (file, function) -> step.
SAGA = {
    # `memory.retire` runs it again after the drop, for a row written since, whose index
    # copy the census counts.
    ("server/erasure/store/steps_memory.py", "delete_embeddings_by_user"): (
        "memory_embeddings.tombstone"
    ),
    # `memory_embeddings.tombstone` runs it first, `shared.tombstone` before the copies.
    ("server/erasure/store/steps_memory.py", "delete_shared_embeddings_by_user"): (
        "shared.tombstone"
    ),
    ("server/erasure/store/steps_memory.py", "delete_embeddings_by_namespace"): (
        "memory_embeddings.tombstone"
    ),
    # `memory.retire` runs it again after the drop, and finds only what this step retired.
    ("server/erasure/store/steps_graph.py", "delete_summary_embeddings_by_user"): (
        "consolidated.tombstone"
    ),
}
# A delete followed by a purge request: (file, function holding the statement) -> the
# function that sends it and the request.
PURGED: dict[tuple[str, str], Callable[..., Any]] = {
    ("server/memory/store/redaction.py", "<module>"): redaction.run_scrubs,
    ("server/memory/store/refusals.py", "_delete_old_vector"): refusals._delete_old_vector,
    # windowed (`request_purge_within`) or at the next audit (`request_purge`), by `vectors`
    (
        "server/memory/store/decision_purge.py",
        "delete_embeddings",
    ): decision_purge.delete_embeddings,
}
# `ALTER TABLE ... UPDATE tombstoned_at`: the version and the vector stay, so the index
# copy holds nothing its source does not, and the audit counts it dead.
TOMBSTONES = {("server/memory/store/lifecycle.py", "_clear_clickhouse_scope")}

# The chunk deletes, classed as the search documents' are, against `memory_chunk_vectors.drop`
# and the chunk index's purge.
CHUNK_SAGA = {
    # `memory.retire` runs the user's again after the drop, for a summary written since,
    # whose index copy the census counts.
    ("server/erasure/store/steps_memory.py", "delete_memory_chunks_by_user"): (
        "memory_chunks.tombstone"
    ),
    ("server/erasure/store/steps_memory.py", "delete_memory_chunks_by_namespace"): (
        "memory_chunks.tombstone"
    ),
}
CHUNK_PURGED = {
    ("server/memory/store/redaction.py", "<module>"): redaction.run_scrubs,
}


class Census(NamedTuple):
    """A table's delete sites by class, and the saga step that drops its index copies."""

    drop: str
    saga: Mapping[tuple[str, str], str]
    purged: Mapping[tuple[str, str], Callable[..., Any]]
    tombstones: set[tuple[str, str]]


TABLES = {
    "loom.memory_embeddings": Census("memory_vectors.drop", SAGA, PURGED, TOMBSTONES),
    "loom.memory_chunks": Census("memory_chunk_vectors.drop", CHUNK_SAGA, CHUNK_PURGED, set()),
}

_HELPERS = {"tombstone_scoped", "delete_scoped", "count_then_mutate", "_tombstone_where"}


def _mutation(table: str) -> re.Pattern[str]:
    return re.compile(
        r"\b(DELETE\s+FROM|ALTER\s+TABLE|TRUNCATE|DROP\s+TABLE|EXCHANGE|RENAME)\b[^;]*"
        rf"\b{re.escape(table)}\b"
    )


def _text(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(str(p.value) for p in node.values if isinstance(p, ast.Constant))
    return ""


def _sites(path: Path, root: Path, table: str) -> set[tuple[str, str]]:
    rel = str(path.relative_to(root))
    found: set[tuple[str, str]] = set()
    mutation = _mutation(table)

    def visit(node: ast.AST, function: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return  # a docstring
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name in _HELPERS and node.args and _text(node.args[0]) == table:
                found.add((rel, function))
        if mutation.search(_text(node)):
            found.add((rel, function))
        if isinstance(node, ast.JoinedStr):
            return
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(ast.parse(path.read_text()), "<module>")
    return found


def _every_site(root: Path = ROOT, table: str = "loom.memory_embeddings") -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in sorted((root / "server").rglob("*.py")):
        found |= _sites(path, root, table)
    return found


@pytest.mark.parametrize("table", sorted(TABLES))
def test_every_delete_is_classified(table: str) -> None:
    census = TABLES[table]
    assert _every_site(table=table) == set(census.saga) | set(census.purged) | census.tombstones


@pytest.mark.parametrize("table", sorted(TABLES))
def test_each_saga_step_comes_before_its_sagas_drop(table: str) -> None:
    census = TABLES[table]
    for saga in (saga_steps.USER_STEPS, saga_steps.NAMESPACE_STEPS):
        order = [name for name, _ in saga]
        drop = order.index(census.drop)
        for step in set(census.saga.values()) & set(order):
            assert order.index(step) < drop, step


@pytest.mark.parametrize("table", sorted(TABLES))
def test_each_purge_site_requests_the_purge_after_its_delete(table: str) -> None:
    for function in TABLES[table].purged.values():
        source = inspect.getsource(function)
        # The state module's request, or the decision purge's `request_index_purge`.
        request = re.search(r"request_(index_)?purge(_within)?\(", source)
        assert request is not None
        assert source.index("execute(") < request.start()


def test_a_redaction_purges_the_index_of_the_table_it_deleted() -> None:
    assert redaction._PURGED == {
        redaction._EMBEDDINGS_PURGE: MEMORY_INDEX,
        redaction._CHUNKS_PURGE: MEMORY_CHUNK_INDEX,
    }


def test_the_tombstones_set_only_tombstoned_at() -> None:
    for function in (lifecycle._tombstone_where, mutations.tombstone_scoped):
        updates = re.findall(r"UPDATE\s+([^\n\"]*)", inspect.getsource(function))
        assert updates and all(u.startswith("tombstoned_at = {") for u in updates), updates
        assert all("," not in u for u in updates), updates


def test_the_table_generic_removals_reach_the_index_too() -> None:
    """The retention TTL has a twin on the index table, reclaim rewrites only rows
    already deleted, and a provider rebuild that replaces the table resets every
    index."""
    tables = {t.table for t in retention_overrides.TARGETS}
    assert {"loom.memory_embeddings", "loom.memory_vectors"} <= tables
    assert "APPLY DELETED MASK" in inspect.getsource(reclaim.apply_deleted_mask)
    assert "memory_embeddings" in REBUILD_TABLES
    assert "INDEX_TABLES" in inspect.getsource(provider_index.reset_derived_index)


@pytest.mark.parametrize("table", sorted(TABLES))
def test_a_planted_delete_fails_the_scan(tmp_path: Path, table: str) -> None:
    (tmp_path / "server").mkdir()
    (tmp_path / "server" / "planted.py").write_text(
        f"async def sneak(ch):\n    await ch.execute('DELETE FROM {table} WHERE org = {{org:String}}')\n"
    )
    assert _every_site(tmp_path, table) == {("server/planted.py", "sneak")}
