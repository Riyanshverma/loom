"""Which statements read a document chunk's vector from `loom.chunks`.

The vector leg's scans, the lexical leg's distances and tie groups, a write's stored-vector
lookup, the near-duplicate check and the `hnsw` build's recall check read the vectors of
every namespace but a derived shadow from `loom.chunk_ivf`, and a readable shadow's own
vectors, which no copy holds, from its chunks beside the copy. Every statement this guard
lists is such a read, an access mirror's read, a copy of a revision's vectors from the copy
rows of the chunk rows it picks, into the copy or the index, the clear pass's count of the
vectors the chunks still hold, or the upgrade's fill of the copy rows a namespace's chunks
lack, which completes before migration 441 is applied. The guard finds every string of the
server, an f-string's text with each placeholder as `{}`, that names `FROM loom.chunks` and
the `embedding` column, and every module-level string whose value, as its module renders
it, names both: a statement composed of fragments, each of which names one. In a module
that calls a keyed read (`source_candidates.chunks_at`, and `rows_at` over it), which adds
`FROM loom.chunks` to the columns its caller passes, it also finds every string that
measures a distance from `embedding` and names no table: a column of such a read. It fails
on one whose module and function (or module-level name) `ALLOWED` does not list with its
reason. A docstring is prose and is not read. The guard is a fast proxy over the text: it
cannot see any other statement a function composes at call time from fragments that each
name only one of the two, and a function that holds both a copy read and a shadow's read is
listed for the shadow's.
"""

from __future__ import annotations

import ast
import functools
import importlib
import re
from collections.abc import Callable, Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

_TABLE = re.compile(r"\bloom\.chunks\b(?!_)")
_FROM = re.compile(r"\bFROM\s+loom\.chunks\b(?!_)", re.IGNORECASE)
_EMBEDDING = re.compile(r"\bembedding\b(?!_)")
# A keyed read of the chunks (`source_candidates.chunks_at`, `rows_at`), called or defined.
_KEYED_READ = re.compile(r"\b(?:chunks_at|rows_at)\(")
_DISTANCE = re.compile(r"\bcosineDistance\(\s*embedding\b")
_ANY_FROM = re.compile(r"\bFROM\b", re.IGNORECASE)

_SHADOW = "reads the chunks' own vectors of a readable shadow, which has no copy"
_COPY_MOVE = (
    "an INSERT ... SELECT that copies a revision's vectors into the copy from the copy rows "
    "of the chunk rows it picks"
)
_INDEX_FILL = (
    "an INSERT ... SELECT that copies vectors into the index from the copy rows of the chunk "
    "rows it picks: it copies no chunk an erasure stamped, a stamp the copy rows do not carry"
)
_CLEAR = (
    "the clear pass's count, a partition at a time, of the chunk rows that still carry a "
    "vector their copy holds: it reads no vector's values"
)
_KEYED_SHADOW = (
    "a column of a keyed read (`source_candidates.chunks_at`), which reads it FROM "
    "loom.chunks: the distance of a key of a readable shadow, which has no copy"
)
_UPGRADE_FILL = (
    "an INSERT ... SELECT that copies, before migration 441, the vectors of the chunk rows "
    "with no copy row at their key into the copy: until it does, the chunks are the one "
    "place those vectors are kept"
)

