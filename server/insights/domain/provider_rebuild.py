"""Exhaustive vector-surface contract for a deployment-wide embedding change.

Changing a model is not equivalent to running the memory-only reembed command.
The coordinator must account for every live vector column before it may begin
rewriting data. Unknown surfaces fail closed, including operator-created tables.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

RebuildAction = Literal[
    "reembed",
    "invalidate_cache",
    "derive_prefix",
    "preserve_history",
    "derive_index",
    "refresh_catalog",
    "derive_copy",
]


@dataclass(frozen=True)
class EmbeddingSurface:
    table: str
    column: str
    action: RebuildAction


# This inventory is checked against the canonical schema and the live database.
# Two vectors in one row (memory text and key) are deliberately separate entries.
EMBEDDING_SURFACES = (
    EmbeddingSurface("categories", "embedding", "reembed"),
    # The narrow coded copy of `chunks` vectors, where every document chunk's vector but
    # an access mirror's and a derived shadow's is read. Its twin carries no live row: each
    # page of the `chunks` rebuild writes the copy rows of its new vectors into it
    # (`COPY_TWINS`), and publication refuses until it holds one for each.
    EmbeddingSurface("chunk_ivf", "embedding", "derive_copy"),
    # The index table for document vectors: copies of `chunks` vectors under a vector
    # index of one width. It gets no twin and no re-embedding: publication empties it
    # and declares its index for the new width.
    EmbeddingSurface("chunk_vectors", "embedding", "derive_index"),
    # The staging table a build of that index fills before it moves the parts in: the
    # index table's structure, emptied and declared for the new width with it. A build
    # in flight begins again under the new model.
    EmbeddingSurface("chunk_vectors_staging", "embedding", "derive_index"),
    EmbeddingSurface("chunks", "embedding", "reembed"),
    EmbeddingSurface("code_answers", "question_embedding", "reembed"),
    EmbeddingSurface("code_chunks", "embedding", "reembed"),
    EmbeddingSurface("code_chunks_prefix", "embedding", "derive_prefix"),
    # The code class's graph table and its staging table, as `chunk_vectors`: copies of
    # the code tables' vectors, emptied and declared for the new width at publication.
    EmbeddingSurface("code_hnsw", "embedding", "derive_index"),
    EmbeddingSurface("code_hnsw_staging", "embedding", "derive_index"),
    EmbeddingSurface("code_summaries", "embedding", "reembed"),
    EmbeddingSurface("conversation_embeddings", "embedding", "reembed"),
    # The other classes' graph and staging tables, as the code class's.
    EmbeddingSurface("conversations_hnsw", "embedding", "derive_index"),
    EmbeddingSurface("conversations_hnsw_staging", "embedding", "derive_index"),
    EmbeddingSurface("embedding_cache", "embedding", "invalidate_cache"),
    EmbeddingSurface("entities_hnsw", "embedding", "derive_index"),
    EmbeddingSurface("entities_hnsw_staging", "embedding", "derive_index"),
    EmbeddingSurface("entity_summaries", "summary_embedding", "reembed"),
    EmbeddingSurface("entity_vectors", "entity_embedding", "reembed"),
    # Events are immutable observations of past calls, not the live index, and no writer
    # fills their vector column: a rebuild leaves the table as it is.
    EmbeddingSurface("events", "embedding", "preserve_history"),
    # The catalogue refresh derives every line from the current cards. Clearing
    # it also covers an endpoint change that keeps the model name and width.
    EmbeddingSurface("knowledge_catalog_index", "embedding", "refresh_catalog"),
    # The index table for memory chunk vectors and its staging table, as `chunk_vectors`
    # is for chunks.
    EmbeddingSurface("memory_chunk_vectors", "embedding", "derive_index"),
    EmbeddingSurface("memory_chunk_vectors_staging", "embedding", "derive_index"),
    EmbeddingSurface("memory_chunks", "embedding", "reembed"),
    EmbeddingSurface("memory_embeddings", "embedding", "reembed"),
    EmbeddingSurface("memory_embeddings", "memory_key_embedding", "reembed"),
    # The index table for memory search vectors, as `chunk_vectors` is for chunks.
    EmbeddingSurface("memory_vectors", "embedding", "derive_index"),
    EmbeddingSurface("memory_vectors_staging", "embedding", "derive_index"),
    EmbeddingSurface("other_hnsw", "embedding", "derive_index"),
    EmbeddingSurface("other_hnsw_staging", "embedding", "derive_index"),
    EmbeddingSurface("qa_item_embeddings", "embedding", "reembed"),
    EmbeddingSurface("query_nodes", "embedding", "reembed"),
    EmbeddingSurface("session_summaries", "summary_embedding", "reembed"),
    EmbeddingSurface("tracker_hnsw", "embedding", "derive_index"),
    EmbeddingSurface("tracker_hnsw_staging", "embedding", "derive_index"),
    # The centroids of the clustered coded copies, trained in the old model's space and
    # worthless in the new one: its twin is published empty, and each scope trains again.
    EmbeddingSurface("vector_centroids", "centroid", "invalidate_cache"),
)

# Actions whose table gets no rebuild twin: it is not snapshotted, prepared or renamed.
NO_TWIN_ACTIONS: frozenset[RebuildAction] = frozenset(
    {"preserve_history", "derive_index", "refresh_catalog"}
)

# Actions whose twin carries no live row, so the snapshot copies none either: a cache's
# twin is published empty, and a copy's is filled from the rebuilt rows of the table it
# copies.
EMPTY_TWIN_ACTIONS: frozenset[RebuildAction] = frozenset({"invalidate_cache", "derive_copy"})

# Each copy's twin and the table whose rebuilt rows fill it. The copy's own rebuild step,
# which comes first in `REBUILD_TABLES`, empties it.
COPY_TWINS: dict[str, str] = {"chunk_ivf": "chunks"}

# The tables whose rows may store no vector beside a positive `embedding_dim`: the vector
# is in the copy, and the rebuild embeds the row's text all the same.
VECTOR_IN_COPY: frozenset[str] = frozenset(COPY_TWINS.values())

EMPTY_TWIN_TABLES = tuple(
    dict.fromkeys(
        surface.table for surface in EMBEDDING_SURFACES if surface.action in EMPTY_TWIN_ACTIONS
    )
)

REBUILD_TABLES = tuple(
    dict.fromkeys(
        surface.table for surface in EMBEDDING_SURFACES if surface.action not in NO_TWIN_ACTIONS
    )
)

# A catalogue alone also requires publication to clear its old vectors.
# The model-keyed embedding cache alone does not.
REEMBED_TABLES = tuple(
    dict.fromkeys(
        surface.table
        for surface in EMBEDDING_SURFACES
        if surface.action in ("reembed", "derive_prefix", "refresh_catalog")
    )
)

# Candidate preparation clones a table's DDL on one node; replicated and shared
# engines need their own replication-path plan before a rebuild can publish.
PUBLISHABLE_ENGINES = frozenset({"MergeTree", "ReplacingMergeTree", "AggregatingMergeTree"})


def unpublishable_refusal(tables: tuple[tuple[str, str], ...]) -> str:
    """Why a dashboard embedding change is refused, or "" when it can publish."""
    if not tables:
        return ""
    name, engine = tables[0]
    found = (
        f"{len(tables)} tables, such as loom.{name} ({engine}), use other engines"
        if len(tables) > 1
        else f"loom.{name} uses {engine}"
    )
    return (
        f"The embedding rebuild can publish only to local MergeTree tables; {found}. "
        "Change the embedding model in the server environment instead, then re-embed each "
        "index as the operations maintenance guide describes."
    )


_VECTOR_TYPE = re.compile(r"Array\((?:BFloat16|Float32|Float64)\)|QBit\(")

# These are scalar scores, one a result or a transcript turn, not vectors in the
# provider's coordinate space. Keep the exclusions explicit and auditable.
NON_VECTOR_ARRAYS = frozenset(
    {
        ("code_search_trace", "returned_scores"),
        ("discussion_turns", "turn_confidence"),
        ("events", "scores"),
        ("search_trace_log", "returned_scores"),
    }
)


def rebuild_surfaces(columns: Iterable[Mapping[str, str]]) -> tuple[EmbeddingSurface, ...]:
    """Resolve the live inventory; never silently skip an unfamiliar vector.

    Input is system.columns metadata for physical tables only. Missing known
    tables are also errors: a partial schema cannot prove a complete rebuild.
    Scalar dimension/token counts are not vector surfaces.
    """
    actual = {
        (row["table"], row["name"]) for row in columns if _VECTOR_TYPE.search(row["type"])
    } - NON_VECTOR_ARRAYS
    expected = {(surface.table, surface.column) for surface in EMBEDDING_SURFACES}
    if actual != expected:
        unknown = ", ".join(f"{table}.{column}" for table, column in sorted(actual - expected))
        missing = ", ".join(f"{table}.{column}" for table, column in sorted(expected - actual))
        raise ValueError(
            f"Embedding rebuild inventory mismatch; unknown=[{unknown}], missing=[{missing}]"
        )
    return EMBEDDING_SURFACES
