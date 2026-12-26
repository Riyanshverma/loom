"""Every statement under server/ that inserts into `loom.memory_embeddings` or
`loom.memory_chunks` is listed, and each sends the batch's vector copies
(`vector_index.write_index_rows`, `chunk_vector_index.write_index_rows`) before it.

A defect this fails on: a new insert into `loom.memory_embeddings` that writes a search
document to a namespace whose memory index is built with no row in
`loom.memory_vectors`, or one into `loom.memory_chunks` that writes a chunk with no row in
`loom.memory_chunk_vectors`: a live row no index search can find.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# (file, function) of each insert, and why its rows get their copies first.
SITES: dict[tuple[str, str], str] = {
    ("server/memory/store/inserts.py", "insert_embedding_rows"): (
        "the funnel of memory.set, bulk_set, pg_delivery, reembed, restore, the embedding "
        "worker's stubs and the rest: the admitted rows' copies go first, inside the "
        "publication, so a refused row gets none"
    ),
    ("server/memory/store/shared.py", "insert_shared_embedding"): (
        "a promoted copy's search document, the shared scope's row"
    ),
    ("server/memory/store/pg_shared.py", "insert_vectors"): (
        "under Postgres, a shared copy's search document and its retired rows, sent by its "
        "`shared.publish` job and by a vector repair"
    ),
    ("server/memory/app/consolidate.py", "_vector"): (
        "a consolidation summary's search document, written inside the summary's commit"
    ),
}

# The memory chunk inserts, each with why its rows get their copies first.
CHUNK_SITES: dict[tuple[str, str], str] = {
    ("server/memory/store/refusals.py", "insert_content_rows"): (
        "the funnel of every chunk write (memory.set's chunks, their tombstones, relabels "
        "and restores, the chunk projection and evidence imports): the copies go first, "
        "inside the publication"
    ),
}
# Each table, and its insert sites.
TABLES: dict[str, dict[tuple[str, str], str]] = {
    "loom.memory_embeddings": SITES,
    "loom.memory_chunks": CHUNK_SITES,
}
_COPY = "write_index_rows"


def _text(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(str(p.value) for p in node.values if isinstance(p, ast.Constant))
    return ""


def _inserts(node: ast.AST, table: str) -> bool:
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "insert" and node.args:
            return _text(node.args[0]) == table
        return False
    return bool(re.search(rf"\bINSERT\s+INTO\s+{re.escape(table)}\b", _text(node)))


def _copies(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    return name == _COPY


def _sites(path: Path, root: Path, table: str) -> dict[tuple[str, str], bool]:
    """The functions of `path` that insert into the table, each with whether a copy
    call comes before its first insert in the function's source order."""
    rel = str(path.relative_to(root))
    found: dict[tuple[str, str], bool] = {}

    def visit(node: ast.AST, function: ast.AST | None, name: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function, name = node, node.name
        if _inserts(node, table):
            assert function is not None, f"{rel}: an insert at module level"
            before = [
                n
                for n in ast.walk(function)
                if _copies(n) and (n.lineno, n.col_offset) < (node.lineno, node.col_offset)  # type: ignore[attr-defined]
            ]
            found[(rel, name)] = found.get((rel, name), True) and bool(before)
        if isinstance(node, ast.JoinedStr):
            return
        for child in ast.iter_child_nodes(node):
            visit(child, function, name)

    visit(ast.parse(path.read_text()), None, "")
    return found


def _every_site(
    root: Path = ROOT, table: str = "loom.memory_embeddings"
) -> dict[tuple[str, str], bool]:
    found: dict[tuple[str, str], bool] = {}
    for path in sorted((root / "server").rglob("*.py")):
        found |= _sites(path, root, table)
    return found


@pytest.mark.parametrize("table", sorted(TABLES))
def test_every_insert_is_listed_and_copies_first(table: str) -> None:
    found = _every_site(table=table)
    assert set(found) == set(TABLES[table])
    assert all(found.values()), [site for site, ok in found.items() if not ok]
    assert all(TABLES[table].values())


@pytest.mark.parametrize("table", sorted(TABLES))
def test_a_planted_insert_fails_the_scan(tmp_path: Path, table: str) -> None:
    (tmp_path / "server").mkdir()
    (tmp_path / "server" / "planted.py").write_text(
        f"async def sneak(ch):\n    await ch.insert('{table}', [], settings={{}})\n"
    )
    assert _every_site(tmp_path, table) == {("server/planted.py", "sneak"): False}
