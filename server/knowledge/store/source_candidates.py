"""Metadata discovery streams; content is fetched only at admitted chunk keys."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from contextlib import aclosing, asynccontextmanager
from datetime import datetime
from typing import Any, Literal, Protocol

from server.core import bm25, label_scope
from server.core.background import bounded_gather
from server.core.ch import CHClient, get_client, set_query_tag
from server.knowledge.domain.assigned_source import counted_columns
from server.knowledge.domain.docset import HOLDS_NEEDLE
from server.knowledge.domain.live_chunks import live_chunk_sql
from server.knowledge.domain.vector_index import CANDIDATE_SPARE_KEYS
from server.knowledge.store import lexical

# `recent` is the lexical leg of a search ordered by date (`recent_statement`); `literal`
# ranks as `semantic` does, under its own filter (`search.literal_scan`); `rewrite` ranks
# as `semantic` does, by the distance from the vector its caller binds as the query's,
# and measures the query's own beside it (`query_distance_column`).
Leg = Literal["semantic", "lexical", "keys", "recent", "literal", "rewrite"]
ChunkKey = tuple[str, str, int, int, int]
_CHUNK_KEY_FIELDS = 5
# A chunk's key without its revision, as a ranking statement returns it.
VersionKey = tuple[str, str, int, int]
# The keys one keyed read binds at most (`chunks_at`), and so each read of a hit's
# columns or of its vector by key.
# not a setting: `chunks_at` refuses a batch past it, and `keyed_reads` counts the pool
# slots the audience count reserves from it.
KEYED_BATCH = 64
# The columns of a hit, beside its key; the label columns go to the read's record.
HIT_FIELDS = (
    "content, context, tags, chunk_metadata, ingested_at, agent, session_id, "
    "toString(source_class) AS source_class, toString(author_kind) AS author_kind, "
    "toString(hidden_reason) AS hidden_reason, hidden, label_set_id, reach_removed"
)


# What only a ranking statement binds: the query's vectors and the leg's limit.
_RANKING_PARAMS = ("q", "from_q", "top_k")


def unranked(params: dict[str, Any], fields: str = "") -> dict[str, Any]:
    """`params` as a statement that ranks nothing binds them, a keyed read of `fields`
    among them: without the leg's limit and without each of the query's vectors that
    `fields` does not name."""
    return {
        name: value
        for name, value in params.items()
        if name not in _RANKING_PARAMS or f"{{{name}:" in fields
    }


def query_distance_column(measured_from: Sequence[float]) -> tuple[str, dict[str, Any]]:
    """The column, after a comma, of a statement of the rewrite leg, which ranks by the
    rewrite's vector: each chunk's distance from `measured_from`, the query's vector, read
    from the chunk row or its copy row alike, with the parameter it binds. ('', {}) for
    any other statement, which measures from none."""
    if not measured_from:
        return "", {}
    column = ", cosineDistance(embedding, {from_q:Array(Float32)}) AS query_distance"
    return column, {"from_q": list(measured_from)}


def chunk_key(row: dict[str, Any]) -> ChunkKey:
    """The exact key a chunk row is read at: its address, version and revision."""
    return (*version_key(row), int(row["revision"]))


def version_key(row: dict[str, Any]) -> VersionKey:
    """The key of a chunk row, or of its copy row, without its revision."""
    return (row["namespace"], row["source_uri"], int(row["chunk_idx"]), int(row["doc_version"]))


def keyed_reads(page: int) -> int:
    """The statements a read of a page of `page` rows at its keys sends at once
    (`rows_at`): one for each `KEYED_BATCH` of those keys and of the spare keys a reader
    takes beyond the page (`CANDIDATE_SPARE_KEYS`)."""
    return -(-(page + CANDIDATE_SPARE_KEYS) // KEYED_BATCH)


class _Reader(Protocol):
    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = ...,
        *,
        settings: dict[str, Any] | None = ...,
    ) -> list[dict[str, Any]]: ...


async def chunks(
    org: str,
    model: str,
    keys: list[ChunkKey],
    *,
    ch: _Reader | None = None,
    embedded_only: bool = True,
    mirrored: bool = True,
) -> list[dict[str, Any]]:
    """Fetch one bounded batch at its admitted key, never a replacement version.
    `mirrored=False` is the ordinary pass of a search ordered by date reading its page's
    hit columns: the statement keeps the request's query tag."""
    if keys and mirrored:
        set_query_tag("knowledge.mirror.hydrate")
    return await chunks_at(
        keys, HIT_FIELDS, *await _scope(org, model, keys, embedded_only=embedded_only), ch=ch
    )


