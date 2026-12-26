"""The vector index of each index table, at the width a deployment stores.

A `vector_similarity` index fixes the vector's dimension, and ClickHouse refuses
a whole insert that carries a vector of another width. The migration that
creates the table writes the index for a 3,072-wide vector; the migration
runner renders its dimension and quantization for the width this deployment
stores when it applies the statement, as it renders the codec width
(`vector_codec_ddl`). The embedding rebuild declares the index again at the
new width (`redeclare_statements`). The migration file stays byte-identical:
its checksum is recorded.

The index tables (`INDEX_TABLES`), each graph table and its staging table, are the only
tables a migration declares a vector index on; `tests/unit/test_schema_baseline.py` holds
that.
"""

from __future__ import annotations

import re

from server.core.vectors.index.classes import SHARED_GRAPH_CLASSES

# Every table that holds a copy of a source table's vectors under the index: the graph
# tables a search reads, and the staging table of each, where a build fills and
# materializes a namespace's graph.
INDEX_TABLES: tuple[str, ...] = (
    "chunk_vectors",
    "memory_vectors",
    "chunk_vectors_staging",
    "memory_vectors_staging",
    *(table for cls in SHARED_GRAPH_CLASSES for table in (f"{cls}_hnsw", f"{cls}_hnsw_staging")),
    "memory_chunk_vectors",
    "memory_chunk_vectors_staging",
)
INDEX_COLUMN = "embedding"
INDEX_NAME = "embedding_hnsw"

# The graph's quantization by vector width, widest first: a vector takes the
# first row whose width it reaches and whose quantization takes that width.
QUANTIZATION_BY_WIDTH: tuple[tuple[int, str], ...] = (
    (3072, "b1"),
    (1, "i8"),
)
# ClickHouse refuses a `b1` index over a width that is not a multiple of 8 (code 117).
_WHOLE_BYTES = frozenset({"b1"})
# HNSW's connections per layer and its candidate list while a graph is built.
# not a setting: the migration file declares both, and its checksum is recorded.
MAX_CONNECTIONS = 32
CONSTRUCTION_CANDIDATES = 128
# One graph per part.
GRANULARITY = 100_000_000


def quantization(dim: int) -> str:
    """The quantization the index takes for `dim`-wide vectors."""
    if type(dim) is not int or not 1 <= dim <= 65535:
        raise ValueError("Invalid vector index dimensions")
    return next(
        q
        for width, q in QUANTIZATION_BY_WIDTH
        if dim >= width and (q not in _WHOLE_BYTES or dim % 8 == 0)
    )


def index_type(dim: int, quantized: str = "") -> str:
    """The index's `TYPE` expression for `dim`-wide vectors, at the quantization their
    width takes, or at `quantized` where a caller measures another
    (`bench/vector_loaded_bytes.py`)."""
    q = quantized or quantization(dim)
    return (
        f"vector_similarity('hnsw', 'cosineDistance', {dim}, '{q}', "
        f"{MAX_CONNECTIONS}, {CONSTRUCTION_CANDIDATES})"
    )


_CREATE_RE = re.compile(
    r"^\s*CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?\s+(?:`?loom`?\.)?`?"
    rf"(?:{'|'.join(INDEX_TABLES)})`?\s*\(",
    re.IGNORECASE,
)
# The declared index, up to its dimension and quantization.
_DECLARED_RE = re.compile(
    rf"(\bINDEX\s+`?{INDEX_NAME}`?\s+`?{INDEX_COLUMN}`?\s+TYPE\s+"
    r"vector_similarity\(\s*'hnsw'\s*,\s*'cosineDistance'\s*,\s*)\d+\s*,\s*'\w+'",
    re.IGNORECASE,
)


# The `TYPE` expression of the index the table holds now, as ClickHouse reports it.
DECLARED = (
    "SELECT type_full FROM system.data_skipping_indices "
    "WHERE database = currentDatabase() AND table = {table:String} AND name = {name:String}"
)
_WIDTH_RE = re.compile(
    r"^vector_similarity\(\s*'hnsw'\s*,\s*'cosineDistance'\s*,\s*(\d+)\s*,", re.IGNORECASE
)


def declared_width(type_full: str) -> int:
    """The vector width a declared index's `TYPE` expression names; 0 when it names
    none. Pure."""
    m = _WIDTH_RE.match(type_full.strip())
    return int(m.group(1)) if m else 0


def declares_index(stmt: str) -> bool:
    """Whether `stmt` creates an index table with its index."""
    return bool(_CREATE_RE.match(stmt) and _DECLARED_RE.search(stmt))


def rewrite_statement(stmt: str, dim: int) -> str:
    """`stmt` with the declared index at `dim` and that width's quantization;
    any other statement unchanged. Pure."""
    if not declares_index(stmt):
        return stmt
    return _DECLARED_RE.sub(rf"\g<1>{dim}, '{quantization(dim)}'", stmt, count=1)


def is_declared_index(table: str, line: str) -> bool:
    """Whether `line` of `table`'s DDL is the index a migration declares."""
    return table in INDEX_TABLES and bool(_DECLARED_RE.search(line))


def redeclare_statements(table: str, dim: int) -> tuple[str, str]:
    """Drop the index of the index table `table` and add it for `dim`-wide vectors.
    Each statement is idempotent, so a caller that lost a response sends both again."""
    if table not in INDEX_TABLES:
        raise ValueError(f"{table} holds no vector index")
    return (
        f"ALTER TABLE loom.{table} DROP INDEX IF EXISTS {INDEX_NAME}",
        f"ALTER TABLE loom.{table} ADD INDEX IF NOT EXISTS {INDEX_NAME} {INDEX_COLUMN} "
        f"TYPE {index_type(dim)} GRANULARITY {GRANULARITY}",
    )