# (module path, function or module-level name): why it reads the chunks' vectors.
ALLOWED: dict[tuple[str, str], str] = {
    # Access mirrors keep their vectors in the chunks.
    ("server/knowledge/store/source_candidates.py", "statement"): "the mirror read",
    # The rewrite leg's distance from the query: a column of the mirror read and of the
    # scan of a readable shadow, and of the copy's ranking, which reads it from the copy.
    ("server/knowledge/store/source_candidates.py", "query_distance_column"): _SHADOW,
    ("server/knowledge/store/vector_copy.py", "_chunk_vectors_sql"): _SHADOW,
    ("server/knowledge/store/lexical.py", "nearest_sql"): _SHADOW,
    ("server/knowledge/app/lexical_leg.py", "_CHUNK_DISTANCE"): _KEYED_SHADOW,
    ("server/knowledge/store/near_duplicates.py", "_page_chunks"): _SHADOW,
    ("server/knowledge/store/near_duplicates.py", "_section_chunks"): _SHADOW,
    # The vector leg's scan, the rewrite leg's among them, and the audience count's.
    ("server/knowledge/app/search.py", "nearest_rows"): _SHADOW,
    ("server/knowledge/app/search.py", "_cut_scan"): _SHADOW,
    ("server/knowledge/store/vector_copy.py", "COPY_REVISION"): _COPY_MOVE,
    ("server/knowledge/store/vector_copy.py", "COPY_REVISION_FLAGGED"): _COPY_MOVE,
    ("server/knowledge/store/vector_copy.py", "COPY_REVISION_RELABELLED"): _COPY_MOVE,
    ("server/knowledge/store/vector_copy.py", "COPY_REVISIONS"): _COPY_MOVE,
    ("server/knowledge/store/vector_index.py", "COPY_REVISION"): _INDEX_FILL,
    ("server/knowledge/store/vector_index.py", "COPY_REVISION_SHOWN"): _INDEX_FILL,
    ("server/knowledge/store/vector_index.py", "COPY_REVISIONS"): _INDEX_FILL,
    ("server/knowledge/store/vector_index.py", "FILL_VERSIONS"): _INDEX_FILL,
    ("server/knowledge/store/vector_index.py", "FILL_VERSIONS_UNEXPIRED"): _INDEX_FILL,
    ("server/knowledge/store/vector_index.py", "FILL"): _INDEX_FILL,
    ("server/knowledge/store/vector_index.py", "FILL_STAGING"): _INDEX_FILL,
    ("server/knowledge/store/chunk_vector_clear.py", "PENDING"): _CLEAR,
    # The fill `copy_backfill_complete` runs before the migration it guards.
    ("server/core/schema/prechecks.py", "FILL_COPY"): _UPGRADE_FILL,
}


def _docstrings(tree: ast.Module) -> set[int]:
    """The ids of the docstring nodes of a module, its classes and its functions."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                found.add(id(first.value))
    return found


def _text(node: ast.AST) -> str | None:
    """A string's text, an f-string's with each placeholder as `{}`; None for any other node."""
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _reads_vectors(text: str) -> bool:
    return bool(_FROM.search(text) and _EMBEDDING.search(text))


def _owners(source: str, reads: Callable[[str], bool]) -> set[str]:
    """The functions (or module-level names) of `source` holding a string whose text
    `reads`; `<module>` for one outside both."""
    tree = ast.parse(source)
    skipped = _docstrings(tree)
    found: set[str] = set()

    def visit(node: ast.AST, owner: str, inside_fstring: bool) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            owner = node.name
        elif owner == "<module>" and isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [t.id for t in targets if isinstance(t, ast.Name)]
            owner = names[0] if names else owner
        text = None if inside_fstring or id(node) in skipped else _text(node)
        if text is not None and reads(text):
            found.add(owner)
        for child in ast.iter_child_nodes(node):
            visit(child, owner, inside_fstring or isinstance(node, ast.JoinedStr))

    visit(tree, "<module>", False)
    return found


def readers(source: str) -> set[str]:
    """The functions (or module-level names) of `source` holding a string that reads the
    chunks' vectors; `<module>` for one outside both."""
    return _owners(source, _reads_vectors)


def _keyed_column(text: str) -> bool:
    return bool(_DISTANCE.search(text)) and not _ANY_FROM.search(text)


def keyed_columns(source: str) -> set[str]:
    """The functions (or module-level names) of `source` holding a string that measures a
    distance from the chunks' vectors and names no table, when `source` calls a keyed read
    (`_KEYED_READ`): a column that read takes FROM loom.chunks. None in any other module."""
    return _owners(source, _keyed_column) if _KEYED_READ.search(source) else set()


def composed(source: str, values: Mapping[str, object]) -> set[str]:
    """The module-level names of `source` whose value in `values`, the module's namespace
    once it ran, is a string that reads the chunks' vectors."""
    names = set()
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names |= {t.id for t in targets if isinstance(t, ast.Name)}
    return {n for n in names if isinstance(value := values.get(n), str) and _reads_vectors(value)}


