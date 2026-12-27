"""The chunk statements of a namespace's document vector index: the rows a write copies
into `loom.chunk_vectors`, their vectors read from the coded copy (`loom.chunk_ivf`), and
what the index build (`server/core/vectors/index/build.py`) sends on `loom.chunks`, the
copy, the index table and its staging table, `loom.chunk_vectors_staging`. The module is
the build's `IndexStore`. The statements on `loom.chunk_vector_state` are core's
(`server/core/vectors/index/state.py`), and so are the ones on the staging table that
every plane shares (`server/core/vectors/index/staging.py`).

Every insert into `loom.chunk_vectors` carries `materialize_skip_indexes_on_insert = 0`:
the part is written without its graph, so the statement costs what the chunk insert
beside it costs, and a merge builds the graph. A part without a graph is scanned. The
build fills the staging table the same way, and its merges build no graph either
(`exclude_materialize_skip_indexes_on_merge`): the build asks for the graphs once, with
`MATERIALIZE INDEX` on its own partition, so no build mutation runs on the table
searches read.

Every row carries its chunk's `created_at` and the namespace's retention stamps, and
both tables take the TTL of `loom.chunks`, so a row expires with its chunk: a write's
rows take the chunk rows' time and `ch.insert` stamps them, a copy within a namespace
copies both, and a revision copy gives its rows the time and stamps it gives the chunks.
In a namespace whose rows expire, neither the build nor a restore's fill copies a chunk
past its expiry, and the build counts the rows a TTL merge left past it.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final, Protocol

from server.core import pg
from server.core.ch import statement_timeout
from server.core.ch_class_settings import traffic_class_settings
from server.core.naming import not_reserved_sql
from server.core.repo_base import _CHClient, _default_client
from server.core.retention_stamps import STAMP_COLUMNS
from server.core.vectors.index import pg_state, staging
from server.core.vectors.index import warm as warm_replicas
from server.core.vectors.index.domain import (
    COUNT_NAMES,
    FILL_SECONDS,
    FILL_TIME_LIMIT_SECONDS,
    FILTER_COUNT_SECONDS,
    INDEX_INSERT_SETTINGS,
    METHOD,
    RESCORED_ROWS_PER_GRAPH,
    SEARCH_READ_MARGIN_SECONDS,
    UNEXPIRED_SQL,
    count_columns,
    expiry_params,
    graph_read_settings,
)
from server.knowledge.domain.live_chunks import live_chunk_sql, live_copy_sql
from server.knowledge.domain.vector_copy import TABLE as COPY_TABLE
from server.knowledge.domain.vector_copy import keyed_copy_sql
from server.knowledge.domain.vector_index import DOCUMENT_INDEX, INDEX_COLUMNS
from server.knowledge.store.chunks import (
    MOVED_SQL,
    SERVED_SQL,
    RevisionMove,
    moves_params,
    moves_parts,
)
from server.knowledge.store.lexical import text_index_settings


class _SearchReader(Protocol):
    """What a search's candidate read needs of a client: a read sent with settings."""

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = ...,
        *,
        settings: dict[str, Any] | None = ...,
    ) -> list[dict[str, Any]]: ...


# The columns a statement that copies chunk rows writes: the index columns, `created_at`
# last, and the retention stamps. A copy within one (org, namespace) copies the chunks'
# time and stamps; a revision copy gives its rows the time and the target's stamps it
# gives the copied chunks (`chunks.copy_revision`), in place of the last four (`_GIVEN`).
_COPIED = ", ".join((*INDEX_COLUMNS, *STAMP_COLUMNS))
_GIVEN = "{created_at:DateTime}, {rd:UInt16}, {ord:UInt16}, {wd:UInt16}"
# Rows of another model, or of another width than the index's, get no index row: a
# partition holds one model, and a part that holds a vector of another width cannot be
# merged into a part with a graph. A hidden chunk gets none either: the candidate read
# filters nothing after the graph, so it would take a slot a default search then drops.
_OF_MODEL = "embedding_model = {model:String} AND embedding_dim = {dim:UInt16}"
_INDEXABLE = f"{_OF_MODEL} AND hidden = 0"
# Every statement that writes index rows inside ClickHouse picks their chunk rows on
# `loom.chunks` and takes each one's vector from its copy row (`vector_copy.keyed_copy_sql`):
# a chunk stores none of its own once its copy holds it. These are the chunk columns the
# pick reads, and what an index row takes of them. A copy within one (org, namespace)
# also picks the chunks' time and stamps, which its rows copy (`_TAKEN`).
_PICKED = (
    "org, namespace, embedding_model, embedding_dim, source_uri, chunk_idx, doc_version, "
    "agent, user_id, session_id"
)
_PICKED_STAMPED = f"{_PICKED}, created_at, {', '.join(STAMP_COLUMNS)}"
_TAKEN = (
    "k.org, k.namespace, k.embedding_model, k.source_uri, k.chunk_idx, k.doc_version, "
    "k.agent, k.user_id, k.session_id, c.embedding, k.created_at, "
    + ", ".join(f"k.{column}" for column in STAMP_COLUMNS)
)


def _from_copy(
    columns: str, pick: str, addresses: str, *, table: str = "loom.chunk_vectors"
) -> str:
    """The insert into `table`, the index table unless named, of the rows `columns` names
    (`_COPIED`), of the chunks of `{ns:String}` that `pick` selects, their vectors from
    the copy rows at `addresses`."""
    return f"INSERT INTO {table} ({_COPIED}) " + keyed_copy_sql(
        columns, pick, namespace="{ns:String}", addresses=addresses
    )


