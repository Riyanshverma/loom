"""The vector class of every vector column in Loom's schema.

A vector class is the unit a vector search method is chosen for: `documents`,
`memory`, `code`, `conversations`, `entities`, `tracker` or `other`. Each vector
column of `schemas/schema.sql` belongs to one class, or is excluded with the reason
no search method applies to it (a copy of another class's column, a cache, a list of
scores). `tests/unit/test_vector_classes.py` fails on a vector column this map does
not name, so a new table states its class before any search ranks it.

`CLASS_TABLES` names, for each base table of a class, the state table its method
rows live in (documents' in `loom.chunk_vector_state`, memory's in
`loom.memory_vector_state`, each other class's in its own `loom.<class>_vector_state`),
the graph index tables built from it and its narrow coded copy.

The classes code, conversations, entities, tracker and other each have one graph table,
`loom.<class>_hnsw`, which every indexed base table of the class shares (`BASES`): a row
names its base table and the base row's key, encoded as one string (`item_key`), so one
table serves keys of any shape. The base table decides what a search serves: the graph
only proposes keys, which the base read ranks under its own terms.

Pure: no I/O; `codes_first_multiplier` reads a live setting.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, Literal, get_args

from server.core.datetimes import as_aware_utc
from server.core.vectors import code_tables
from server.core.vectors.index.domain import IndexSpec
from server.settings import settings

VectorClass = Literal[
    "documents", "memory", "code", "conversations", "entities", "tracker", "other"
]
VECTOR_CLASSES: Final[tuple[VectorClass, ...]] = get_args(VectorClass)
# The vector search methods a scope can be set to; `methods.method_for` resolves the one
# a reader serves.
Method = Literal["exact", "codes_first", "hnsw", "ivf"]


@dataclass(frozen=True)
class Excluded:
    """A vector-typed column no search method applies to, and why."""

    reason: str


@dataclass(frozen=True)
class ClassTables:
    """One base table of a class, and where its method state and graph index rows live."""

    # The table whose vector column a search of the class ranks.
    base: str
    # The state table holding the class's slots.
    state: str
    # The graph index tables built from the base table, read by a scope on `hnsw`.
    graph: tuple[str, ...] = ()
    # The narrow coded copy of the base table's vectors, one row per base row version;
    # '' for a class with none.
    copy: str = ""


# The classes whose indexed base tables share one graph table and one state table of
# their own; documents and memory have their planes' indexes.
SHARED_GRAPH_CLASSES: Final[tuple[VectorClass, ...]] = (
    "code",
    "conversations",
    "entities",
    "tracker",
    "other",
)
# The migration that creates those tables: no build of them begins, and no search reads
# one, while a process below it is live (`IndexSpec.migration`), since such a process
# writes base rows without their index rows. tests/unit/test_class_index_keys.py ties it
# to the file.
CLASS_INDEX_MIGRATION: Final = 454


def _class_index(cls: VectorClass) -> IndexSpec:
    return IndexSpec(
        index_table=f"loom.{cls}_hnsw",
        state_table=f"loom.{cls}_vector_state",
        migration=CLASS_INDEX_MIGRATION,
        worker=f"{cls}_vector_index",
        staging_table=f"loom.{cls}_hnsw_staging",
        staging_migration=CLASS_INDEX_MIGRATION,
    )


# The index of each of those classes, as the build and the reads take it.
CLASS_INDEXES: Final[Mapping[VectorClass, IndexSpec]] = MappingProxyType(
    {cls: _class_index(cls) for cls in SHARED_GRAPH_CLASSES}
)

# (table, column) without the database. Every float-array column of schemas/schema.sql
# is a key. A class's first column is its base column: its codec decides the class's
# scan method.
VECTOR_COLUMNS: Final[Mapping[tuple[str, str], VectorClass | Excluded]] = MappingProxyType(
    {
        ("chunks", "embedding"): "documents",
        ("chunk_ivf", "embedding"): "documents",
        ("memory_embeddings", "embedding"): "memory",
        ("memory_embeddings", "memory_key_embedding"): "memory",
        ("memory_chunks", "embedding"): "memory",
        ("code_chunks", "embedding"): "code",
        ("code_chunks_prefix", "embedding"): "code",
        ("code_summaries", "embedding"): "code",
        ("code_answers", "question_embedding"): "code",
        ("conversation_embeddings", "embedding"): "conversations",
        ("session_summaries", "summary_embedding"): "conversations",
        ("entity_vectors", "entity_embedding"): "entities",
        ("entity_summaries", "summary_embedding"): "entities",
        ("qa_item_embeddings", "embedding"): "tracker",
        ("categories", "embedding"): "other",
        ("query_nodes", "embedding"): "other",
        ("events", "embedding"): Excluded(
            "the request telemetry stream, whose rows record that a call ran: no writer"
            " fills the column and no search ranks it"
        ),
        ("chunk_vectors", "embedding"): Excluded(
            "the documents graph table: a copy of chunks.embedding"
        ),
        ("memory_vectors", "embedding"): Excluded(
            "the memory graph table: a copy of memory_embeddings.embedding"
        ),
        ("chunk_vectors_staging", "embedding"): Excluded(
            "the documents staging table: a build's copy of chunks.embedding"
        ),
        ("memory_vectors_staging", "embedding"): Excluded(
            "the memory staging table: a build's copy of memory_embeddings.embedding"
        ),
        ("memory_chunk_vectors", "embedding"): Excluded(
            "the memory chunk graph table: a copy of memory_chunks.embedding"
        ),
        ("memory_chunk_vectors_staging", "embedding"): Excluded(
            "the memory chunk staging table: a build's copy of memory_chunks.embedding"
        ),
        **{
            (f"{cls}_{kind}", "embedding"): Excluded(
                f"the {cls} {what}: a copy of the vectors of the class's indexed base tables"
            )
            for cls in SHARED_GRAPH_CLASSES
            for kind, what in (("hnsw", "graph table"), ("hnsw_staging", "staging table"))
        },
        ("embedding_cache", "embedding"): Excluded(
            "a cache of provider embeddings by text; no search ranks it"
        ),
        ("vector_centroids", "centroid"): Excluded(
            "the means of a clustered copy's vectors, read whole into the process to route a "
            "query; no statement ranks them"
        ),
        ("search_trace_log", "returned_scores"): Excluded("scores of returned hits, not a vector"),
        ("code_search_trace", "returned_scores"): Excluded("scores of returned hits, not a vector"),
        ("discussion_turns", "turn_confidence"): Excluded("per-turn confidences, not a vector"),
        ("events", "scores"): Excluded("scores of an event's hits, not a vector"),
        ("knowledge_catalog_index", "embedding"): Excluded(
            "catalogue card lines, compared whole: a search reads every live line of its"
            " namespaces, at most catalog_section.INDEX_LINES_MAX each"
        ),
    }
)

VersionUnit = Literal["", "ms", "s"]
# How `item_key` writes a key column of each type, in ClickHouse: in an order-preserving
# text. Text as the upper-case hex of its bytes; an integer as 16 hex digits; a UUID as
# the hex of its second half, then of its first, the order ClickHouse sorts UUIDs in.
_KEY_PART_SQL: Final[Mapping[str, str]] = MappingProxyType(
    {
        "String": "hex({c})",
        "UInt64": "leftPad(hex({c}), 16, '0')",
        "UUID": (
            "concat(substring(replaceAll(toString({c}), '-', ''), 17, 16), "
            "substring(replaceAll(toString({c}), '-', ''), 1, 16))"
        ),
    }
)


@dataclass(frozen=True)
class BaseSpec:
    """A base table whose rows its class's graph table indexes: its vector column, its
    key, its row version, and the terms that say which of its rows the graph holds."""

    table: str
    column: str
    cls: VectorClass
    # The key of a row after (org, namespace, embedding_model), in the table's sort-key
    # order, as (column, ClickHouse type).
    key: tuple[tuple[str, str], ...]
    # The column its ReplacingMergeTree keeps the newest row by, and its unit as a row
    # version: '' for a UInt64, else the milliseconds or the seconds of a time.
    version: str = "version"
    version_unit: VersionUnit = ""
    # Columns of which the graph holds only rows with one of the values, and columns
    # it holds only non-empty: terms every vector read of the table makes, beside
    # `tombstoned_at IS NULL`.
    allowed: tuple[tuple[str, tuple[str, ...]], ...] = ()
    nonempty: tuple[str, ...] = ()
    # The identity columns the table carries; an index row reads '-' for the others.
    identity: tuple[str, ...] = ()
    # Whether a row's index rows go to its agent's scope (`agent:<agent>`); else to the
    # namespace-wide scope ''.
    agent_scoped: bool = False

    @property
    def key_columns(self) -> str:
        return ", ".join(column for column, _ in self.key)

    @property
    def key_type(self) -> str:
        """The ClickHouse type of a key, as a parameter binds it: the column's own for a
        key of one column, else a tuple of them."""
        types = [t for _, t in self.key]
        return types[0] if len(types) == 1 else f"Tuple({', '.join(types)})"

    @property
    def key_sql(self) -> str:
        """The key as a value: the column for a key of one column, else a tuple."""
        return self.key_columns if len(self.key) == 1 else f"({self.key_columns})"

    @property
    def key_restriction(self) -> str:
        """The base read's term that keeps the rows of the keys `{ck}` binds
        (`key_values`): a primary-key condition on the table."""
        return f"{self.key_sql} IN {{ck:Array({self.key_type})}}"

    @property
    def item_key_sql(self) -> str:
        """`item_key` of a base row, computed in ClickHouse (`item_key`)."""
        parts = ", ".join(_KEY_PART_SQL[t].format(c=column) for column, t in self.key)
        return f"arrayStringConcat([{parts}], '.')"

    @property
    def version_sql(self) -> str:
        match self.version_unit:
            case "ms":
                return f"toUInt64(toUnixTimestamp64Milli({self.version}))"
            case "s":
                return f"toUInt64(toUnixTimestamp({self.version}))"
        return self.version

    @property
    def allowed_sql(self) -> str:
        """The terms on `allowed`'s columns, which say what a key names; '1' for none."""
        terms = [
            f"{column} IN ({', '.join(repr(v) for v in values)})" for column, values in self.allowed
        ]
        return " AND ".join(terms) or "1"

    @property
    def live_sql(self) -> str:
        """The terms of the rows the graph holds, beside the model and the width."""
        terms = ["tombstoned_at IS NULL"]
        terms += [self.allowed_sql] if self.allowed else []
        terms += [f"{column} != ''" for column in self.nonempty]
        return " AND ".join(terms)

    @property
    def index_scope_sql(self) -> str:
        """The scope of a base row's index rows, computed in ClickHouse."""
        return "concat('agent:', agent)" if self.agent_scoped else "''"

    def identity_sql(self, column: str) -> str:
        return column if column in self.identity else "'-'"


