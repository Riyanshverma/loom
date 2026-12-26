"""The derived indexes follow an embedding change.

The catalogue has no fixed-width index. Emptying it removes the refresh markers
along with the old vectors, so the next governance pass rebuilds it from the cards.

`loom.chunk_vectors`, `loom.memory_vectors` and `loom.memory_chunk_vectors` hold copies
of `loom.chunks`, `loom.memory_embeddings` and `loom.memory_chunks` vectors under a vector
index of one width, each vector class's `loom.<class>_hnsw` holds copies of its base
tables' vectors, and so do the staging tables a build fills before it moves the parts
into them, so they get no rebuild twin. At publication their rows, which are the old
model's, are removed, and each index is declared for the new width
(`server/core/schema/vector_index_ddl.py`): ClickHouse refuses every insert of another
width.

Each statement is decided by what the table holds and declares, so a publication
that runs again after a lost response changes nothing a second time, and a table
that is empty and already declared for the new width gets no statement at all.
"""

from server.core import governance_journal
from server.core.repo_base import _CHClient, _default_client
from server.core.schema import vector_index_ddl


def truncate(table: str) -> str:
    """Empty an index table. TRUNCATE is refused above the server's table-size limit
    unless the statement lifts it; a publication runs under a drained fence and must not
    wait for an operator."""
    return f"TRUNCATE TABLE loom.{table} SYNC SETTINGS max_table_size_to_drop = 0"


async def _empty(table: str, client: _CHClient) -> None:
    count = await client.query_one(f"SELECT count() AS rows FROM loom.{table}")
    if count is None or type(count.get("rows")) is not int:
        raise ValueError(f"Cannot establish the row count of loom.{table}")
    if count["rows"]:
        with governance_journal.not_journalled("provider.index_reset"):
            await client.execute(truncate(table))


async def reset_derived_index(dimensions: int, *, ch: _CHClient | None = None) -> None:
    """Empty every index table and declare its index for `dimensions`-wide vectors.

    The caller holds the rebuild's exclusive fence with every writer drained, as for
    the table renames beside it."""
    wanted = vector_index_ddl.index_type(dimensions)
    client = ch or _default_client()
    for table in vector_index_ddl.INDEX_TABLES:
        await _empty(table, client)
        declared = await client.query_one(
            vector_index_ddl.DECLARED, {"table": table, "name": vector_index_ddl.INDEX_NAME}
        )
        if declared is not None and str(declared["type_full"]) == wanted:
            continue
        for statement in vector_index_ddl.redeclare_statements(table, dimensions):
            await client.execute(statement)
    await _empty("knowledge_catalog_index", client)