# The index rows of the chunks `chunks.copy_revision` copies, under the key the copy
# gives them, with the time and the target's stamps it gives the chunks: the two rows
# expire together. One row per key: a key is in a partition once. The copy gives every
# live ingestion of the revision the same version, so a chunk two of them hold (two
# writes of the source that raced, until the overtaken one is retired) is one key: its
# row is the newer ingestion's, the one that stays live where the chunks came from.
def _copy_revision(indexable: str) -> str:
    return _from_copy(
        "k.org, {to_ns:String}, k.embedding_model, k.source_uri, k.chunk_idx, {to_v:UInt64}, "
        f"k.agent, k.user_id, k.session_id, c.embedding, {_GIVEN}",
        f"SELECT {_PICKED} FROM loom.chunks "
        "WHERE org = {org:String} AND source_uri = {uri:String} AND namespace = {ns:String} "
        f"AND {SERVED_SQL} AND {indexable} "
        "ORDER BY chunk_idx, doc_version DESC LIMIT 1 BY chunk_idx",
        "c.source_uri = {uri:String}",
    )


COPY_REVISION = _copy_revision(_INDEXABLE)
# A re-flagged copy (`chunks.copy_revision` with flags): the chunks its flags leave
# visible, whatever the copied rows held.
COPY_REVISION_SHOWN = _copy_revision(f"{_OF_MODEL} AND has({{shown:Array(UInt32)}}, chunk_idx)")

# The index rows of the chunks `chunks.copy_revisions` copies, as `COPY_REVISION` gives
# one document's: one row per (address, chunk), the newest ingestion's.
COPY_REVISIONS = _from_copy(
    "k.org, k.namespace, k.embedding_model, k.source_uri, k.chunk_idx, "
    "{to_vs:Array(UInt64)}[indexOf({uris:Array(String)}, k.source_uri)], "
    f"k.agent, k.user_id, k.session_id, c.embedding, {_GIVEN}",
    f"SELECT {_PICKED} FROM loom.chunks WHERE org = {{org:String}} AND namespace = {{ns:String}} "
    f"AND {MOVED_SQL} AND {_INDEXABLE} "
    "ORDER BY source_uri, chunk_idx, doc_version DESC LIMIT 1 BY source_uri, chunk_idx",
    "c.source_uri IN {uris:Array(String)}",
)


def _fill_versions(expiring: bool) -> str:
    """The index rows of a document's ingestions that hold none yet: a version retired
    before its namespace took the method has no row, and one written under it kept its
    row when it was retired. A chunk an erasure stamped is not copied, and with
    `expiring` neither is one past its expiry, whose row would expire on arrival."""
    unexpired = f" AND {UNEXPIRED_SQL}" if expiring else ""
    return _from_copy(
        _TAKEN,
        f"SELECT {_PICKED_STAMPED} FROM loom.chunks "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String} "
        "AND doc_version IN {vs:Array(UInt64)} AND doc_superseded_at IS NULL "
        f"AND {_INDEXABLE}{unexpired} AND (chunk_idx, doc_version) NOT IN ("
        "SELECT chunk_idx, doc_version FROM loom.chunk_vectors "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND embedding_model = {model:String} AND source_uri = {uri:String}) "
        "LIMIT 1 BY chunk_idx, doc_version",
        "c.source_uri = {uri:String}",
    )


FILL_VERSIONS = _fill_versions(False)
FILL_VERSIONS_UNEXPIRED = _fill_versions(True)

# --- The index build (`server/core/vectors/index/build.py`) ---
#
# It issues three kinds of statement on `loom.chunk_vectors`: the catch-up's `INSERT`,
# the `REPLACE PARTITION` that moves the staging table's parts in, and the erasure
# step's `DROP PARTITION ID`. On the staging table it adds `MATERIALIZE INDEX`. The swap
# and the mutation are core's (`server/core/vectors/index/staging.py`). No statement
# removes a row one by one, only a TTL merge of expired rows does, and no statement asks
# for a merge.

_INDEX = DOCUMENT_INDEX.index_table
_STAGING = DOCUMENT_INDEX.staging_table
_OF_INDEX = "org = {org:String} AND namespace = {ns:String} AND embedding_model = {model:String}"
_KEY = "source_uri, chunk_idx, doc_version"
_LIVE = live_chunk_sql(namespace="ns", model="model")
_RANGE = "source_uri > {after:String} AND source_uri <= {upto:String}"
# Where a batch that starts after `after` ends: the address of the last of the next
# `n` chunk rows, and how many there were.
BATCH_END = (
    "SELECT max(source_uri) AS upto, count() AS n FROM (SELECT source_uri FROM loom.chunks "
    f"WHERE {_OF_INDEX} AND source_uri > {{after:String}} ORDER BY source_uri LIMIT {{n:UInt32}})"
)


def _missing_rows(table: str, expiring: bool) -> str:
    """The live chunks of a range of addresses that hold no row in `table`: live chunks
    only, of the index's model and width only, and with `expiring` only those not past
    their expiry, whose row would expire on arrival. One row per key: a key is in a
    partition once."""
    unexpired = f" AND {UNEXPIRED_SQL}" if expiring else ""
    return (
        f"FROM loom.chunks WHERE org = {{org:String}} AND namespace = {{ns:String}} "
        f"AND {_INDEXABLE} AND {_LIVE} AND {_RANGE}{unexpired} AND ({_KEY}) NOT IN ("
        f"SELECT {_KEY} FROM {table} WHERE {_OF_INDEX} AND {_RANGE}) LIMIT 1 BY {_KEY}"
    )


def _fill(table: str, expiring: bool) -> str:
    """The fill: the rows of at most `rows` of those chunks, copied into `table` inside
    ClickHouse with their time and stamps. The limit bounds one statement by rows,
    whatever a single address holds. Run again, it copies the next rows, and nothing
    once the range lacks none. The copy is read at the range's addresses, which its
    `source_bloom` index prunes by in a clustered copy too."""
    return _from_copy(
        _TAKEN,
        f"SELECT {_PICKED_STAMPED} {_missing_rows(table, expiring)} LIMIT {{rows:UInt32}}",
        f"c.source_uri IN (SELECT source_uri FROM loom.chunks WHERE {_OF_INDEX} AND {_RANGE})",
        table=table,
    )


