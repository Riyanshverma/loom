"""A namespace's memory chunk index: the rows a write copies from `loom.memory_chunks`
into `loom.memory_chunk_vectors`, and the key the build counts them by. Its spec is
`vector_index.MEMORY_CHUNK_INDEX`, and its bounds are the memory index's.

`loom.memory_chunk_vectors` is a side copy of `loom.memory_chunks`: it proposes chunks
and distances, and `loom.memory_chunks FINAL` decides what a search serves. It holds a
row for every chunk row that had no tombstone and a vector of the build's model and width
when it was written or filled. A chunk row's version is its `created_at`
(`ReplacingMergeTree(created_at)`), so a row's 4-tuple (session_id, chunk_index,
content_sha256, created_at) names one row and the index needs no `FINAL`. A chunk written
again at a later `created_at` leaves its earlier row dead, as a memory's new version
does, and one written again at its own takes a second row of its key (`worn`).

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Final

from server.memory.domain.vector_index import DEAD_ROWS_SHARE

# What an index row copies from the `loom.memory_chunks` row it mirrors: the identity,
# the model, the chunk's key, its `created_at` and its vector. The text, the parent key
# and every other column a search reads stay in the source table.
COPIED_COLUMNS: Final = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "embedding_model",
    "chunk_index",
    "content_sha256",
    "created_at",
    "embedding",
)
# The partition key of the index table: one graph per namespace and model.
PARTITION_COLUMNS: Final = ("org", "namespace", "embedding_model")

# A row's key in a namespace's index: (session_id, chunk_index, content_sha256, the
# Unix time of its `created_at`).
Key = tuple[str, int, str, int]


def parse_key(raw: Any) -> Key:
    """A key as a `build` row's `detail` holds it: a list of four values; ValueError for
    any other, which starts a new sample."""
    session_id, chunk_index, content_sha256, version = raw
    return str(session_id), int(chunk_index), str(content_sha256), int(version)


def index_rows(
    rows: Iterable[Mapping[str, Any]], *, targets: Mapping[str, tuple[str, int]]
) -> list[dict[str, Any]]:
    """The index rows of a batch of chunk rows: one for every row with no tombstone, of a
    namespace in `targets`, whose vector is of the model and the width that namespace's
    build names. A chunk with no vector has width 0 and gets none, and so does a row that
    leaves its `created_at` to the table's default, which the index row could not repeat:
    the build's walk copies it."""
    out = []
    for r in rows:
        target = targets.get(str(r["namespace"]))
        if target is None or r.get("tombstoned_at") is not None or r.get("created_at") is None:
            continue
        model, width = target
        if (
            r["embedding_model"] != model
            or r["embedding_dim"] != width
            or len(r["embedding"]) != width
        ):
            continue
        out.append({column: r[column] for column in COPIED_COLUMNS})
    return out


def worn(counts: Mapping[str, int], _state: object) -> bool:
    """Whether the index is to be built again from an empty partition: its rows that are
    not the one live copy of a chunk row pass `DEAD_ROWS_SHARE` of it. Those are its dead
    rows, whose chunk row is gone, tombstoned or written again, and each row beyond the
    first of a key (`n` less `keys`): a chunk row written again with its own
    `created_at`, as a relabel and a restore do, takes a second index row, which the
    graph proposes beside the first."""
    surplus = counts["n"] - counts["keys"]
    return counts["dead"] + surplus > DEAD_ROWS_SHARE * counts["n"]


def partition(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """The index table partition an index row goes to."""
    return tuple(row[column] for column in PARTITION_COLUMNS)
