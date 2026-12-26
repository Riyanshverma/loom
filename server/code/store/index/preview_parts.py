"""The physical inputs to a small, embedded repository's file previews.

The directory has one owner. The reader still races inserts, merges, background
mutations and embedding repairs that leave the Git revision unchanged. Compare the
whole part inventory at both ends of a fill and on every reuse. A different engine,
a table replacement or a changed part makes the old data unusable.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from server.core.ch import decision_reads
from server.core.ch_names import database
from server.core.repo_base import _CHClient

# Include the inputs to the hourly snapshot and to its on-demand calculation.
_TABLES = (
    "code_chunks",
    "code_doc_stats",
    "code_term_df",
    "code_term_freq",
    "code_symbols",
    "code_symbol_stats",
    "code_unit_signal",
    "code_pr_history",
)
# not a setting: the active parts of the embedded store's code tables, every repository's,
# that one inventory read returns and every fill and reuse compares; past it no repository
# is prepared, and the reads answer as without preparation
_MAX_PARTS = 256
# not a setting: the uncompressed bytes of those parts, every repository's; past it no
# repository is prepared, and the reads answer as without preparation
_MAX_BYTES = 96 * 1024 * 1024
_NIL = "00000000-0000-0000-0000-000000000000"


@dataclass(frozen=True)
class Inventory:
    node: str
    parts: tuple[tuple[str, str, str, str], ...]
    populated: frozenset[str]


def _checked(rows: list[dict[str, Any]]) -> Inventory | None:
    if not rows or len(rows) > _MAX_PARTS + len(_TABLES):
        return None
    node = str(rows[0]["node"] or "")
    if node in ("", _NIL):
        return None
    # UNION ALL can return a part before its table. Require one identity for every source.
    tables = [row for row in rows if not row["part"]]
    ids = {str(row["source"]): str(row["id"] or "") for row in tables}
    if len(tables) != len(_TABLES) or ids.keys() != set(_TABLES):
        return None
    populated: set[str] = set()
    parts: list[tuple[str, str, str, str]] = []
    size = 0
    for row in rows:
        table = str(row["source"])
        identity = ids.get(table, "")
        if identity in ("", _NIL) or str(row["node"]) != node or row["pending"]:
            return None
        part = str(row["part"] or "")
        if not part:
            continue
        digest = str(row["digest"] or "")
        if len(digest) != 32 or not digest.strip("0") or row["masked"] or part.startswith("patch-"):
            return None
        populated.add(table)
        size += int(row["bytes"])
        parts.append((table, identity, part, digest))
    parts.extend((table, ids[table], "", "") for table in ids.keys() - populated)
    if len(parts) > _MAX_PARTS or "code_chunks" not in populated or size > _MAX_BYTES:
        return None
    return Inventory(node, tuple(sorted(parts)), frozenset(populated))


async def inventory(ch: _CHClient) -> Inventory | None:
    """Read metadata only. Empty tables participate, including an empty outcome log."""
    with decision_reads():
        rows = await ch.query_all(
            """
        SELECT serverUUID() AS node, name AS source, uuid AS id,
               '' AS part, '' AS digest, 0 AS masked, 0 AS bytes,
               name IN (
                   SELECT table FROM system.mutations
                   WHERE database = {db:String} AND table IN {names:Array(String)} AND NOT is_done
               ) AS pending
        FROM system.tables
        WHERE database = {db:String} AND name IN {names:Array(String)}
          AND endsWith(engine, 'MergeTree')
        UNION ALL
        SELECT serverUUID(), table, NULL, name, hash_of_all_files,
               has_lightweight_delete, data_uncompressed_bytes, 0
        FROM system.parts
        WHERE database = {db:String} AND table IN {names:Array(String)} AND active
        LIMIT {cap:UInt32}
        """,
            {"db": database(), "names": list(_TABLES), "cap": _MAX_PARTS + 1},
        )
    return _checked(rows)