def _missing(table: str, expiring: bool) -> str:
    return f"SELECT count() AS n FROM (SELECT {_KEY} {_missing_rows(table, expiring)})"


MISSING = _missing(_INDEX, False)
FILL = _fill(_INDEX, False)
MISSING_STAGING = _missing(_STAGING, False)
FILL_STAGING = _fill(_STAGING, False)
# The fill statement stops at `FILL_SECONDS`, before the drop's wait from its start ends.
FILL_SETTINGS: dict[str, Any] = {**INDEX_INSERT_SETTINGS, "max_execution_time": FILL_SECONDS}


def _counts(span: str, expiring: bool) -> str:
    """The index rows of a range of addresses, their distinct keys, their dead rows:
    those whose chunk is no longer live (retired, deleted or moved out), and with
    `expiring` the rows `{grace}` seconds past their expiry, the time a TTL merge may
    take to remove them, which are never dead (`COUNT_NAMES`)."""
    dead = (
        f"({_KEY}) NOT IN (SELECT {_KEY} FROM loom.chunks WHERE {_OF_INDEX} AND {_LIVE} AND {span})"
    )
    return (
        f"SELECT count() AS n, uniqExact({_KEY}) AS keys, {count_columns(dead, expiring)} "
        f"FROM loom.chunk_vectors WHERE {_OF_INDEX} AND {span}"
    )


# A walk counts the index one batch of addresses at a time, so no statement reads the
# whole partition. A key names its address, so the ranges' sums are the index's. Past
# the last address that holds a chunk the range has no end: the rows of documents whose
# chunks are gone lie there too. By whether the range has an end and whether the
# namespace's rows expire.
_COUNTS: Final = {
    (tail, expiring): _counts("source_uri > {after:String}" if tail else _RANGE, expiring)
    for tail in (False, True)
    for expiring in (False, True)
}
COUNTS, COUNTS_TAIL = _COUNTS[False, False], _COUNTS[True, False]
COUNTS_SETTINGS: dict[str, Any] = {"max_execution_time": FILL_TIME_LIMIT_SECONDS}


def _partition_ids(table: str) -> str:
    return (
        f"SELECT DISTINCT _partition_id AS partition_id FROM {table} "
        f"WHERE {_OF_INDEX} ORDER BY partition_id"
    )


PARTITION_IDS = _partition_ids(_INDEX)
PARTITION_IDS_STAGING = _partition_ids(_STAGING)
# The active parts of those partitions on the replica that answers. `estimate` is the
# rows a candidate read fetches at full precision: `graph_rows` at most from a part
# that holds a graph, and every row of a part that holds none, which is scanned.
# `part_rows` is each part's rows, which the graphs' loaded bytes are modelled from.
PARTS = (
    "SELECT count() AS parts, sum(rows) AS n, sum(if(secondary_indices_uncompressed_bytes > 0, "
    "least(rows, {graph_rows:UInt32}), rows)) AS estimate, groupArray(rows) AS part_rows, "
    "sum(bytes_on_disk) AS disk_bytes FROM system.parts "
    "WHERE database = currentDatabase() AND table = {table:String} AND active "
    "AND partition_id IN {ids:Array(String)}"
)
# The namespace's live visible chunk rows of the serving model: what an index of it
# would hold. In a namespace whose rows expire, those not past their expiry.
LIVE_CHUNKS = f"SELECT count() AS n FROM loom.chunks WHERE {_OF_INDEX} AND {_LIVE} AND hidden = 0"
LIVE_UNEXPIRED_CHUNKS = f"{LIVE_CHUNKS} AND {UNEXPIRED_SQL}"
# Its chunk rows of the model written in the last 7 days, live or not: each counted as
# superseding an older version, the write rate a dry run weighs a graph's dead rows by.
WRITTEN_7D = (
    f"SELECT count() AS n FROM loom.chunks WHERE {_OF_INDEX} "
    "AND created_at >= now() - INTERVAL 7 DAY"
)


def _sample(table: str) -> str:
    return f"SELECT {_KEY} FROM {table} WHERE {_OF_INDEX}"


# The key of one stored vector of the index or of its staging table, and of a spread of
# the staging table's, which the recall check scores the graphs on.
SAMPLE_ONE = f"{_sample(_INDEX)} LIMIT 1"
SAMPLE_ONE_STAGING = f"{_sample(_STAGING)} LIMIT 1"
SAMPLE_STAGING = f"{_sample(_STAGING)} ORDER BY cityHash64({_KEY}), {_KEY} LIMIT {{n:UInt32}}"
# How many of the keys a recall check kept the staging table holds, as the replica
# that answers reads it: a kept key names a stored vector only while its row is there.
HELD_KEYS_STAGING = (
    f"SELECT uniqExact({_KEY}) AS n FROM {_STAGING} WHERE {_OF_INDEX} "
    f"AND ({_KEY}) IN {{keys:Array(Tuple(String, UInt32, UInt64))}}"
)
# The candidates of a vector search through the index. Its `WHERE` holds partition-key
# columns only, so ClickHouse filters nothing after the graph and cannot return a
# short page for a reason the caller cannot see. The distance is exact: the graph's
# candidates are rescored from the table's own full-precision column. A retired
# version is flagged, not filtered. The settings travel beside the text: ClickHouse
# 26.4 refuses a bound parameter in a `SETTINGS` clause.
_REFERENCE = "{q:Array(Float32)}"