async def chunk_keys(
    org: str, model: str, keys: list[ChunkKey], *, embedded_only: bool = True
) -> list[ChunkKey]:
    """Probe exact live keys without transferring content or context."""
    if keys:
        set_query_tag("knowledge.mirror.search_proof")
    rows = await chunks_at(keys, "", *await _scope(org, model, keys, embedded_only=embedded_only))
    return [chunk_key(row) for row in rows]


async def _scope(
    org: str, model: str, keys: Sequence[ChunkKey], *, embedded_only: bool
) -> tuple[list[str], dict[str, Any]]:
    """The scope of a read at admitted keys: the live chunks of the keys' namespaces under
    one model, in the label scope's condition for them, embedded ones only unless a
    document read asks for its stubs."""
    namespaces = sorted({key[0] for key in keys})
    params: dict[str, Any] = {"org": org, "nss": namespaces, "model": model}
    where = [
        "org = {org:String}",
        await label_scope.where(params, org=org, targets=namespaces),
        "embedding_model = {model:String}",
    ]
    if embedded_only:
        where.append("embedding_dim > 0")
    where.append(live_chunk_sql(namespaces="nss", model="model"))
    return where, params


async def chunks_at(
    keys: Sequence[ChunkKey] | Sequence[VersionKey],
    fields: str,
    where: list[str],
    params: dict[str, Any],
    *,
    ch: _Reader | None = None,
) -> list[dict[str, Any]]:
    """The rows under the caller's scope (`where` with its `params`) at exactly `keys`,
    at most `KEYED_BATCH` a statement: each row's key and revision, and `fields`. A key names its
    revision (`ChunkKey`) or not (`VersionKey`); every key of one call has one shape.
    The scope decides what is returned: a key it does not hold returns no row, and no
    other version stands in.

    The table is a plain MergeTree, so one key can hold several rows. A read by
    `VersionKey` returns one row of each key, so no key's rows take the place of
    another key's. A read by `ChunkKey` returns up to one row more than its keys: its
    callers refuse a key that holds two rows, and that row is how they see one."""
    if not keys:
        return []
    if len(keys) > KEYED_BATCH:
        raise ValueError("chunk hydration batch exceeds bound")
    wanted = sorted(set(keys))
    at, key_type = "namespace, source_uri, chunk_idx, doc_version", "String, String, UInt32, UInt64"
    cut, limit = f"LIMIT 1 BY {at} ", len(wanted)
    if len(wanted[0]) == _CHUNK_KEY_FIELDS:
        at += ", JSONExtractUInt(chunk_metadata, 'revision')"
        key_type += ", UInt64"
        cut, limit = "", len(wanted) + 1
    return await (ch or get_client()).query_all(
        "SELECT namespace, source_uri, chunk_idx, doc_version, "
        "JSONExtractUInt(chunk_metadata, 'revision') AS revision"
        + (", " + fields if fields else "")
        + " FROM loom.chunks WHERE "
        + " AND ".join(where)
        + f" AND ({at}) IN {{keys:Array(Tuple({key_type}))}} "
        + cut
        + "LIMIT {limit:UInt32}",
        params={**params, "keys": wanted, "limit": limit},
        **lexical.text_index_settings(where),
    )


async def rows_at(
    keys: Sequence[VersionKey],
    fields: str,
    where: list[str],
    params: dict[str, Any],
    *,
    ch: _Reader | None = None,
    at_once: int | None = None,
) -> dict[VersionKey, dict[str, Any]]:
    """The row under the caller's scope of each of `keys` it holds, by key (`chunks_at`),
    `KEYED_BATCH` keys a statement: its key, its revision and `fields`. The statements run
    `at_once` at a time, every one at once for None."""
    reads = [
        chunks_at(keys[at : at + KEYED_BATCH], fields, where, params, ch=ch)
        for at in range(0, len(keys), KEYED_BATCH)
    ]
    rows: dict[VersionKey, dict[str, Any]] = {}
    for part in await bounded_gather(at_once or max(len(reads), 1), reads):
        for row in part:
            rows.setdefault(version_key(row), row)
    return rows


