"""What the two memory index stores (`vector_index`, `chunk_vector_index`) send the same
way, each with its own statements, cursor and key: the build's writes, walks, fills and
counts, its reads of a graph and of the exact scan, and a search's counts.

A search's count fails past its time limit rather than stop where it is, and carries
that limit in a `SETTINGS` clause of its text, since a search's client sends no settings
of its own.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any, Final

from server.core.ch import statement_timeout
from server.core.ch_class_settings import traffic_class_settings
from server.core.ch_writes import Partition, partition_blocks
from server.core.repo_base import _CHClient, _default_client, _Reads
from server.core.vectors.index import warm as warm_replicas
from server.core.vectors.index.domain import (
    COUNT_NAMES,
    FILL_SECONDS,
    FILL_TIME_LIMIT_SECONDS,
    FILTER_COUNT_SECONDS,
    INDEX_INSERT_SETTINGS,
    SOURCE_SETTINGS,
    graph_read_settings,
)

# A stored vector's key, from a row a statement returned.
type KeyOf[K] = Callable[[Mapping[str, Any]], K]

# The fill statement stops at `FILL_SECONDS`, before the drop's wait from its start ends.
FILL_SETTINGS: Final[dict[str, Any]] = {
    **INDEX_INSERT_SETTINGS,
    **SOURCE_SETTINGS,
    "max_execution_time": FILL_SECONDS,
}
COUNTS_SETTINGS: Final[dict[str, Any]] = {
    **SOURCE_SETTINGS,
    "max_execution_time": FILL_TIME_LIMIT_SECONDS,
}
COUNT_TIME: Final[Mapping[str, Any]] = {
    "max_execution_time": FILTER_COUNT_SECONDS,
    "timeout_overflow_mode": "throw",
}


def settings_clause(values: Mapping[str, Any]) -> str:
    """`values` as a statement's `SETTINGS` clause."""
    return "SETTINGS " + ", ".join(f"{name} = {value!r}" for name, value in values.items())


# --- The writes ---


async def insert(
    table: str, rows: list[dict[str, Any]], partition: Partition, ch: _CHClient | None
) -> None:
    """`rows` into the index table `table`, in blocks of at most 100 of its partitions
    (`partition`): one write's rows span as many partitions as the orgs and namespaces
    of its batch."""
    client = ch or _default_client()
    for block in partition_blocks(rows, partition):
        await client.insert(table, block, settings=INDEX_INSERT_SETTINGS)


# --- The index build ---


async def batch_end(
    sql: str, params: dict[str, Any], rows: int, ch: _CHClient | None
) -> tuple[str, bool]:
    """The cursor, as JSON, that a batch of about `rows` source rows read by `sql` under
    `params` ends at, and whether it is the namespace's last. ('', True) when no row
    follows the batch's start."""
    row = await (ch or _default_client()).query_one(sql, {**params, "n": rows})
    n = int((row or {}).get("n") or 0)
    return (json.dumps(list(row["upto"])) if row and n else "", n < rows)


async def source_count(sql: str, params: dict[str, Any], ch: _CHClient | None) -> int:
    """The `n` of a count that reads the source under `SOURCE_SETTINGS`; 0 when it
    returned no row."""
    rows = await (ch or _default_client()).query_all(sql, params, settings=SOURCE_SETTINGS)
    return int(rows[0]["n"] or 0) if rows else 0


async def fill(sql: str, params: dict[str, Any], ch: _CHClient | None) -> None:
    """Run the fill `sql`: rows copied inside ClickHouse, so no vector passes through
    the process, written without their graph, at the `background` traffic class's
    priority, below every read a request makes."""
    with statement_timeout(FILL_SECONDS):
        await (ch or _default_client()).execute(
            sql,
            params=params,
            settings={**traffic_class_settings("background"), **FILL_SETTINGS},
        )


async def walk_counts(sql: str, params: dict[str, Any], ch: _CHClient | None) -> dict[str, int]:
    """A walk's count of a range of the index (`COUNT_NAMES`), under its own time
    limit."""
    with statement_timeout(FILL_TIME_LIMIT_SECONDS):
        rows = await (ch or _default_client()).query_all(
            sql, params=params, settings=COUNTS_SETTINGS
        )
    return {name: int(rows[0][name]) for name in COUNT_NAMES}


async def first_key[K](
    sql: str, params: dict[str, Any], key: KeyOf[K], ch: _CHClient | None
) -> K | None:
    """The key of the row `sql` returns; None when it returns none."""
    row = await (ch or _default_client()).query_one(sql, params)
    return key(row) if row else None


async def keys[K](sql: str, params: dict[str, Any], key: KeyOf[K], ch: _CHClient | None) -> list[K]:
    """The key of each row `sql` returns, in order."""
    rows = await (ch or _default_client()).query_all(sql, params=params)
    return [key(r) for r in rows]


async def held_keys(sql: str, params: dict[str, Any], ch: _CHClient | None) -> int:
    """How many of the keys `params` names the staging table holds (`n`)."""
    row = await (ch or _default_client()).query_one(sql, params)
    return int((row or {}).get("n") or 0)


async def graph_read(
    sql: str,
    params: dict[str, Any],
    *,
    count: int,
    candidate_list: int,
    seconds: int,
    ch: _CHClient | None,
) -> list[dict[str, Any]]:
    """The rows of a read through a graph of `count` candidates, its `LIMIT`, which has
    `seconds` in ClickHouse and in this process. ClickHouse reads no graph for a `LIMIT`
    above `max_limit_for_vector_search_queries` and scans instead, so the read allows
    its own."""
    with statement_timeout(seconds):
        return await (ch or _default_client()).query_all(
            sql, params=params, settings=graph_read_settings(count, candidate_list, seconds)
        )


async def exact_read[K](
    sql: str, params: dict[str, Any], key: KeyOf[K], ch: _CHClient | None
) -> dict[K, float]:
    """`distances` of the rows of an exact scan of the source."""
    rows = await (ch or _default_client()).query_all(sql, params=params, settings=SOURCE_SETTINGS)
    return distances(rows, key)


def distances[K](rows: list[dict[str, Any]], key: KeyOf[K]) -> dict[K, float]:
    """Each row's key with its distance, in the rows' order."""
    return {key(r): float(r["distance"]) for r in rows}


async def warm(
    each: str,
    params: dict[str, Any],
    *,
    count: int,
    candidate_list: int,
    seconds: int,
    ch: _CHClient | None,
) -> dict[str, float]:
    """Run the graph read `each` (`warm.each_warmed`) on every replica: each replica that
    returned candidates, with its clock's time then. A replica that does not answer is
    left out. The read has `seconds`."""
    with statement_timeout(seconds):
        return await warm_replicas.warm_up(
            ch or _default_client(),
            each,
            params,
            read_settings=graph_read_settings(count, candidate_list, seconds),
        )


async def indexed(sql: str, ch: _CHClient | None) -> dict[tuple[str, str], bool]:
    """Every (org, namespace) `sql` returns, in order, and whether it holds a `method`
    row (`named`)."""
    rows = await (ch or _default_client()).query_all(sql)
    return {(str(r["org"]), str(r["namespace"])): bool(r["named"]) for r in rows}


# --- A search's counts ---


async def count(sql: str, params: dict[str, Any], ch: _Reads | None) -> int:
    """The `n` of a search's count statement; 0 when it returned no row."""
    with statement_timeout(1):
        rows = await (ch or _default_client()).query_all(sql, params)
    return int(rows[0].get("n") or 0) if rows else 0