def _candidates(table: str) -> str:
    return (
        "SELECT namespace, source_uri, chunk_idx, doc_version, "
        f"cosineDistance(embedding, {_REFERENCE}) AS distance, "
        "(org, namespace, embedding_model, source_uri, doc_version) IN ("
        "SELECT org, namespace, embedding_model, source_uri, doc_version "
        "FROM loom.chunk_supersessions "
        "WHERE org = {org:String} AND namespace IN {idx:Array(String)}) AS retired "
        f"FROM {table} WHERE org = {{org:String}} AND namespace IN {{idx:Array(String)}} "
        "AND embedding_model = {model:String} ORDER BY distance ASC LIMIT {c:UInt32}"
    )


CANDIDATES = _candidates(_INDEX)
# How many chunk rows of one namespace a search's filters keep, of the model, with a
# vector and not hidden, every version counted as the index keeps a retired one's row:
# over the rows the build counted, the share that decides whether its graph serves the
# filtered read. The filters follow `AND`; a count stopped at its time limit undercounts,
# which never sends a read to the graph that should scan.
FILTER_MATCHES = (
    "SELECT count() AS n FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String} "
    "AND embedding_model = {model:String} AND embedding_dim > 0 AND hidden = 0 AND "
)
# The build's own reads search for a vector the index stores, named by its key. The
# statement takes the vector itself, as a scalar subquery ClickHouse evaluates before
# it reads the graph, so no vector passes through the process. The subquery is an
# aggregate, so it has a value on a table that holds no such row and ClickHouse can
# analyze the statement there: an empty vector. A key that left the index since it was
# sampled therefore fails the statement at the first row it compares: a stored vector
# and an empty one differ in size.
_OF_KEY = "({of_uri:String}, {of_idx:UInt32}, {of_v:UInt64})"


def _stored_vector(table: str) -> str:
    return (
        f"(SELECT any(CAST(embedding AS Array(Float32))) FROM {table} "
        f"WHERE {_OF_INDEX} AND ({_KEY}) = {_OF_KEY})"
    )


def _candidates_of_stored(table: str) -> str:
    """The candidate statement on `table` with its stored vector as the reference."""
    return f"WITH {_stored_vector(table)} AS q {_candidates(table).replace(_REFERENCE, 'q')}"


CANDIDATES_OF_STORED = _candidates_of_stored(_INDEX)
# What each replica runs of the build's warm-up read (`warm`): that candidate read,
# which loads the namespace's graphs into the replica's cache.
WARM_EACH = warm_replicas.each_warmed(CANDIDATES_OF_STORED)


# What a reader keeps of those candidates: the nearest `k` keys, each once and with its
# distance, without the retired versions and without the chunk the vector came from.
# The candidate statement is the subquery: ClickHouse reads the graph for the inner
# `LIMIT` and filters the rows it returned, so a retired row still takes one of the
# candidates. Chunks at one distance (one text under many addresses) order by key, as
# the exact scan orders them. That orders the candidates the graph returned: of more
# such chunks than candidates it returns some, and the scan names others, so the recall
# check compares the distances as well (`neighbours_found`). The recall check reads the
# staging table's graphs.
_CANDIDATES_STAGED = _candidates_of_stored(_STAGING)
NEAREST_KEYS_STAGING = (
    f"SELECT {_KEY}, distance FROM ({_CANDIDATES_STAGED}) WHERE NOT retired "
    f"AND ({_KEY}) != {_OF_KEY} "
    f"ORDER BY distance ASC, {_KEY} LIMIT 1 BY {_KEY} LIMIT {{k:UInt32}}"
)
# The nearest live chunks of that vector by the exact scan of the namespace's coded copy,
# without codes, each with its distance, the chunk the vector came from left out: what
# the recall check compares with. One row per key, its nearest: the copy can hold a key
# in two rows, and the index holds it once. Only the chunks the staging table holds a
# row of: rows written after the fill reach the index by the catch-up after the swap,
# and no graph of the staging table can return them. Each probe builds that key set
# again: it reads the keys alone, a small part of what the exact scan reads.
EXACT_NEIGHBOURS_STAGING = (
    f"SELECT {_KEY}, cosineDistance(embedding, {_stored_vector(_STAGING)}) AS distance "
    f"FROM {COPY_TABLE} WHERE {_OF_INDEX} AND hidden = 0 "
    f"AND {live_copy_sql(namespace='ns', model='model')} AND ({_KEY}) != {_OF_KEY} "
    f"AND ({_KEY}) IN (SELECT {_KEY} FROM {_STAGING} WHERE {_OF_INDEX}) "
    f"ORDER BY distance ASC, {_KEY} LIMIT 1 BY {_KEY} LIMIT {{k:UInt32}}"
)
# The candidate read of a stored vector of the staging table, counted on the replica
# that runs it: it loads the graphs of the namespace's staging parts there, which the
# build measures the cache's growth by.
LOAD_PROBE_STAGING = f"SELECT hostName() AS replica, count() AS n FROM ({_CANDIDATES_STAGED})"

# The build's statements that read or fill the index table, and those of its staging
# table, and the same in a namespace whose rows expire: a walk's read of missing rows
# and its fill leave out the chunks past their expiry (`_reads`).
_INDEX_READS: Final = staging.BuildReads(_INDEX, MISSING, FILL, PARTITION_IDS, SAMPLE_ONE)
_STAGING_READS: Final = staging.BuildReads(
    _STAGING, MISSING_STAGING, FILL_STAGING, PARTITION_IDS_STAGING, SAMPLE_ONE_STAGING
)
_WALK_READS: Final = staging.WalkReads(
    {False: _INDEX_READS, True: _STAGING_READS},
    {
        staged: reads._replace(missing=_missing(reads.table, True), fill=_fill(reads.table, True))
        for staged, reads in ((False, _INDEX_READS), (True, _STAGING_READS))
    },
)


def _reads(staged: bool, days: int = 0) -> staging.BuildReads:
    """The build's statements on the staging table with `staged`, else the index table's,
    in a namespace whose rows expire `days` after their `created_at` (0: never)."""
    return _WALK_READS.of(staged, days)