# A chunk with no text is no lexical candidate, whatever its context.
_TOKEN_MATCH = (
    "(hasAnyTokens(content_lc, {toks:Array(String)}) "
    "OR hasAnyTokens(context_lc, {toks:Array(String)})) AND content_lc != ''"
)
# The same with the query's words of scripts written without spaces, bound as `utoks`,
# which no index token stands for: one is matched among the chunk's words, as the ranked
# leg and `match: "all"` match it (`lexical.held_word`).
_HELD_MATCH = (
    "(hasAnyTokens(content_lc, {toks:Array(String)}) "
    "OR hasAnyTokens(context_lc, {toks:Array(String)}) "
    f"OR ({lexical.held_word('utoks')})) AND content_lc != ''"
)


def _text_match(params: dict[str, Any], *, list_all: bool = False) -> str:
    """The text term of a search ordered by date: a query word in the chunk's text or
    context, or, for a request whose query holds no word, the literal it names
    (`contains`), which its filters bind as `needle`; none for a listing (`list_all`),
    which reads no text column."""
    if list_all:
        return "1"
    if not params.get("toks"):
        return HOLDS_NEEDLE
    return _HELD_MATCH if "utoks" in params else _TOKEN_MATCH


def _named(params: dict[str, Any]) -> dict[str, Any]:
    """`params` without what a statement ordered by date does not name: the query's
    vector, a ranked leg's page size, and the words of a query that holds none; with
    its words of scripts written without spaces as `utoks`."""
    unnamed = ("q", "top_k") if params.get("toks") else ("q", "top_k", "toks")
    named = {name: value for name, value in params.items() if name not in unnamed}
    if joined := bm25.unspaced(named.get("toks") or ()):
        named["utoks"] = joined
    return named


# A row's place in a search ordered by date, and the bound position of a cursor: the
# columns the order statement sorts by first and keeps one row of. The document version
# is one of them, so a position between two live versions of one document and one date
# stands for the rows read and no others.
_POSITION = "(dated_at, namespace, source_uri, doc_version)"
_AFTER = "({c_at:DateTime}, {c_ns:String}, {c_uri:String}, {c_version:UInt64})"
# The live versions of one document the read of answered documents returns, as an
# average over a page's documents (`answered_statement`). A document holds one live
# version, and others only while a retirement is owed or a write did not commit.
_ANSWERED_VERSIONS = 8


