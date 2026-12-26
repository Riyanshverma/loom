"""The erasure steps of the index tables, `loom.chunk_vectors`, `loom.memory_vectors`,
`loom.memory_chunk_vectors` and the vector classes' shared graph tables
`loom.<class>_hnsw`, and of the staging tables a build fills before it moves their parts
into them (`*_staging`): whole partitions, never rows.

Each table has one partition per (org, namespace, embedding_model), the memory index's
tables one per scope as well, and a class's tables one per base table and scope as well.
An erasure drops a staging table's partitions before the index table's: a `REPLACE
PARTITION` the build sends between the two moves rows the second drop then removes, and
one sent after both moves nothing. ClickHouse does not search the graph of a part that
holds a deleted row, so no row leaves these tables one by one: an erasure drops every
partition of each namespace in scope. The rows are derived from `loom.chunks`,
`loom.memory_embeddings`, `loom.memory_chunks` and the classes' base tables, which keep
every row the erasure did not reach.

A partition is addressed by its id. The id is read from `_partition_id` under the
scope's own (org, namespace) predicate, checked to be hexadecimal and bound as a
parameter: ClickHouse derives it as a hash of the partition tuple, so no org or
namespace name reaches the statement. The drop carries
`max_partition_size_to_drop = 0`: ClickHouse refuses a drop above its size limit
otherwise, and an erasure must not wait for an operator to lift it.

The saga steps that call these (`server/erasure/app/saga_steps.py`) ask for the index
to be built again before and after the drop, and wait out a fill statement that may
still commit.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any

from server.core.ch import decision_settings
from server.core.repo_base import _CHClient, _default_client
from server.core.vectors.index.classes import CLASS_INDEXES
from server.core.vectors.index.staging import checked_ids
from server.erasure.store.mutations import ns_list_predicate
from server.erasure.store.predicates import ORG_NS, ORG_UID, SESSION_TURN_COPIES

CHUNK_TABLE = "loom.chunk_vectors"
MEMORY_TABLE = "loom.memory_vectors"
CHUNK_STAGING = "loom.chunk_vectors_staging"
MEMORY_STAGING = "loom.memory_vectors_staging"
MEMORY_CHUNK_TABLE = "loom.memory_chunk_vectors"
MEMORY_CHUNK_STAGING = "loom.memory_chunk_vectors_staging"
# The staging table of each index table.
STAGING_OF = {
    CHUNK_TABLE: CHUNK_STAGING,
    MEMORY_TABLE: MEMORY_STAGING,
    MEMORY_CHUNK_TABLE: MEMORY_CHUNK_STAGING,
    **{spec.index_table: spec.staging_table for spec in CLASS_INDEXES.values()},
}
# The tables that hold vector copies of a document's chunks, in the order a read of what
# they store takes them: a build's swap copies its staging rows into the index table and
# then drops its own, so rows a swap moves between the two reads are where the second
# finds them.
CHUNK_COPIES = (CHUNK_STAGING, CHUNK_TABLE)


# Every namespace of the org that holds a row of the user.
USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.chunk_vectors WHERE {ORG_UID} ORDER BY namespace"
)
STAGING_USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.chunk_vectors_staging WHERE {ORG_UID} ORDER BY namespace"
)
# A summary or a shared copy built from the user's memories is a search document of
# another identity in the namespace of those memories, so the namespaces of the user's
# memory rows are dropped too.
_OF_USER_MEMORIES = (
    "WHERE org = {org:String} AND (user_id = {uid:String} OR namespace IN "
    f"(SELECT namespace FROM loom.memory WHERE {ORG_UID})) ORDER BY namespace"
)
MEMORY_USER_NAMESPACES = f"SELECT DISTINCT namespace FROM loom.memory_vectors {_OF_USER_MEMORIES}"
MEMORY_STAGING_USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.memory_vectors_staging {_OF_USER_MEMORIES}"
)
# The user's memory chunks are theirs, and the chunks of no user under the user's
# memories and of a summary of them (`steps_memory.delete_memory_chunks_by_user`): the
# namespaces of the user's memory rows are dropped too.
MEMORY_CHUNK_USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.memory_chunk_vectors {_OF_USER_MEMORIES}"
)
MEMORY_CHUNK_STAGING_USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.memory_chunk_vectors_staging {_OF_USER_MEMORIES}"
)
# The classes whose rows carry a user. An index row of a turn names the user its turn
# named when it was copied: a turn written unowned and saved by the user later names
# the user in `loom.conversation_embeddings` alone, so the namespaces of the user's turns
# there are dropped too, read before `conversations.tombstone` deletes them
# (`class_vectors.mark_conversations`). A session's digest carries the user's own id. An
# entity row of another user can name a memory key of the user, so the namespaces of the
# user's memory rows are dropped too.
_OF_USER_TURNS = (
    "WHERE org = {org:String} AND (user_id = {uid:String} OR namespace IN "
    f"(SELECT namespace FROM loom.conversation_embeddings WHERE {ORG_UID})) ORDER BY namespace"
)
CONVERSATIONS_USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.conversations_hnsw {_OF_USER_TURNS}"
)
CONVERSATIONS_STAGING_USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.conversations_hnsw_staging {_OF_USER_TURNS}"
)
ENTITIES_USER_NAMESPACES = f"SELECT DISTINCT namespace FROM loom.entities_hnsw {_OF_USER_MEMORIES}"
ENTITIES_STAGING_USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.entities_hnsw_staging {_OF_USER_MEMORIES}"
)
# A row of one session's turns in the conversation graph, and in its staging table.
SESSION_TURNS = (
    "SELECT 1 FROM loom.conversations_hnsw "
    f"WHERE org = {{org:String}} AND {SESSION_TURN_COPIES} LIMIT 1"
)
STAGING_SESSION_TURNS = (
    "SELECT 1 FROM loom.conversations_hnsw_staging "
    f"WHERE org = {{org:String}} AND {SESSION_TURN_COPIES} LIMIT 1"
)
# Each spelled out, so the mutation inventory test sees it.
DROP_PARTITION = (
    "ALTER TABLE loom.chunk_vectors DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
MEMORY_DROP_PARTITION = (
    "ALTER TABLE loom.memory_vectors DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
STAGING_DROP_PARTITION = (
    "ALTER TABLE loom.chunk_vectors_staging DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
MEMORY_STAGING_DROP_PARTITION = (
    "ALTER TABLE loom.memory_vectors_staging DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
MEMORY_CHUNK_DROP_PARTITION = (
    "ALTER TABLE loom.memory_chunk_vectors DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
MEMORY_CHUNK_STAGING_DROP_PARTITION = (
    "ALTER TABLE loom.memory_chunk_vectors_staging DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
CODE_DROP_PARTITION = (
    "ALTER TABLE loom.code_hnsw DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
CODE_STAGING_DROP_PARTITION = (
    "ALTER TABLE loom.code_hnsw_staging DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
CONVERSATIONS_DROP_PARTITION = (
    "ALTER TABLE loom.conversations_hnsw DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
CONVERSATIONS_STAGING_DROP_PARTITION = (
    "ALTER TABLE loom.conversations_hnsw_staging DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
ENTITIES_DROP_PARTITION = (
    "ALTER TABLE loom.entities_hnsw DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
ENTITIES_STAGING_DROP_PARTITION = (
    "ALTER TABLE loom.entities_hnsw_staging DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
TRACKER_DROP_PARTITION = (
    "ALTER TABLE loom.tracker_hnsw DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
TRACKER_STAGING_DROP_PARTITION = (
    "ALTER TABLE loom.tracker_hnsw_staging DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
OTHER_DROP_PARTITION = (
    "ALTER TABLE loom.other_hnsw DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
OTHER_STAGING_DROP_PARTITION = (
    "ALTER TABLE loom.other_hnsw_staging DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
# Each table's drop, and its read of the namespaces that hold a row of a user where its
# rows carry one.
_DROPS = {
    CHUNK_TABLE: DROP_PARTITION,
    MEMORY_TABLE: MEMORY_DROP_PARTITION,
    CHUNK_STAGING: STAGING_DROP_PARTITION,
    MEMORY_STAGING: MEMORY_STAGING_DROP_PARTITION,
    MEMORY_CHUNK_TABLE: MEMORY_CHUNK_DROP_PARTITION,
    MEMORY_CHUNK_STAGING: MEMORY_CHUNK_STAGING_DROP_PARTITION,
    "loom.code_hnsw": CODE_DROP_PARTITION,
    "loom.code_hnsw_staging": CODE_STAGING_DROP_PARTITION,
    "loom.conversations_hnsw": CONVERSATIONS_DROP_PARTITION,
    "loom.conversations_hnsw_staging": CONVERSATIONS_STAGING_DROP_PARTITION,
    "loom.entities_hnsw": ENTITIES_DROP_PARTITION,
    "loom.entities_hnsw_staging": ENTITIES_STAGING_DROP_PARTITION,
    "loom.tracker_hnsw": TRACKER_DROP_PARTITION,
    "loom.tracker_hnsw_staging": TRACKER_STAGING_DROP_PARTITION,
    "loom.other_hnsw": OTHER_DROP_PARTITION,
    "loom.other_hnsw_staging": OTHER_STAGING_DROP_PARTITION,
}
_USER_NAMESPACES = {
    CHUNK_TABLE: USER_NAMESPACES,
    MEMORY_TABLE: MEMORY_USER_NAMESPACES,
    CHUNK_STAGING: STAGING_USER_NAMESPACES,
    MEMORY_STAGING: MEMORY_STAGING_USER_NAMESPACES,
    MEMORY_CHUNK_TABLE: MEMORY_CHUNK_USER_NAMESPACES,
    MEMORY_CHUNK_STAGING: MEMORY_CHUNK_STAGING_USER_NAMESPACES,
    "loom.conversations_hnsw": CONVERSATIONS_USER_NAMESPACES,
    "loom.conversations_hnsw_staging": CONVERSATIONS_STAGING_USER_NAMESPACES,
    "loom.entities_hnsw": ENTITIES_USER_NAMESPACES,
    "loom.entities_hnsw_staging": ENTITIES_STAGING_USER_NAMESPACES,
}
_PARTITIONS = (
    "SELECT _partition_id AS partition_id, count() AS n FROM {table} "
    "WHERE {where} GROUP BY _partition_id ORDER BY _partition_id"
)


async def _drop_partitions(
    table: str,
    where: str,
    params: dict[str, Any],
    ch: _CHClient | None,
    keep: Collection[str] = (),
) -> int:
    """Drop every partition of `table` that holds a row under `where`, but those whose
    id `keep` names; the rows they held. The listing decides what is dropped, so a
    decision read. With no row in scope it issues no `ALTER`, so a step that runs again
    costs one read."""
    drop = _DROPS[table]
    ch = ch or _default_client()
    rows = await ch.query_all(
        _PARTITIONS.format(table=table, where=where), params=params, settings=decision_settings()
    )
    partitions = [
        (str(row["partition_id"]), int(row["n"]))
        for row in rows
        if str(row["partition_id"]) not in keep
    ]
    # Refused before any drop: an id of another shape is not one this step read.
    checked_ids(table, (partition_id for partition_id, _ in partitions))
    for partition_id, _ in partitions:
        await ch.execute(drop, params={"partition_id": partition_id})
    return sum(n for _, n in partitions)


async def drop_partitions_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    table: str = CHUNK_TABLE,
    keep: Collection[str] = (),
    ch: _CHClient | None = None,
) -> int:
    """Every partition of `table` of the namespace, or of each namespace of a list, but
    those whose id `keep` names."""
    if isinstance(namespace, str):
        return await _drop_partitions(table, ORG_NS, {"org": org, "ns": namespace}, ch, keep)
    names = {"org": org, "ns": [str(ns) for ns in namespace]}
    return await _drop_partitions(table, ns_list_predicate(ORG_NS), names, ch, keep)


async def drop_index_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    table: str = CHUNK_TABLE,
    ch: _CHClient | None = None,
) -> int:
    """Every partition of the namespace, or of each namespace of a list, in the index
    table `table` and its staging table, the staging table first."""
    staged = await drop_partitions_by_namespace(org, namespace, table=STAGING_OF[table], ch=ch)
    return staged + await drop_partitions_by_namespace(org, namespace, table=table, ch=ch)


async def holds_session_turns(
    org: str, namespace: str, session_id: str, *, ch: _CHClient | None = None
) -> bool:
    """Whether the namespace's conversation graph, or its staging table, holds a turn of
    the session (`predicates.SESSION_TURN_COPIES`): whether a session erasure drops the
    namespace's index, so a decision read."""
    client = ch or _default_client()
    params = {"org": org, "ns": namespace, "sid": session_id}
    for sql in (SESSION_TURNS, STAGING_SESSION_TURNS):
        if await client.query_all(sql, params=params, settings=decision_settings()):
            return True
    return False


async def namespaces_of_user(
    org: str, user_id: str, *, table: str = CHUNK_TABLE, ch: _CHClient | None = None
) -> list[str]:
    """Every namespace of the org whose index in `table`, or its staging table, holds a
    row of the user: the namespaces a user erasure drops, so a decision read. The other
    rows of their partitions leave too: they are copies of rows the source table still
    holds. The staging table is read first: a build's rows move from it into the index
    table (the swap copies them, then the build drops its own), so a swap and a drop that
    land between the two reads leave the rows where the second read finds them."""
    client = ch or _default_client()
    found: set[str] = set()
    for of in (STAGING_OF[table], table):
        rows = await client.query_all(
            _USER_NAMESPACES[of], params={"org": org, "uid": user_id}, settings=decision_settings()
        )
        found.update(str(row["namespace"]) for row in rows)
    return sorted(found)