# The namespaces that hold a row of the index table, read from the table's partition
# metadata, and each with whether it holds a `method` row.
INDEXED = "SELECT org, namespace FROM loom.chunk_vectors GROUP BY org, namespace"
INDEXED_NAMED = (
    "SELECT org, namespace, (org, namespace) IN (SELECT org, namespace FROM "
    f"loom.chunk_vector_state FINAL WHERE slot = '{METHOD}') AS named FROM ({INDEXED}) "
    "ORDER BY org, namespace"
)


async def insert_index_rows(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """The index rows of a chunk batch."""
    if not rows:
        return
    await (ch or _default_client()).insert(
        "loom.chunk_vectors", rows, settings=INDEX_INSERT_SETTINGS
    )


async def copy_revision_rows(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    revision: int,
    upto_version: int,
    to_namespace: str,
    to_version: int,
    model: str,
    dim: int,
    stamp: tuple[int, int, int],
    created_at: datetime,
    shown: Sequence[int] | None = None,
    ch: _CHClient | None = None,
) -> None:
    """The index rows of the chunks `chunks.copy_revision` copies into `to_namespace` at
    `to_version`, inside ClickHouse: no vector passes through the process. They take
    the target's retention `stamp` and the copies' `created_at`. `shown`: the chunks a
    re-flagged copy leaves visible, in place of the copied rows' own flag."""
    flagged = {} if shown is None else {"shown": list(shown)}
    await (ch or _default_client()).execute(
        COPY_REVISION if shown is None else COPY_REVISION_SHOWN,
        params=flagged
        | _given(stamp, created_at)
        | {
            "org": org,
            "ns": namespace,
            "uri": source_uri,
            "rev": revision,
            "v": upto_version,
            "to_ns": to_namespace,
            "to_v": to_version,
            "model": model,
            "dim": dim,
        },
        settings=INDEX_INSERT_SETTINGS,
    )


async def copy_revisions_rows(
    org: str,
    namespace: str,
    moves: Sequence[RevisionMove],
    *,
    model: str,
    dim: int,
    stamp: tuple[int, int, int],
    created_at: datetime,
    ch: _CHClient | None = None,
) -> None:
    """The index rows of the chunks `chunks.copy_revisions` copies, inside ClickHouse: one
    statement for every list of moves one set of parameters carries. They take the
    namespace's retention `stamp` and the copies' `created_at`."""
    client = ch or _default_client()
    scope = _given(stamp, created_at) | {"org": org, "ns": namespace, "model": model, "dim": dim}
    for part in moves_parts(moves):
        await client.execute(
            COPY_REVISIONS, params=moves_params(part) | scope, settings=INDEX_INSERT_SETTINGS
        )


def _given(stamp: tuple[int, int, int], created_at: datetime) -> dict[str, Any]:
    """The parameters of the time and stamps a revision copy gives its rows (`_GIVEN`)."""
    return {"created_at": created_at, "rd": stamp[0], "ord": stamp[1], "wd": stamp[2]}


async def fill_versions(
    org: str,
    namespace: str,
    source_uri: str,
    versions: Sequence[int],
    *,
    model: str,
    dim: int,
    days: int = 0,
    ch: _CHClient | None = None,
) -> None:
    """The index rows of these ingestions of a document that hold none yet, inside
    ClickHouse; in a namespace whose rows expire `days` after their `created_at`, of
    the chunks not past it. Run again, it inserts nothing."""
    if not versions:
        return
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "uri": source_uri,
        "vs": list(versions),
        "model": model,
        "dim": dim,
        **expiry_params(days),
    }
    await (ch or _default_client()).execute(
        FILL_VERSIONS_UNEXPIRED if days else FILL_VERSIONS,
        params=params,
        settings=INDEX_INSERT_SETTINGS,
    )


async def batch_end(
    org: str, namespace: str, *, model: str, after: str, rows: int, ch: _CHClient | None = None
) -> tuple[str, bool]:
    """The address a batch of about `rows` chunk rows after `after` ends at, and whether
    it is the namespace's last. ('', True) when no chunk follows `after`."""
    row = await (ch or _default_client()).query_one(
        BATCH_END, {"org": org, "ns": namespace, "model": model, "after": after, "n": rows}
    )
    n = int((row or {}).get("n") or 0)
    return (str(row["upto"]) if row and n else "", n < rows)


def _range_params(
    org: str, namespace: str, model: str, dim: int, after: str, upto: str, days: int
) -> dict[str, Any]:
    return {
        "org": org,
        "ns": namespace,
        "model": model,
        "dim": dim,
        "after": after,
        "upto": upto,
        **expiry_params(days),
    }


async def missing(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    after: str,
    upto: str,
    staged: bool = False,
    days: int = 0,
    ch: _CHClient | None = None,
) -> int:
    """The live chunks of a range of addresses that hold no index row, or no row of the
    staging table with `staged`; in a namespace whose rows expire `days` after their
    `created_at`, those not past it."""
    row = await (ch or _default_client()).query_one(
        _reads(staged, days).missing,
        _range_params(org, namespace, model, dim, after, upto, days),
    )
    return int((row or {}).get("n") or 0)


async def fill(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    after: str,
    upto: str,
    rows: int,
    staged: bool = False,
    days: int = 0,
    ch: _CHClient | None = None,
) -> None:
    """Copy the index rows of at most `rows` of those chunks into the index table, or
    the staging table with `staged`, inside ClickHouse: no vector passes through the
    process, and the part is written without its graph. The statement runs at the
    `background` traffic class's priority, below every read a request makes."""
    params = _range_params(org, namespace, model, dim, after, upto, days)
    with statement_timeout(FILL_SECONDS):
        await (ch or _default_client()).execute(
            _reads(staged, days).fill,
            params={**params, "rows": rows},
            settings={**traffic_class_settings("background"), **FILL_SETTINGS},
        )