def recent_statement(
    where: list[str],
    params: dict[str, Any],
    *,
    page_k: int | None,
    after: tuple[datetime, str, str, int] | None = None,
    held: tuple[str, str, str] | None = None,
    stream_k: int | None = None,
    list_all: bool = False,
    written_after: datetime | None = None,
) -> tuple[str, dict[str, Any]]:
    """The order statement of a search by date: the chunks under `where` whose text or
    context holds one of `params["toks"]`, or with no word whose text holds the literal
    `where` binds, or under `list_all` every chunk `where` keeps (`_text_match`),
    newest document first by `dated_at`, one row
    per document version (its first matching chunk). The order, the one-per-version cut
    and the page limit are the statement's. It reads the two lower-case text columns,
    the key columns, the chunk's revision and `dated_at`, plus what `where` filters on:
    no vector and no `content`, which the keyed read (`chunks`) fetches for the rows
    kept. `page_k` rows for the ordinary pass; None streams every row, or the first
    `stream_k`, with the constant columns a mirrored candidate carries, for the pass
    over a mirror's copies.

    `after` is the position a later page continues from: one row of this statement, as
    its date, namespace, address and document version. The ordinary pass keeps the rows
    that sort after it, in one comparison on the statement's first four sort keys, the
    ones it keeps one row of, so the page reads every row the page before did not, the
    older versions of the position's own document among them. It is the first PREWHERE
    condition, so ClickHouse reads the text columns only of the rows after the
    position: a deeper page reads fewer bytes, not more. A copy is served under its
    original namespace and address, which its row does not hold, so the pass over a
    mirror's copies keeps the rows dated at or before the position's second, and its
    caller compares the copies of that second once they are admitted.

    `held` makes the ordinary pass a statement that counts its withheld copies
    (`assigned_source.counted_columns`). `written_after` keeps only the rows written in
    its second or after, the first condition: with a `page_k` of 1, whether a document
    changed since a listing was read at that time. `created_at` holds whole seconds, so
    a row written later in that second is kept, and one written earlier in it reads as a
    change too. Every chunk write stamps it, the copy a move or a tag rewrite writes
    included, which keeps its source row's `ingested_at` (`chunks.copy_revision`), and it
    is the partition key, so the bound prunes the partitions written before it."""
    params = _named(params)
    position = ""
    if written_after is not None:
        position = "created_at >= {written:DateTime} AND "
        params["written"] = written_after.replace(microsecond=0)
    columns, rows = counted_columns(held)
    constants, limit, tail = columns, "LIMIT {page_k:UInt32}" + rows, ""
    if page_k is None:
        constants = ", 1.0 AS distance, 0.0 AS lexical, [] AS matched"
        limit, tail = "", "FORMAT JSONEachRow"
        if stream_k is not None:
            limit, params["stream_k"] = "LIMIT {stream_k:UInt32}", int(stream_k)
    else:
        params["page_k"] = int(page_k)
    if after is not None and page_k is None:
        position += "dated_at <= {c_at:DateTime} AND "
        params["c_at"] = after[0]
    elif after is not None:
        position += f"{_POSITION} < {_AFTER} AND "
        params.update(c_at=after[0], c_ns=after[1], c_uri=after[2], c_version=after[3])
    # Direct read is off, as every text-index leg sets it: it can drop rows under
    # ORDER BY ... LIMIT.
    return (
        f"""
        SELECT namespace, source_uri, chunk_idx, doc_version,
            JSONExtractUInt(chunk_metadata, 'revision') AS revision, dated_at{constants}
        FROM loom.chunks
        PREWHERE {position}{_text_match(params, list_all=list_all)}
        WHERE {" AND ".join(where)}
        ORDER BY dated_at DESC, namespace DESC, source_uri DESC, doc_version DESC, chunk_idx ASC
        LIMIT 1 BY namespace, source_uri, doc_version
        {limit}
        SETTINGS query_plan_direct_read_from_text_index = 0
        {tail}""",
        params,
    )


def answered_statement(
    where: list[str],
    params: dict[str, Any],
    *,
    after: tuple[datetime, str, str, int],
    addresses: list[tuple[str, str]],
    list_all: bool = False,
) -> tuple[str, dict[str, Any]]:
    """For a later page's documents (`addresses`): one matching live chunk of each
    version of each that sorts at or before the position `after`, where an earlier page
    answered it. The order statement dates a document once per live version, so a
    document answered at its newest version would answer again at an older one; the
    page leaves out the documents of which this read returns a version the head
    serves. One row per version and revision, not per document: a head can serve one
    live version of a document and refuse another, so one row says nothing about the
    rest. The addresses and the position come first in PREWHERE: it reads the key
    ranges of the page's own addresses, and the text columns only of their rows at or
    before the position.

    The comparison is on the order statement's four keys, version included: the rows at
    or before the position are the rows the pages before read, and no others. Compared
    without the version, a version of the position's document that shares its date and
    was not read would be returned; where the head serves that one alone, the page
    would leave out a document no page answered.

    The statement returns at most `_ANSWERED_VERSIONS` rows times the number of
    addresses. Where the page's documents hold more live versions than that at or
    before the position, it returns some and not the others, and a document whose
    served version is cut answers again on this page; a cut never leaves a document
    out."""
    params = _named(params)
    addresses = sorted(set(addresses))
    params.update(
        c_at=after[0],
        c_ns=after[1],
        c_uri=after[2],
        c_version=after[3],
        addresses=addresses,
        limit=len(addresses) * _ANSWERED_VERSIONS,
    )
    return (
        f"""
        SELECT namespace, source_uri, chunk_idx, doc_version,
            JSONExtractUInt(chunk_metadata, 'revision') AS revision
        FROM loom.chunks
        PREWHERE (namespace, source_uri) IN {{addresses:Array(Tuple(String, String))}}
            AND {_POSITION} >= {_AFTER} AND {_text_match(params, list_all=list_all)}
        WHERE {" AND ".join(where)}
        LIMIT 1 BY namespace, source_uri, doc_version, revision
        LIMIT {{limit:UInt32}}
        SETTINGS query_plan_direct_read_from_text_index = 0""",
        params,
    )


