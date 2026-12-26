"""The parity reference of knowledge.search's ranked lexical leg: one statement that
scores every candidate, reads its hit columns and its vector, and orders by
`(BM25 DESC, distance ASC)`. The leg ranks first and reads rows second
(`server.knowledge.app.lexical_leg`); the parity tests hold its pages to this
statement's. The server sends no statement of this shape.

The hit columns are the ones the leg's row read names
(`source_candidates.HIT_FIELDS`). A hit holds None for a label column its statement
did not select and the stored value for one it did, so a column list kept here apart
from the leg's would make every hit differ from the leg's when that read names one
more column. A column that list drops is missing from both sides, so `hits` refuses
a row without one of `COMPARED`.

The vector is the chunk row's own, which the rows a test writes keep beside their
copy rows (`_copy_vectors.copy_written`). A chunk a write stored holds none once
every replica runs `vector_copy.VECTORS_IN_COPY_MIGRATION`: its copy row in
`loom.chunk_ivf` holds it, and `from_copy` reads the distance there."""

from __future__ import annotations

from typing import Any

from server.core import bm25
from server.knowledge.app import lexical_leg
from server.knowledge.app.search import (
    ChunkHit,
    HybridSearchQuery,
    _common_where,
    _provenance,
    _structure,
)
from server.knowledge.store import lexical, source_candidates

# The leg's candidate test: a query token counted among the words the score counts.
CANDIDATE = lexical.CANDIDATE
# A candidate test on the two text indexes, whose tokenizer splits on `~` and on the
# control bytes where the score's split does not: for cost comparisons only.
TEXT_INDEX_CANDIDATE = (
    "(hasAnyTokens(content_lc, {toks:Array(String)})"
    " OR hasAnyTokens(context_lc, {toks:Array(String)}))"
)
# The columns of a chunk row a hit's fields are read from, beside its key: what the
# parity compares. A hit reads all but the first three with `.get` (`_structure`,
# `_provenance`), so one dropped from `source_candidates.HIT_FIELDS` is the same
# default in the leg's hit and in this statement's, and the two compare equal.
COMPARED = frozenset(
    {
        "content",
        "context",
        "tags",
        "chunk_metadata",
        "ingested_at",
        "agent",
        "session_id",
        "source_class",
        "author_kind",
        "hidden_reason",
        "label_set_id",
        "reach_removed",
    }
)


# The candidates joined to their keys' copy rows, each key with its nearest one's
# distance: where a chunk a write stored keeps its vector. A candidate with no copy
# row is no row of the statement, so a page the leg fills with one differs.
_COPY_ROWS = """
        INNER JOIN (
            SELECT
                namespace AS copy_namespace,
                source_uri AS copy_uri,
                chunk_idx AS copy_idx,
                doc_version AS copy_version,
                min(cosineDistance(embedding, {q:Array(Float32)})) AS copy_distance
            FROM loom.chunk_ivf
            WHERE org = {org:String} AND namespace IN {nss:Array(String)}
                AND embedding_model = {model:String}
            GROUP BY namespace, source_uri, chunk_idx, doc_version
        ) AS copy_rows
            ON copy_namespace = namespace AND copy_uri = source_uri
            AND copy_idx = chunk_idx AND copy_version = doc_version"""


async def statement(
    q: HybridSearchQuery, *, limit: int, candidate: str = CANDIDATE, from_copy: bool = False
) -> tuple[str, Any]:
    """The single ranked statement over `q`'s filters and its first `limit` rows. With
    `from_copy` a candidate's distance is its copy rows' (`_COPY_ROWS`), not its own
    vector's."""
    where, params = await _common_where(q)
    params["toks"] = q.tokens
    params["idfs"] = [float(x) for x in q.idfs]
    params["avgdl"] = float(q.avgdl)
    params["top_k"] = int(limit)
    where.append(candidate)
    where.append("content != ''")
    bm25_expr = bm25.bm25_sum_sql(
        bm25.tf_array_sql("countEqual(words, tok)", "{toks:Array(String)}"),
        "{idfs:Array(Float32)}",
        dl="length(words)",
        avgdl="{avgdl:Float32}",
    )
    distance = "copy_distance" if from_copy else "cosineDistance(embedding, {q:Array(Float32)})"
    sql = f"""
        WITH {lexical.WORDS} AS words
        SELECT
            namespace,
            source_uri,
            chunk_idx,
            doc_version,
            {source_candidates.HIT_FIELDS},
            {distance} AS distance,
            {bm25_expr} AS lexical
        FROM loom.chunks{_COPY_ROWS if from_copy else ""}
        WHERE {" AND ".join(where)}
        ORDER BY lexical DESC, distance ASC
        LIMIT {{top_k:UInt32}}
        SETTINGS query_plan_direct_read_from_text_index = 0
    """
    return sql, params