# Every base table a graph table of its class indexes, by table: in each class, the table
# of the class's base column first. A class's other vector columns stay on their scan:
# `UNINDEXED` says why.
BASES: Final[Mapping[str, BaseSpec]] = MappingProxyType(
    {
        spec.table: spec
        for spec in (
            BaseSpec(
                "code_chunks", "embedding", "code", (("path", "String"), ("chunk_id", "UUID"))
            ),
            BaseSpec(
                "code_summaries",
                "embedding",
                "code",
                # A file's card: the graph holds no module's, so a path names one row.
                (("scope_path", "String"),),
                allowed=(("scope_type", ("file",)),),
                nonempty=("summary",),
            ),
            BaseSpec(
                "conversation_embeddings",
                "embedding",
                "conversations",
                (("thread_id", "String"), ("msg_id", "String")),
                version="ts",
                version_unit="ms",
                allowed=(("role", ("user", "assistant")),),
                identity=("agent", "user_id"),
                agent_scoped=True,
            ),
            BaseSpec(
                "session_summaries",
                "summary_embedding",
                "conversations",
                (("agent", "String"), ("user_id", "String"), ("session_id", "String")),
                identity=("agent", "user_id", "session_id"),
                agent_scoped=True,
            ),
            BaseSpec(
                "entity_vectors",
                "entity_embedding",
                "entities",
                (
                    ("agent", "String"),
                    ("user_id", "String"),
                    ("entity_text", "String"),
                    ("memory_key", "String"),
                ),
                version="created_at",
                version_unit="s",
                identity=("agent", "user_id"),
            ),
            BaseSpec(
                "qa_item_embeddings",
                "embedding",
                "tracker",
                (("kind", "String"), ("number", "UInt64")),
            ),
            BaseSpec("categories", "embedding", "other", (("name", "String"),)),
        )
    }
)
# The vector columns of those classes that no graph indexes, and why: their reads stay
# on the scan.
UNINDEXED: Final[Mapping[tuple[str, str], str]] = MappingProxyType(
    {
        ("code_chunks_prefix", "embedding"): (
            "a cut of code_chunks.embedding no search ranks through a graph"
        ),
        ("code_answers", "question_embedding"): (
            "the answer cache, read for one question at a time; an answer that quoted the "
            "memories of another namespace leaves with that namespace, and a copy in the "
            "graph of the namespace it was asked in would outlive it"
        ),
        ("entity_summaries", "summary_embedding"): (
            "read only for the entities a query names, which the scan of those rows ranks"
        ),
        ("query_nodes", "embedding"): "an aggregate state of query vectors, read by key",
    }
)