@functools.cache
def _server_readers() -> frozenset[tuple[str, str]]:
    """Every reader of the server, in its text and in its rendered module-level strings.
    A module whose text never names the table is neither parsed nor imported, so a
    statement composed there from another module's fragment of it is not seen."""
    found = set()
    for path in sorted((ROOT / "server").rglob("*.py")):
        text = path.read_text()
        if not _TABLE.search(text):
            continue
        rel = path.relative_to(ROOT)
        module = importlib.import_module(
            ".".join(rel.with_suffix("").parts).removesuffix(".__init__")
        )
        owners = readers(text) | composed(text, vars(module)) | keyed_columns(text)
        found |= {(rel.as_posix(), owner) for owner in owners}
    return frozenset(found)


def test_every_read_of_a_chunks_vector_is_listed_with_its_reason() -> None:
    """Fails on a statement that reads `embedding` from `loom.chunks` and is not listed:
    every namespace but a derived shadow reads its vectors from its copy."""
    unlisted = sorted(_server_readers() - ALLOWED.keys())
    assert unlisted == [], "read the vector from the copy, or list the statement with why"
    assert all(ALLOWED.values())


def test_every_listed_read_still_reads_a_chunks_vector() -> None:
    """Fails on an entry that names no reader left: a converted, renamed or deleted
    statement leaves the list."""
    assert sorted(ALLOWED.keys() - _server_readers()) == []


def test_the_guard_finds_a_statement_in_a_function_and_at_module_level() -> None:
    """Fails when the guard misses a vector read of the chunks in a plain string, an
    f-string or a module-level constant, or takes a docstring, a copy read or a read of
    another column for one."""
    source = '''
"""Reads `embedding` FROM loom.chunks, in prose."""
NEAREST = "SELECT cosineDistance(embedding, {q:Array(Float32)}) FROM loom.chunks"
WIDTHS = "SELECT embedding_dim FROM loom.chunks"


def planted(where):
    """SELECT embedding FROM loom.chunks."""
    return f"SELECT embedding AS v FROM loom.chunks WHERE {where}"


def copied(where):
    return f"SELECT embedding FROM loom.chunk_ivf WHERE {where}"


def terms(where):
    return f"SELECT term FROM loom.chunk_terms WHERE {where} AND embedding = 1"
'''
    assert readers(source) == {"NEAREST", "planted"}


def test_the_guard_finds_a_statement_composed_of_fragments() -> None:
    """Fails when the guard misses a module-level statement whose table and vector column
    are named by two fragments, or takes a fragment or a copy read for one."""
    source = """
_VECTOR = "length(embedding) = embedding_dim"
_CHUNKS = "FROM loom.chunks WHERE org = {org:String}"
MISSING = f"SELECT count() AS n {_CHUNKS} AND {_VECTOR}"
COPIED = f"SELECT count() AS n FROM loom.chunk_ivf WHERE {_VECTOR}"
"""
    values: dict[str, object] = {}
    exec(compile(source, "<planted>", "exec"), values)
    assert readers(source) == set()
    assert composed(source, values) == {"MISSING"}


def test_the_guard_finds_a_distance_column_a_keyed_read_takes() -> None:
    """Fails when the guard misses a distance from the chunks' vectors that a module
    calling a keyed read holds with no table, which that read takes FROM loom.chunks, or
    takes a whole statement, or such a string of a module that calls none, for one."""
    source = """
_DISTANCE = "cosineDistance(embedding, {q:Array(Float32)}) AS distance"
COPIED = "SELECT cosineDistance(embedding, {q:Array(Float32)}) FROM loom.chunk_ivf"


async def measured(keys, where, params):
    column = ", cosineDistance(embedding, {from_q:Array(Float32)}) AS query_distance"
    return await source_candidates.rows_at(keys, "content" + column, where, params)
"""
    assert keyed_columns(source) == {"_DISTANCE", "measured"}
    assert keyed_columns(source.replace("rows_at(", "rows(")) == set()