async def hits(
    q: HybridSearchQuery,
    *,
    ch: Any,
    limit: int,
    candidate: str = CANDIDATE,
    from_copy: bool = False,
) -> list[ChunkHit]:
    """The statement's first `limit` rows as hits, in the order it returned them."""
    sql, params = await statement(q, limit=limit, candidate=candidate, from_copy=from_copy)
    rows = await ch.query_all(sql, params=params)
    assert all(COMPARED.issubset(row) for row in rows), "a compared column is not selected"
    return [
        ChunkHit(
            namespace=r["namespace"],
            source_uri=r["source_uri"],
            chunk_idx=int(r["chunk_idx"]),
            doc_version=int(r["doc_version"]),
            content=r["content"],
            context=r["context"],
            tags=list(r["tags"] or []),
            distance=float(r["distance"]),
            **_structure(r),
            lexical_score=float(r["lexical"] or 0.0),
            ingested_at=r.get("ingested_at"),
            score=float(r["lexical"] or 0.0),
            **_provenance(r),
        )
        for r in rows
    ]


def page_order(hit: ChunkHit) -> tuple[float, float, str, str, int, int]:
    """The leg's total order: score descending, then distance, then key."""
    return (
        -hit.lexical_score,
        hit.distance,
        hit.namespace,
        hit.source_uri,
        hit.chunk_idx,
        hit.doc_version,
    )


def _tied(hit: ChunkHit) -> tuple[float, float]:
    """What two hits share when no order but their keys' tells them apart."""
    return (hit.lexical_score, hit.distance)


async def page(
    q: HybridSearchQuery,
    *,
    ch: Any,
    from_copy: bool = False,
    beside: lexical_leg.LexicalPage | None = None,
) -> list[ChunkHit]:
    """The page of `q.top_k` hits by `(BM25 DESC, distance ASC, key)`. The statement
    orders two rows of one score and one distance arbitrarily, so it is asked for more
    rows than the page and the key order is applied here; the read is wide enough when
    its last row does not tie with the page's last in both.

    `beside` is the leg's page for `q`, for text that holds chunks of one text and
    context under several keys: they tie in score and in distance. The page rule hands
    the rows of the score at the cut to one statement when they run to the end of the
    leg's ranked window (`_past_window`), and the leg says when it sent it
    (`beside.shortlisted`). That statement orders by the bare distance, so of such
    chunks, more than the places left, it returns some and the key order names others:
    under both conditions their places here are held by the hits of `beside` that are
    among them (`_filled`). A group that ends inside the window fills its places in
    key order (`ranked_page.nearest`), so the leg's word alone changes no page."""
    limit = 4 * int(q.top_k) + 64
    ranked = sorted(await hits(q, ch=ch, limit=limit, from_copy=from_copy), key=page_order)
    top = ranked[: q.top_k]
    if len(ranked) == limit and top:
        last, cut = ranked[-1], top[-1]
        assert _tied(last) != _tied(cut), (
            "the reference read ends inside a full tie at the page's cut"
        )
    if beside is None or not top or not beside.shortlisted:
        return top
    if not _past_window(ranked, int(q.top_k)):
        return top
    return _filled(top, ranked, beside.hits)


def _past_window(ranked: list[ChunkHit], top_k: int) -> bool:
    """Whether the rows of `ranked`, in the page's order, that share the score of row
    `top_k`, the page's last, run from it to the end of the window the leg ranks, or
    past it: the tie group the page rule hands to the statement that orders by the
    bare distance (`ranked_page.plan`, case 3). The leg's ranking orders the rows of
    one score by key, so they hold the same places in it."""
    window = lexical_leg._PAGES_RANKED * top_k
    group = ranked[top_k - 1 : window]
    return len(ranked) >= window and all(
        hit.lexical_score == group[0].lexical_score for hit in group
    )


def _filled(top: list[ChunkHit], ranked: list[ChunkHit], served: list[ChunkHit]) -> list[ChunkHit]:
    """`top`, the first rows of `ranked`, with the places of the rows that tie with
    its last in score and distance held by the hits of `served` among all such rows of
    `ranked`, each once, and by the first of the others by key for a place `served`
    leaves; `top` itself when it holds them all. A page that holds another row in
    those places, a row of the tie with another column, a row of the tie twice, or
    fewer of its rows than the places so differs."""
    cut = _tied(top[-1])
    tie = [hit for hit in ranked if _tied(hit) == cut]
    places = sum(_tied(hit) == cut for hit in top)
    if len(tie) == places:
        return top
    held: list[ChunkHit] = []
    for hit in served:
        if hit in tie and hit not in held and len(held) < places:
            held.append(hit)
    held += [hit for hit in tie if hit not in held][: places - len(held)]
    return [*top[: len(top) - places], *sorted(held, key=page_order)]