def bases_of(cls: VectorClass) -> tuple[BaseSpec, ...]:
    """The base tables the class's graph table indexes, in the order of `BASES`."""
    return tuple(spec for spec in BASES.values() if spec.cls == cls)


def _part(value: Any, ch_type: str) -> str:
    """One key column's value as `item_key` writes it (`_KEY_PART_SQL`)."""
    if ch_type == "String":
        return str(value).encode().hex().upper()
    if ch_type == "UInt64":
        return f"{int(value):016X}"
    if ch_type == "UUID":
        text = (value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))).hex
        return text[16:] + text[:16]
    raise ValueError(f"no key encoding for {ch_type}")


def _value(part: str, ch_type: str) -> Any:
    """A key column's value back from its part of `item_key`, as a parameter binds it."""
    if ch_type == "String":
        return bytes.fromhex(part).decode()
    if ch_type == "UInt64":
        if len(part) != 16:
            raise ValueError("not a UInt64 key part")
        return int(part, 16)
    return str(uuid.UUID(part[16:] + part[:16]))


def key_text(base: str, values: Sequence[Any]) -> str:
    """`item_key` of the key column values `values`, in the order of `BaseSpec.key`."""
    return ".".join(_part(v, t) for v, (_, t) in zip(values, BASES[base].key, strict=True))