async def counts(
    org: str,
    namespace: str,
    *,
    model: str,
    after: str,
    upto: str | None,
    days: int = 0,
    grace_s: int = 0,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """The index rows of the addresses after `after` up to `upto`, or of every address
    after `after` for None: how many (`n`), their distinct keys (`keys`), the dead rows
    among them (`dead`) and, in a namespace whose rows expire `days` after their
    `created_at`, those past it by `grace_s` too (`expired`)."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "model": model,
        "after": after,
        **expiry_params(days, grace_s),
    }
    if upto is not None:
        params["upto"] = upto
    with statement_timeout(FILL_TIME_LIMIT_SECONDS):
        rows = await (ch or _default_client()).query_all(
            _COUNTS[upto is None, days > 0], params=params, settings=COUNTS_SETTINGS
        )
    return {name: int(rows[0][name]) for name in COUNT_NAMES}


async def partition_ids(
    org: str, namespace: str, *, model: str, staged: bool = False, ch: _CHClient | None = None
) -> list[str]:
    """The ids of the namespace's partitions of `model` in the index table, or the
    staging table with `staged`, read under the namespace's own predicate."""
    reads = _reads(staged)
    rows = await (ch or _default_client()).query_all(
        reads.partition_ids, params={"org": org, "ns": namespace, "model": model}
    )
    return staging.checked_ids(reads.table, (str(row["partition_id"]) for row in rows))


async def parts(
    org: str, namespace: str, *, model: str, ch: _CHClient | None = None
) -> dict[str, Any]:
    """The index's active parts on the replica that answers: how many (`parts`), their
    rows (`n`), the rescoring estimate (`estimate`), their bytes on disk (`disk_bytes`),
    each part's rows (`part_rows`) and the namespace's partitions (`partitions`). The
    partition ids are read under the namespace's own predicate and checked to be
    hexadecimal before they name a partition."""
    ch = ch or _default_client()
    ids = await partition_ids(org, namespace, model=model, ch=ch)
    names = ("parts", "n", "estimate", "disk_bytes")
    if not ids:
        return {**dict.fromkeys(names, 0), "part_rows": [], "partitions": 0}
    row = await ch.query_one(
        PARTS,
        {"table": DOCUMENT_INDEX.index_name, "ids": ids, "graph_rows": RESCORED_ROWS_PER_GRAPH},
    )
    if row is None:
        raise ValueError("system.parts returned no row for loom.chunk_vectors")
    return {
        **{name: int(row[name] or 0) for name in names},
        "part_rows": [int(n) for n in row["part_rows"] or ()],
        "partitions": len(ids),
    }


async def staged_rows(org: str, namespace: str, *, model: str, ch: _CHClient | None = None) -> int:
    """The namespace's rows of `model` in the staging table, from its active parts on the
    replica that answers: what a build has copied there."""
    ch = ch or _default_client()
    ids = await partition_ids(org, namespace, model=model, staged=True, ch=ch)
    return int((await staging.parts(DOCUMENT_INDEX, ids, ch=ch))["n"])


async def live_chunks(
    org: str, namespace: str, *, model: str, days: int = 0, ch: _CHClient | None = None
) -> int:
    """The namespace's live chunk rows of `model`; in a namespace whose rows expire `days`
    after their `created_at`, those not past it."""
    params = {"org": org, "ns": namespace, "model": model, **expiry_params(days)}
    row = await (ch or _default_client()).query_one(
        LIVE_UNEXPIRED_CHUNKS if days else LIVE_CHUNKS, params
    )
    return int((row or {}).get("n") or 0)


async def written_7d(org: str, namespace: str, *, model: str, ch: _CHClient | None = None) -> int:
    """The namespace's chunk rows of `model` written in the last 7 days."""
    row = await (ch or _default_client()).query_one(
        WRITTEN_7D, {"org": org, "ns": namespace, "model": model}
    )
    return int((row or {}).get("n") or 0)


async def stored_key(
    org: str, namespace: str, *, model: str, staged: bool = False, ch: _CHClient | None = None
) -> tuple[str, int, int] | None:
    """The key of one stored vector of the index, or of the staging table with
    `staged`; None when it holds none."""
    row = await (ch or _default_client()).query_one(
        _reads(staged).sample_one, {"org": org, "ns": namespace, "model": model}
    )
    return _key(row) if row else None


async def staging_sample(
    org: str, namespace: str, *, model: str, vectors: int, ch: _CHClient | None = None
) -> list[tuple[str, int, int]]:
    """The keys of up to `vectors` stored vectors of the staging table, spread by the
    hash of the key."""
    rows = await (ch or _default_client()).query_all(
        SAMPLE_STAGING, params={"org": org, "ns": namespace, "model": model, "n": vectors}
    )
    return [_key(r) for r in rows]


async def staging_held_keys(
    org: str,
    namespace: str,
    *,
    model: str,
    keys: Sequence[tuple[str, int, int]],
    ch: _CHClient | None = None,
) -> int:
    """How many of `keys` the staging table holds."""
    row = await (ch or _default_client()).query_one(
        HELD_KEYS_STAGING, {"org": org, "ns": namespace, "model": model, "keys": list(keys)}
    )
    return int((row or {}).get("n") or 0)


def _key(row: dict[str, Any]) -> tuple[str, int, int]:
    return str(row["source_uri"]), int(row["chunk_idx"]), int(row["doc_version"])


def _distances(rows: list[dict[str, Any]]) -> dict[tuple[str, int, int], float]:
    """Each row's key with its distance, in the rows' order. The statement returns a
    key once."""
    return {_key(r): float(r["distance"]) for r in rows}


def _stored_params(
    org: str, namespace: str, model: str, of: tuple[str, int, int], count: int
) -> dict[str, Any]:
    """The parameters of a candidate read whose reference is the stored vector `of`."""
    return {
        "org": org,
        "ns": namespace,
        "idx": [namespace],
        "model": model,
        "of_uri": of[0],
        "of_idx": of[1],
        "of_v": of[2],
        "c": count,
    }


async def candidates(
    org: str,
    namespaces: Sequence[str],
    *,
    model: str,
    vector: Sequence[float],
    count: int,
    candidate_list: int,
    seconds: float,
    ch: _SearchReader | None = None,
) -> list[dict[str, Any]]:
    """The `count` index rows of the namespaces nearest to `vector`, nearest first, each
    with its exact distance and whether its version is retired: a search's read
    through the index. The read has `seconds` in ClickHouse, which throws past them, and
    `SEARCH_READ_MARGIN_SECONDS` more in this process."""
    with statement_timeout(seconds + SEARCH_READ_MARGIN_SECONDS):
        return await (ch or _default_client()).query_all(
            CANDIDATES,
            params={
                "org": org,
                "idx": list(namespaces),
                "model": model,
                "q": list(vector),
                "c": count,
            },
            settings=graph_read_settings(count, candidate_list, seconds),
        )


async def filter_matches(
    org: str,
    namespace: str,
    *,
    model: str,
    filters: Sequence[str],
    params: dict[str, Any],
    ch: _SearchReader | None = None,
) -> int:
    """How many chunk rows of the namespace the request's `filters` keep, with their
    `params`, as far as the count got in `FILTER_COUNT_SECONDS`. The statement binds the
    names its rows are read in as `nss` too, which a facet term reads
    (`docset.facet_sql`)."""
    stop = {"max_execution_time": FILTER_COUNT_SECONDS, "timeout_overflow_mode": "break"}
    with statement_timeout(1):
        rows = await (ch or _default_client()).query_all(
            FILTER_MATCHES + " AND ".join(filters),
            params={**params, "org": org, "ns": namespace, "nss": [namespace], "model": model},
            settings=stop | text_index_settings(list(filters)).get("settings", {}),
        )
    return int(rows[0]["n"]) if rows else 0


async def warm(
    org: str,
    namespace: str,
    *,
    model: str,
    of: tuple[str, int, int],
    count: int,
    candidate_list: int,
    seconds: int,
    ch: _CHClient | None = None,
) -> dict[str, float]:
    """Load the namespace's graphs on every replica with the candidate read of the stored
    vector of the key `of`; each replica that returned candidates, with its clock's time
    then. A replica that does not answer is left out (`skip_unavailable_shards`). The
    read has `seconds`, in ClickHouse and in this process."""
    with statement_timeout(seconds):
        return await warm_replicas.warm_up(
            ch or _default_client(),
            WARM_EACH,
            _stored_params(org, namespace, model, of, count),
            read_settings=graph_read_settings(count, candidate_list, seconds),
        )


async def staging_load_probe(
    org: str,
    namespace: str,
    *,
    model: str,
    of: tuple[str, int, int],
    count: int,
    candidate_list: int,
    seconds: int,
    ch: _CHClient | None = None,
) -> str:
    """Load the graphs of the namespace's staging parts with the candidate read of the
    stored vector of the key `of`; the replica that ran it. The read has `seconds`."""
    with statement_timeout(seconds):
        rows = await (ch or _default_client()).query_all(
            LOAD_PROBE_STAGING,
            params=_stored_params(org, namespace, model, of, count),
            settings=graph_read_settings(count, candidate_list, seconds),
        )
    return str(rows[0]["replica"]) if rows else ""


async def staging_nearest_keys(
    org: str,
    namespace: str,
    *,
    model: str,
    of: tuple[str, int, int],
    count: int,
    candidate_list: int,
    seconds: int,
    keys: int,
    ch: _CHClient | None = None,
) -> dict[tuple[str, int, int], float]:
    """The nearest `keys` keys among the `count` candidates of the stored vector of the
    key `of` in the namespace's staging table, each once with its distance and nearest
    first, without the retired versions and without the chunk `of`."""
    with statement_timeout(seconds):
        rows = await (ch or _default_client()).query_all(
            NEAREST_KEYS_STAGING,
            params={**_stored_params(org, namespace, model, of, count), "k": keys},
            settings=graph_read_settings(count, candidate_list, seconds),
        )
    return _distances(rows)


async def staging_exact_neighbours(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    of: tuple[str, int, int],
    count: int,
    ch: _CHClient | None = None,
) -> dict[tuple[str, int, int], float]:
    """The keys of the `count` live chunks the staging table holds nearest to its stored
    vector of the key `of`, by the exact scan of their copy rows, each with its distance
    and nearest first, without the chunk `of`."""
    rows = await (ch or _default_client()).query_all(
        EXACT_NEIGHBOURS_STAGING,
        params={
            "org": org,
            "ns": namespace,
            "model": model,
            "dim": dim,
            "of_uri": of[0],
            "of_idx": of[1],
            "of_v": of[2],
            "k": count,
        },
    )
    return _distances(rows)


async def indexed(*, ch: _CHClient | None = None) -> dict[tuple[str, str], bool]:
    """Every (org, namespace) that holds a row of the index table, in order, and whether
    it holds a `method` row. Under the Postgres authority the partitions are read first,
    then the method rows: a method written before the second read is found, as one
    written before the joined statement is. A name Postgres cannot store holds no
    method row there."""
    client = ch or _default_client()
    if not pg.enabled():
        rows = await client.query_all(INDEXED_NAMED)
        return {(str(r["org"]), str(r["namespace"])): bool(r["named"]) for r in rows}
    rows = await client.query_all(INDEXED)
    methods, _now_ms = await pg_state.read_slots((METHOD,))
    held = {(r["org"], r["namespace"]) for r in methods}
    keys = sorted((str(r["org"]), str(r["namespace"])) for r in rows)
    return {key: key in held for key in keys}


# --- The upgrade (`server/knowledge/app/vector_index_upgrade.py`) ---

# When the migration ledger first recorded the staging table's migration, in epoch
# seconds; NULL until it is applied. A namespace with a chunk written before it is one
# from before the staging build.
STAGING_APPLIED_AT: Final = (
    "SELECT toUnixTimestamp(minOrNull(applied_at)) AS at FROM loom._migrations "
    f"WHERE startsWith(filename, '{DOCUMENT_INDEX.staging_migration:03d}_')"
)
# The orgs that hold a chunk, but those listed: the primary key skips the granules of
# the orgs listed.
UNLISTED_ORGS: Final = (
    "SELECT DISTINCT org FROM loom.chunks WHERE org NOT IN {listed:Array(String)} ORDER BY org"
)
# The org's namespaces with a chunk written before `cutoff` (epoch seconds), through the
# partitions of the months before it alone. Mirrors, code stores and derived shadows are
# none of them: no method is set for one.
NAMESPACES_BEFORE: Final = (
    "SELECT DISTINCT namespace FROM loom.chunks "
    "WHERE org = {org:String} AND created_at < toDateTime({cutoff:UInt32}) "
    f"AND {not_reserved_sql()} ORDER BY namespace"
)
# The listed namespaces that hold at least `min` live chunks of the model, each with
# that count as `LIVE_CHUNKS` counts one namespace's, and how many of them there are.
NAMESPACES_PAST: Final = (
    "SELECT namespace, count() AS live FROM loom.chunks "
    "WHERE org = {org:String} AND namespace IN {ns:Array(String)} "
    "AND embedding_model = {model:String} "
    f"AND {live_chunk_sql(namespaces='ns', model='model')} AND hidden = 0 "
    "GROUP BY namespace HAVING count() >= {min:UInt64}"
)
COUNT_PAST: Final = f"SELECT count() AS n FROM ({NAMESPACES_PAST})"


async def staging_applied_at(*, ch: _CHClient | None = None) -> int | None:
    """When the migration ledger first recorded the staging table's migration, in epoch
    seconds; None until it is applied."""
    row = await (ch or _default_client()).query_one(STAGING_APPLIED_AT)
    at = (row or {}).get("at")
    return None if at is None else int(at)


async def unlisted_orgs(listed: Sequence[str], *, ch: _CHClient | None = None) -> list[str]:
    """The orgs that hold a chunk, but those `listed`."""
    rows = await (ch or _default_client()).query_all(UNLISTED_ORGS, {"listed": list(listed)})
    return [str(r["org"]) for r in rows]


async def namespaces_before(org: str, cutoff: int, *, ch: _CHClient | None = None) -> list[str]:
    """The org's namespaces, but mirrors, code stores and derived shadows, with a chunk
    written before `cutoff` (epoch seconds)."""
    rows = await (ch or _default_client()).query_all(
        NAMESPACES_BEFORE, {"org": org, "cutoff": cutoff}
    )
    return [str(r["namespace"]) for r in rows]


async def namespaces_past(
    org: str, namespaces: Sequence[str], *, model: str, rows: int, ch: _CHClient | None = None
) -> dict[str, int]:
    """Those of `namespaces` that hold at least `rows` live chunks of `model`, in order,
    each with its live chunks."""
    if not namespaces:
        return {}
    found = await (ch or _default_client()).query_all(
        NAMESPACES_PAST, {"org": org, "ns": list(namespaces), "model": model, "min": rows}
    )
    return dict(sorted((str(r["namespace"]), int(r["live"])) for r in found))


async def count_past(
    org: str, namespaces: Sequence[str], *, model: str, rows: int, ch: _CHClient | None = None
) -> int:
    """How many of `namespaces` hold at least `rows` live chunks of `model`."""
    if not namespaces:
        return 0
    row = await (ch or _default_client()).query_one(
        COUNT_PAST, {"org": org, "ns": list(namespaces), "model": model, "min": rows}
    )
    return int((row or {}).get("n") or 0)


# --- The discovery (`server/knowledge/app/vector_index_discovery.py`) ---

# The org's namespaces, but mirrors, code stores and derived shadows, that hold at least
# `min` chunk rows of the model, superseded and hidden ones counted too: a superset of
# those the discovery's live count (`NAMESPACES_PAST`) then finds. It groups along the
# table's sort key, `(org, namespace, embedding_model, ...)`.
NAMESPACE_SIZES: Final = (
    "SELECT namespace, count() AS n FROM loom.chunks "
    "WHERE org = {org:String} AND embedding_model = {model:String} "
    f"AND {not_reserved_sql()} GROUP BY namespace HAVING n >= {{min:UInt64}} ORDER BY namespace"
)
# The time limit of that read. The discovery begins no org's turn past its budget, so the
# count of a pass's last turn may run this long past it (`build.BEFORE_BUILD_SECONDS`).
# not a setting: it bounds one org's hourly read, which a later pass reads again
NAMESPACE_SIZES_SECONDS: Final = 30
NAMESPACE_SIZES_SETTINGS: dict[str, Any] = {
    "max_execution_time": NAMESPACE_SIZES_SECONDS,
    "optimize_aggregation_in_order": 1,
}


async def namespace_sizes(
    org: str, *, model: str, rows: int, ch: _CHClient | None = None
) -> list[str]:
    """The org's namespaces, but mirrors, code stores and derived shadows, with at least
    `rows` chunk rows of `model`, live or not, in order."""
    with statement_timeout(NAMESPACE_SIZES_SECONDS):
        found = await (ch or _default_client()).query_all(
            NAMESPACE_SIZES,
            {"org": org, "model": model, "min": rows},
            settings=NAMESPACE_SIZES_SETTINGS,
        )
    return [str(r["namespace"]) for r in found]
