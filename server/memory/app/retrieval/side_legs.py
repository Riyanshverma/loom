"""The legs that run beside the fact leg and add to its pool: the lexical
recall pool, the records leg over loom.memory_records, and the
`include_top_n_unmatched` candidates primary recall missed.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from server.core import bm25, request_work
from server.core.background import gather_or_cancel
from server.core.ch_params import fitting
from server.core.hashing import hash_text
from server.memory.app.retrieval.fact_rank import eligible_sql, no_priors
from server.memory.app.retrieval.retry import _call_retrying_empty_block
from server.memory.domain import recall
from server.memory.domain.provenance import fenced_class
from server.memory.domain.search_parsing import _iso_date, _record_excerpt, _record_query_tokens
from server.memory.domain.search_sql import _build_where, bind_unspaced, names_sql
from server.memory.domain.search_text import _GENERIC_ENTITY_FILTER
from server.memory.domain.search_types import (
    RecordParent,
    SearchHit,
    SearchQuery,
    _CHClient,
    hit_row_key,
    names_row,
    row_identity,
    row_label,
    row_namespace,
)
from server.memory.store import lexical_pool
from server.memory.store.rows import key_in_namespace
from server.observability import degradations

log = logging.getLogger("server.memory.app.retrieval")


def exclude_pooled(where: list[str], params: dict[str, Any], hits: Sequence[SearchHit]) -> None:
    """Leave the rows `hits` already pooled out of a leg over `loom.memory_embeddings AS e`.
    A key holds a row per writer and session, so a fact hit leaves out the row it names.
    Chunks and records leave out nothing."""
    rows = sorted(
        (r.agent, r.user_id, r.session_id, r.memory_key)
        for r in {hit_row_key(h) for h in hits if names_row(h) and h.source != "chunk"}
    )
    if rows:
        where.append(
            "(e.agent, e.user_id, e.session_id, e.memory_key)"
            " NOT IN {pooled_rows:Array(Tuple(String, String, String, String))}"
        )
        # one form field: a pooled row past it may come back, and assembly collapses it
        params["pooled_rows"] = fitting(rows)


def bind_pool_words(q: SearchQuery, params: dict[str, Any]) -> bool:
    """Bind the lexical pool's words on `params`; whether one of them can make a row a
    candidate. The words are `recall.query_words`, with a run of a script written without
    spaces split into its words as the views split it (`bm25.joined_words`), and the
    compounds the corpus knows. A row is a candidate when it holds one of them other than
    a stop word (`tokens`: a row that holds only a stop word says nothing lexically); it
    holds a word of such a script when it holds it as a substring
    (`search_sql.bind_unspaced`), since the text indexes hold the whole run. Its score
    counts every word (`words`), so the score keeps the scale fusion weighs it against
    the other legs at."""
    from server.memory.domain.lemmatize import lemmagen_lemma_tokens as _lemmagen
    from server.memory.domain.lemmatize import snowball_stem_tokens as _snowball

    spaced = [t for t in recall.query_words(q.query_text) if not bm25.has_unspaced(t)]
    joined = bm25.joined_words(q.query_text, min_len=bm25.MIN_TERM_LEN)
    words = [t for t in dict.fromkeys([*spaced, *joined]) if t not in _GENERIC_ENTITY_FILTER]
    words = words[: recall.MAX_QUERY_TOKENS]
    # A compound the corpus knows is a word here too — it
    # is the only way the pool meets an identifier the query spells in words.
    words.extend(c for c in q.lexical_compounds if c not in words)
    tokens = [t for t in words if not recall.is_stop_word(t)]
    if not tokens:
        return False
    params["words"] = words
    params["tokens"] = tokens
    bind_unspaced(tokens, params)
    params["stem_tokens"] = _snowball(tokens) or tokens
    params["lemma_tokens"] = _lemmagen(tokens) or tokens
    return True


async def _lexical_recall_fallback(
    ch: _CHClient,
    q: SearchQuery,
    *,
    limit: int = 50,
    max_distance: float = 0.9,
) -> list[SearchHit]:
    """BM25-only candidate pool — catches term-rich rows the vector leg missed.

    Pulls candidates from the lexical index even when their embedding sits
    outside the vector leg's nearest rows. Wins on terminology-heavy
    workloads (API names, error codes) the embedder under-weights.

    The query's words are those `bind_pool_words` binds. The ranking reads the text
    indexes and no vector (`lexical_pool.ranked`); the page's rows above the cut's score
    are read at their keys with their distances, and its places at the cut's score go to
    the nearest rows of that score (`lexical_pool.level_nearest`).

    `max_distance` is the semantic guard: a lexically-matched row whose cosine
    distance exceeds it is a pure-lexical false friend (shared token, different
    meaning) and is dropped. Set high (e.g. 2.0) to admit every lexical hit.
    """
    if not q.query_text or not q.query_text.strip():
        return []
    # Reuse _build_where so the lexical pool honors EVERY caller filter the
    # vector pool does (tags, scope, status, TTL, ...). A bare WHERE here would
    # leak rows matching a token but not the caller's filter; the lexical
    # token match is the only clause this pool adds on top.
    where, params = _build_where(q)
    if not bind_pool_words(q, params):
        return []
    try:
        rows = await _pool_page(ch, where, params, limit=int(limit))
    except Exception as e:  # noqa: BLE001 — the lexical fallback leg is additive; fail open
        degradations.partial("memory.search", "lexical_leg_dropped", e)
        log.warning("_lexical_recall_fallback failed (fail-open): %s", e)
        return []

    out: list[SearchHit] = []
    n_words = len(params["words"])
    for r in rows:
        mk = r["memory_key"]
        # Normalize lex to [0,1] by word count, same scale as cosine.
        lex_norm = float(r.get("lex_score", 0) or 0) / n_words
        distance = float(r["distance"])
        # Drop lexical hits that are also semantically far (false friends).
        if distance > max_distance:
            continue
        rank_score = lex_norm + 0.3 * max(0.0, 1.0 - distance)
        out.append(
            SearchHit(
                memory_key=mk,
                memory_type=str(r["memory_type"]),
                content_excerpt=r["content_excerpt"],
                distance=distance,
                rank_score=rank_score,
                temporal_anchor=_iso_date(str(r.get("temporal_anchor", ""))),
                temporal_confidence=float(r.get("temporal_confidence") or 0.0),
                valid_at=_iso_date(str(r.get("valid_at", ""))),
                source="fact",
                source_resource_id=str(r.get("source_resource_id") or ""),
                source_class=str(r.get("source_class") or ""),
                verified=bool(int(r.get("verified") or 0)),
                session_id=str(r.get("session_id") or ""),
                identity=row_identity(r),
                row_namespace=row_namespace(r),
                version=int(r.get("version") or 0),
                content_sha256=hash_text(r.get("content_sha256")),
                # The row's tags ride so the post-fusion belt
                # can check the hard filter without a second read.
                tags=[str(t) for t in (r.get("tags") or []) if t],
                score_components={
                    "lexical": float(lex_norm),
                    "semantic": 0.3 * max(0.0, 1.0 - distance),
                    "rank_score": float(rank_score),
                },
            )
        )
        if len(out) >= limit:
            break
    return out


async def _pool_page(
    ch: _CHClient, where: list[str], params: dict[str, Any], *, limit: int
) -> list[dict[str, Any]]:
    """The pool's rows in the order `(lex_score DESC, distance, key)`. When the ranking
    fills `limit`, the score of its last row is the cut: the rows above it are read at
    their keys, and the places left go to the rows at it nearest first. Otherwise every
    ranked row is read at its key."""
    ranked = await _call_retrying_empty_block(
        lambda: lexical_pool.ranked(ch, where, params, limit=limit), leg="lexical"
    )
    level = float(ranked[-1]["lex_score"]) if len(ranked) == limit else None
    above = [key_in_namespace(r) for r in ranked if level is None or float(r["lex_score"]) > level]

    async def at_keys() -> list[dict[str, Any]]:
        if not above:
            return []
        return await _call_retrying_empty_block(
            lambda: lexical_pool.rows_at(ch, where, params, above), leg="lexical"
        )

    async def at_cut() -> list[dict[str, Any]]:
        if level is None:
            return []
        return await _call_retrying_empty_block(
            lambda: lexical_pool.level_nearest(
                ch, where, params, level=level, places=limit - len(above)
            ),
            leg="lexical",
        )

    # a failing read stops its sibling, so neither outlives the leg's slot
    head, tied = await gather_or_cancel(at_keys(), at_cut())
    head.sort(key=lambda r: (-float(r["lex_score"]), *lexical_pool.row_order(r)))
    return [*head, *tied]


def _record_identity_where(q: SearchQuery, params: dict[str, Any]) -> list[str]:
    """The records leg's identity and validity terms, binding their parameters into
    `params`: agent (a record written without one stays readable), user, the read's
    session bound (an own_session read scope, the caller's session pick — as on the
    fact, chunk and digest legs)."""
    where: list[str] = []
    if q.scope == "private" and q.agent not in ("*", "-"):
        where.append("r.identity_agent IN {record_agents:Array(String)}")
        params["record_agents"] = [q.agent, ""]
    if q.user_id is not None:
        where.append("r.user_id = {user_id:String}")
        params["user_id"] = q.user_id
    if q.session_id is not None:
        where.append("r.session_id = {session_id:String}")
        params["session_id"] = q.session_id
    if q.session_ids:
        where.append("r.session_id IN {session_ids:Array(String)}")
        params["session_ids"] = [str(x) for x in q.session_ids]
    return where


async def _search_memory_records(
    ch: _CHClient,
    q: SearchQuery,
    *,
    limit: int = 25,
) -> list[SearchHit]:
    """Additive retrieval over schema-grounded memory_records.

    This is the executable "record" plane that the planner already emits for
    exact-state, temporal, needle, and aggregation-shaped queries. It is a
    lexical route over structured rows, not a replacement for vector facts.
    If a request uses a hard filter that records cannot currently honor
    (tags, exclude_tags, category, run_id, memory_type or memory_types, or shared scope),
    skip records rather than leaking mismatched results.
    """

    if (
        limit <= 0
        or q.scope != "private"
        or q.memory_type is not None
        or q.memory_types
        or q.run_id is not None
        or q.tags
        or q.exclude_tags
        or q.category
    ):
        return []

    tokens = _record_query_tokens(q)
    if not tokens:
        return []

    params: dict[str, Any] = {
        "org": q.org,
        "tokens": tokens,
        "limit": int(limit),
    }
    # The search's label scope, after FINAL: a record whose newest version it leaves out
    # is not served.
    where = [
        "r.org = {org:String}",
        names_sql(q, params, alias="r"),
        "r.status = 'active'",
        "r.tombstoned_at IS NULL",
    ]
    where += _record_identity_where(q, params)
    recency_expr, temporal_expr = _record_rank_terms(q, params)
    where_sql = " AND ".join(where)
    sql = f"""
        SELECT
            record_id,
            namespace,
            label_set_id,
            reach_removed,
            input_namespaces,
            parent_memory_key,
            cited_memory_id,
            identity_agent,
            user_id,
            session_id,
            schema_name,
            record_json,
            source_class,
            field_text,
            lexical_score,
            least(
                1.0,
                0.80 * lexical_score + {recency_expr} + {temporal_expr}
            ) AS rank_score,
            -- NB: alias the stringified date as *_iso, NOT `valid_at`. A
            -- `toString(...) AS valid_at` here shadows the Nullable(DateTime)
            -- `valid_at` that recency_expr/temporal_expr feed to dateDiff() in
            -- this same SELECT — ClickHouse binds the String alias and raises
            -- code 43 ILLEGAL_TYPE_OF_ARGUMENT, silently failing the records
            -- leg open on every query carrying an anchor.
            toString(coalesce(valid_at, toDateTime(0))) AS valid_at_iso,
            toString(coalesce(valid_at, toDateTime(0))) AS temporal_anchor
        FROM
        (
            SELECT
                record_id,
                namespace,
                label_set_id,
                reach_removed,
                input_namespaces,
                parent_memory_key,
                cited_memory_id,
                identity_agent,
                user_id,
                session_id,
                schema_name,
                record_json,
                source_class,
                field_text,
                valid_at,
                updated_at,
                haystack,
                arraySum(arrayMap(
                    t -> if(positionCaseInsensitive(haystack, t) > 0, 1.0, 0.0),
                    {{tokens:Array(String)}}
                )) / greatest(toFloat32(length({{tokens:Array(String)}})), 1.0)
                    AS lexical_score
            FROM
            (
                SELECT
                    toString(r.record_id) AS record_id,
                    -- the namespace and label columns of the record (its derived shadow
                    -- when it is labelled), which the run record and a parked page read
                    r.namespace AS namespace,
                    r.label_set_id AS label_set_id,
                    r.reach_removed AS reach_removed,
                    r.input_namespaces AS input_namespaces,
                    ifNull(r.memory_key, '') AS parent_memory_key,
                    ifNull(toString(r.memory_id), '') AS cited_memory_id,
                    r.identity_agent AS identity_agent,
                    r.user_id AS user_id,
                    r.session_id AS session_id,
                    toString(r.schema_name) AS schema_name,
                    r.record_json AS record_json,
                    -- the class the record stores, which its hit is read by
                    r.source_class AS source_class,
                    r.valid_at AS valid_at,
                    r.updated_at AS updated_at,
                    arrayStringConcat(
                        groupArrayIf(
                            concat(
                                ifNull(toString(f.field_name), ''),
                                ': ',
                                if(
                                    ifNull(toString(f.value_state), '') = 'value',
                                    ifNull(f.value_string, ''),
                                    ifNull(toString(f.value_state), '')
                                )
                            ),
                            f.record_id IS NOT NULL
                        ),
                        ' | '
                    ) AS field_text,
                    concat(
                        toString(r.schema_name), ' ',
                        ifNull(r.memory_key, ''), ' ',
                        r.record_json, ' ',
                        field_text
                    ) AS haystack
                FROM loom.memory_records AS r FINAL
                LEFT JOIN loom.memory_record_fields AS f FINAL
                  ON f.org = r.org
                 AND f.namespace = r.namespace
                 AND f.schema_name = r.schema_name
                 AND f.record_id = r.record_id
                 AND f.tombstoned_at IS NULL
                WHERE {where_sql}
                GROUP BY
                    r.record_id,
                    r.namespace,
                    r.label_set_id,
                    r.reach_removed,
                    r.input_namespaces,
                    r.memory_key,
                    r.memory_id,
                    r.identity_agent,
                    r.user_id,
                    r.session_id,
                    r.schema_name,
                    r.record_json,
                    r.source_class,
                    r.valid_at,
                    r.updated_at
            )
        )
        WHERE lexical_score > 0
        ORDER BY rank_score DESC, updated_at DESC, parent_memory_key ASC
        LIMIT {{limit:UInt32}}
    """
    try:
        rows = await _call_retrying_empty_block(
            lambda: ch.query_all(sql, params=params), leg="records"
        )
    except Exception as e:  # noqa: BLE001 — the records leg is additive; fail open
        degradations.partial("memory.search", "records_leg_dropped", e)
        log.warning("_search_memory_records failed (fail-open): %s", e)
        return []

    _note_records(rows)
    return _record_hits(rows)


def _record_rank_terms(q: SearchQuery, params: dict[str, Any]) -> tuple[str, str]:
    """The terms a record's rank adds to its lexical score: one for a recent record when
    the query asks for recency, one for a record dated within 14 days of the query's
    anchor, which it binds in `params`; "0.0" for a term the query does not ask for."""
    recency_expr = "0.0"
    if q.recency_intent:
        recency_expr = (
            "0.15 / (1.0 + toFloat32(dateDiff('day', "
            "coalesce(valid_at, updated_at), now())) / 365.0)"
        )
    temporal_expr = "0.0"
    if q.query_anchor_iso:
        params["record_anchor"] = q.query_anchor_iso
        temporal_expr = (
            "if(valid_at IS NOT NULL AND abs(dateDiff('day', valid_at, "
            "parseDateTimeBestEffortOrNull({record_anchor:String}))) <= 14, "
            "0.20, 0.0)"
        )
    return recency_expr, temporal_expr


def _note_records(rows: list[dict[str, Any]]) -> None:
    """Note each record row for the run's record. A record is no memory row, so no receipt
    notes it: the run record takes its namespace and label columns here, a labelled
    record its shadow and set."""
    for row in rows:
        request_work.note_served_row(
            str(row.get("namespace") or ""),
            label_set_id=row.get("label_set_id"),
            reach_removed=row.get("reach_removed"),
        )


def _record_hits(rows: list[dict[str, Any]]) -> list[SearchHit]:
    """The record leg's rows as hits, keyed by their parent memory when they have one,
    each naming the class its record is read by (`fenced_class`): `imported` for a record
    that stores none or one Loom does not know."""
    out: list[SearchHit] = []
    for row in rows:
        record_id = str(row.get("record_id") or "")
        if not record_id:
            continue
        parent_key = str(row.get("parent_memory_key") or "")
        schema_name = str(row.get("schema_name") or "record")
        rank_score = float(row.get("rank_score") or 0.0)
        distance = max(0.0, min(1.0, 1.0 - rank_score))
        memory_key = parent_key or f"record:{schema_name}:{record_id}"
        out.append(
            SearchHit(
                memory_key=memory_key,
                memory_type="record",
                content_excerpt=_record_excerpt(
                    schema_name=schema_name,
                    memory_key=parent_key,
                    record_json=str(row.get("record_json") or "{}"),
                    field_text=str(row.get("field_text") or ""),
                ),
                distance=distance,
                rank_score=rank_score,
                temporal_anchor=_iso_date(str(row.get("temporal_anchor", ""))),
                valid_at=_iso_date(str(row.get("valid_at_iso", ""))),
                source="record",
                source_class=fenced_class(str(row.get("source_class") or "")),
                source_resource_id=record_id,
                # no identity: a record names no loom.memory row; its session is provenance
                session_id=str(row.get("session_id") or ""),
                record_parent=RecordParent(
                    *(
                        str(row.get(c) or "")
                        for c in ("cited_memory_id", "identity_agent", "user_id", "session_id")
                    )
                ),
                # the record's namespace, a derived shadow's when it is labelled, and its
                # label columns, which a parked page tests its reader against
                row_namespace=row_namespace(row),
                label=row_label(row),
                score_components={
                    "record_lexical": float(row.get("lexical_score") or 0.0),
                    "rank_score": rank_score,
                },
            )
        )
    return out


async def _fetch_unmatched_candidates(
    ch: _CHClient,
    q: SearchQuery,
    pooled: Sequence[SearchHit],
    *,
    limit: int,
) -> list[SearchHit]:
    """Fetch recency/confidence candidates that primary recall missed.

    This backs `include_top_n_unmatched`: a deliberately additive pool for
    downstream rerank/evidence packing. Rows are not required to clear lexical
    or vector relevance; they are bounded by the same identity filters and
    sorted by reinforcement/mention/creation signals, without the first when the
    query takes no priors. A row whose class may earn none sorts as an unused one.
    """

    if limit <= 0:
        return []

    where, params = _build_where(q)
    params["unmatched_limit"] = int(limit)
    exclude_pooled(where, params, pooled)
    by_use = not no_priors(q)
    order = "reinforcement_count DESC, " if by_use else ""
    # 1 is the count a row is written with.
    use = eligible_sql(q, params, "e.reinforcement_count", otherwise="1")

    where_sql = " WHERE " + " AND ".join(where)
    sql = f"""
        SELECT
            e.memory_key       AS memory_key,
            e.memory_type      AS memory_type,
            e.content_excerpt  AS content_excerpt,
            e.status           AS status,
            e.version          AS version,
            e.content_sha256   AS content_sha256,
            cosineDistance(e.embedding, {{q:Array(Float32)}}) AS distance,
            toString(coalesce(e.temporal_anchor, toDateTime(0))) AS temporal_anchor,
            e.temporal_confidence AS temporal_confidence,
            toString(coalesce(e.valid_at, toDateTime(0))) AS valid_at,
            ifNull(e.source_resource_id, '') AS source_resource_id,
            e.source_class AS source_class,
            e.verified AS verified,
            e.confidence AS confidence,
            {use} AS reinforcement_count,
            coalesce(e.mentioned_at, e.last_reinforced_at, e.created_at) AS freshness,
            e.agent AS agent,
            e.user_id AS user_id,
            e.session_id AS session_id,
            e.namespace AS namespace,
            e.tags AS tags
        FROM loom.memory_embeddings AS e FINAL
        {where_sql}
        -- rows that tie are taken in row order
        ORDER BY {order}confidence DESC, freshness DESC,
                 e.memory_key, e.agent, e.user_id, e.session_id
        LIMIT {{unmatched_limit:UInt32}}
    """
    try:
        rows = await ch.query_all(sql, params=params)
    except Exception as e:  # noqa: BLE001 — the unmatched-candidate leg is additive; fail open
        degradations.partial("memory.search", "unmatched_leg_dropped", e)
        log.warning("_fetch_unmatched_candidates failed (fail-open): %s", e)
        return []

    out: list[SearchHit] = []
    for r in rows:
        distance = float(r["distance"])
        confidence = float(r.get("confidence") or 0.0)
        reinforcement = float(r.get("reinforcement_count") or 0.0) if by_use else 0.0
        # Keep below normal relevance scores; the reranker/packer can promote
        # genuinely useful rows, but stale popular rows should not dominate.
        rank_score = 0.05 * confidence + min(0.10, 0.01 * reinforcement)
        out.append(
            SearchHit(
                memory_key=str(r["memory_key"]),
                memory_type=str(r["memory_type"]),
                content_excerpt=str(r["content_excerpt"]),
                distance=distance,
                rank_score=rank_score,
                temporal_anchor=_iso_date(str(r.get("temporal_anchor", ""))),
                temporal_confidence=float(r.get("temporal_confidence") or 0.0),
                valid_at=_iso_date(str(r.get("valid_at", ""))),
                source="fact",
                source_resource_id=str(r.get("source_resource_id") or ""),
                source_class=str(r.get("source_class") or ""),
                verified=bool(int(r.get("verified") or 0)),
                session_id=str(r.get("session_id") or ""),
                identity=row_identity(r),
                row_namespace=row_namespace(r),
                version=int(r.get("version") or 0),
                content_sha256=hash_text(r.get("content_sha256")),
                tags=[str(t) for t in (r.get("tags") or []) if t],
                score_components={
                    "unmatched_confidence": 0.05 * confidence,
                    "unmatched_reinforcement": min(0.10, 0.01 * reinforcement),
                    "rank_score": float(rank_score),
                },
            )
        )
    return out