def item_key(base: str, row: Mapping[str, Any]) -> str:
    """The key of a base row as an index row holds it: each key column's value in an
    encoding that orders as ClickHouse orders the column (`_KEY_PART_SQL`), joined by
    '.', which sorts before every character of a part. So keys order as the base table's
    rows do, and a range of a walk is a range of `item_key` too."""
    return key_text(base, [row[column] for column, _ in BASES[base].key])


def key_of(base: str, key: str) -> tuple[Any, ...]:
    """The key column values an index row's `item_key` names, typed for a parameter: an
    integer column's as an int, every other as text. ValueError on a key of another
    shape."""
    columns = BASES[base].key
    parts = key.split(".")
    if len(parts) != len(columns):
        raise ValueError(f"not a key of {base}")
    try:
        return tuple(_value(p, t) for p, (_, t) in zip(parts, columns, strict=True))
    except (ValueError, UnicodeDecodeError) as e:
        raise ValueError(f"not a key of {base}") from e


def key_values(base: str, keys: Sequence[str]) -> list[Any]:
    """The value `{ck}` of `BaseSpec.key_restriction` binds for the index keys `keys`:
    each key's values (`key_of`), or its one value for a key of one column."""
    found = [key_of(base, key) for key in keys]
    return [k[0] for k in found] if len(BASES[base].key) == 1 else found


def scope_of(base: str, row: Mapping[str, Any]) -> str:
    """The scope of a base row's index rows: `index_scope_sql` in Python."""
    return f"agent:{row['agent']}" if BASES[base].agent_scoped else ""


def version_of(base: str, row: Mapping[str, Any]) -> int:
    """A base row's version as `version_sql` computes it; 0 when the row holds none, as a
    row whose column ClickHouse is left to default holds none until it is written."""
    spec = BASES[base]
    value = row.get(spec.version)
    if not value:
        return 0
    if spec.version_unit == "":
        return int(value)
    at: datetime | None = as_aware_utc(value)
    if at is None:
        return 0
    seconds = int(at.timestamp())
    if spec.version_unit == "s":
        return seconds
    return seconds * 1000 + at.microsecond // 1000


def servable(base: str, row: Mapping[str, Any]) -> bool:
    """Whether the graph holds a base row: `live_sql` in Python."""
    spec = BASES[base]
    return (
        row.get("tombstoned_at") is None
        and all(str(row.get(column)) in values for column, values in spec.allowed)
        and all(row.get(column) for column in spec.nonempty)
    )