def statement(
    where: list[str],
    params: dict[str, Any],
    *,
    leg: Leg,
    access_keys: list[str] | None,
    after: tuple[datetime, str, str, int] | None = None,
    limit: int | None = None,
    list_all: bool = False,
    written_after: datetime | None = None,
    measured_from: Sequence[float] = (),
) -> tuple[str, dict[str, Any]]:
    """Use trusted shared chunk filters; a Postgres head never depends on CH ACL keys.
    `after` is the position a later page of the `recent` leg continues from, `list_all`
    makes that leg a listing, and `written_after` keeps its rows written in that time's
    second or after (`recent_statement`). `limit` ends the stream at that many rows,
    which ClickHouse then sorts as a top N; None streams every candidate. The rewrite
    leg's statement also measures each chunk from `measured_from`, the query's vector
    (`query_distance_column`)."""
    where, params = list(where), dict(params)
    if access_keys is not None:
        params["acl_keys"] = access_keys
        where.append(
            "(namespace, source_uri) IN (SELECT namespace, source_uri "
            "FROM loom.documents FINAL WHERE org = {org:String} "
            "AND namespace IN {nss:Array(String)} AND superseded_at IS NULL "
            "AND hasAny(access_keys, {acl_keys:Array(String)}))"
        )
    if leg == "recent":
        return recent_statement(
            where,
            params,
            page_k=None,
            after=after,
            stream_k=limit,
            list_all=list_all,
            written_after=written_after,
        )
    cut = ""
    if limit is not None:
        cut, params["stream_k"] = " LIMIT {stream_k:UInt32}", int(limit)
    prelude, score, matched = "", "0.0", "[]"
    order = "distance ASC"
    if leg == "lexical":
        params["idfs"] = [1.0] * len(params["toks"])
        params["avgdl"] = 256.0
        prelude = f"WITH {lexical.WORDS} AS words"
        score = lexical.score_sql()
        # The ranked leg's candidate test: a query token counted in the scored words.
        where.extend([lexical.CANDIDATE, "content != ''"])
        order = "lexical DESC, distance ASC"
    elif leg == "keys":
        where.append("hasAny(keys, {keys:Array(String)})")
        matched = "arrayIntersect(keys, {keys:Array(String)})"
        order = "length(matched) DESC, distance ASC"
    elif leg not in ("semantic", "literal", "rewrite"):
        raise ValueError("unknown candidate leg")
    measured, bound = query_distance_column(measured_from)
    params.update(bound)
    return (
        f"""{prelude}
        SELECT namespace, source_uri, chunk_idx, doc_version,
            JSONExtractUInt(chunk_metadata, 'revision') AS revision,
            cosineDistance(embedding, {{q:Array(Float32)}}) AS distance{measured},
            {score} AS lexical, {matched} AS matched
        FROM loom.chunks WHERE {" AND ".join(where)}
        ORDER BY {order}, namespace, source_uri, chunk_idx, doc_version DESC{cut}
        SETTINGS query_plan_direct_read_from_text_index = 0
        FORMAT JSONEachRow""",
        params,
    )


async def _rows(body: AsyncIterator[bytes]) -> AsyncGenerator[dict[str, Any], None]:
    pending = b""
    async for block in body:
        lines = (pending + block).split(b"\n")
        pending = lines.pop()
        for line in lines:
            if line:
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError("invalid candidate row")
                yield value
    if pending:
        value = json.loads(pending)
        if not isinstance(value, dict):
            raise ValueError("invalid candidate row")
        yield value


@asynccontextmanager
async def candidates(
    sql: str, params: dict[str, Any], *, ch: CHClient | None = None
) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
    set_query_tag("knowledge.mirror.candidates")
    async with (ch or get_client()).raw_stream(sql, params) as body:
        async with aclosing(_rows(body)) as rows:
            yield rows