def width_of(row: Mapping[str, Any]) -> int:
    """A base row's vector width as its `embedding_dim` column holds it."""
    return int(row.get("embedding_dim") or 0)


_CHUNK_STATE: Final = "loom.chunk_vector_state"
_MEMORY_STATE: Final = "loom.memory_vector_state"


def _shared(cls: VectorClass, *tables: str) -> tuple[ClassTables, ...]:
    index = CLASS_INDEXES[cls]
    return tuple(
        ClassTables(f"loom.{t}", index.state_table, (index.index_table,) if t in BASES else ())
        for t in tables
    )


# One entry per base table of a class, the table of its base column first.
CLASS_TABLES: Final[Mapping[VectorClass, tuple[ClassTables, ...]]] = MappingProxyType(
    {
        "documents": (
            ClassTables(
                "loom.chunks", _CHUNK_STATE, ("loom.chunk_vectors",), copy="loom.chunk_ivf"
            ),
        ),
        "memory": (
            ClassTables("loom.memory_embeddings", _MEMORY_STATE, ("loom.memory_vectors",)),
            ClassTables("loom.memory_chunks", _MEMORY_STATE, ("loom.memory_chunk_vectors",)),
        ),
        "code": _shared(
            "code", "code_chunks", "code_chunks_prefix", "code_summaries", "code_answers"
        ),
        "conversations": _shared("conversations", "conversation_embeddings", "session_summaries"),
        "entities": _shared("entities", "entity_vectors", "entity_summaries"),
        "tracker": _shared("tracker", "qa_item_embeddings"),
        "other": _shared("other", "categories", "query_nodes"),
    }
)


def class_of(table: str, column: str = "embedding") -> VectorClass:
    """The class of a vector column; `table` with or without its database. A code
    label's own table (`LOOM_CODE_VECTOR_TABLES`) holds code chunks, so its `embedding`
    is `code`. Raises ValueError for an excluded or unmapped column, so a new read names
    its class before it ranks."""
    name = table.removeprefix("loom.")
    found = VECTOR_COLUMNS.get((name, column))
    if found is None and column == "embedding" and code_tables.is_chunks_table(table):
        return "code"
    if isinstance(found, Excluded):
        raise ValueError(f"{name}.{column} has no vector class: {found.reason}")
    if found is None:
        raise ValueError(
            f"{name}.{column} has no vector class: map it in server/core/vectors/index/classes.py"
        )
    return found


def graph_class(table: str) -> VectorClass:
    """The class whose graph index tables (`ClassTables.graph`) include `table`,
    `loom.`-qualified. Raises ValueError for a table no class builds a graph in."""
    for cls, tables in CLASS_TABLES.items():
        if any(table in t.graph for t in tables):
            return cls
    raise ValueError(f"{table} is no graph index table of a vector class")


def columns_of(cls: VectorClass) -> list[tuple[str, str]]:
    """The (table, column) pairs of a class, its base column first."""
    return [key for key, found in VECTOR_COLUMNS.items() if found == cls]


def codes_first_multiplier(cls: VectorClass) -> float:
    """The shortlist multiplier of a codes-first scan of the class
    (`vector_codes_first_multiplier_<class>`), read at call time: the settings are live."""
    match cls:
        case "documents":
            return settings.vector_codes_first_multiplier_documents
        case "memory":
            return settings.vector_codes_first_multiplier_memory
        case "code":
            return settings.vector_codes_first_multiplier_code
        case "conversations":
            return settings.vector_codes_first_multiplier_conversations
        case "entities":
            return settings.vector_codes_first_multiplier_entities
        case "tracker":
            return settings.vector_codes_first_multiplier_tracker
        case "other":
            return settings.vector_codes_first_multiplier_other
    raise ValueError(f"unknown vector class {cls!r}")


def scanned_columns(cls: VectorClass) -> list[tuple[str, str]]:
    """The (table, column) pairs a scan of the class reads, the first of which decides its
    scan method: the copy of a class whose vectors are copied (the documents'
    `chunk_ivf`), whose base table keeps the vectors only of the namespaces the copy
    leaves out; else every column of the class."""
    copies = [(t.copy.removeprefix("loom."), "embedding") for t in CLASS_TABLES[cls] if t.copy]
    return copies or columns_of(cls)
