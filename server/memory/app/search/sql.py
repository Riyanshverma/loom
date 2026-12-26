"""Statement builders for the additive pool arms (anchor pool, key match, replaced facts,
digest descent): each arm's identity predicates and its statement text."""

from __future__ import annotations

from typing import Any

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.core.vectors.search_settings import codes_first_applies, vector_search_settings
from server.memory.app.served_superseded import served_flags as _served
from server.memory.domain.search_sql import (
    agent_filter,
    agent_or_shared_predicate,
    attested_copy_sql,
    entity_type_where,
    hard_tag_where,
)
from server.memory.domain.search_types import TypeNames
from server.memory.domain.temporal_sql import served_status_sql

# A memory key's parts as the key-match arm stems them: split at `_` and at the six ASCII
# whitespace characters `stem()` refuses in a word; `translate` maps bytes, so this costs
# what `splitByChar` alone does.
KEY_PARTS = r"splitByChar('_', translate(lower(memory_key), ' \t\n\v\f\r', '______'))"


def _read_scope_where(input: Any, params: dict[str, Any], alias: str = "e") -> list[str]:
    """The read-scope predicates the fact leg applies (`memory/domain/search_sql`): the
    caller's user, session or session set. Without them an additive arm would serve rows
    of another user or session to a `read_scope=user|session` read."""
    col = f"{alias}." if alias else ""
    parts: list[str] = []
    user_id = getattr(input, "user_id", None)
    if user_id is not None:
        parts.append(f"{col}user_id = {{rs_user_id:String}}")
        params["rs_user_id"] = user_id
    session_id = getattr(input, "session_id", None)
    if session_id is not None:
        parts.append(f"{col}session_id = {{rs_session_id:String}}")
        params["rs_session_id"] = session_id
    session_ids = [str(s) for s in (getattr(input, "session_ids", None) or [])]
    if session_ids:
        parts.append(f"{col}session_id IN {{rs_session_ids:Array(String)}}")
        params["rs_session_ids"] = session_ids
    return parts


def _live_window_where(input: Any, alias: str = "e") -> list[str]:
    """The fact leg's liveness window (`memory/domain/search_sql._build_where`): an expired row
    is never served, and a row whose stated validity has ended (`valid_to`) is not current.
    Without them an additive arm would serve a fact the dense leg already stopped serving."""
    col = f"{alias}." if alias else ""
    return [
        f"({col}expires_at IS NULL OR {col}expires_at > now())",
        f"({col}valid_to IS NULL OR {col}valid_to > now())",
    ]


def _attested_where(input: Any, alias: str = "e") -> list[str]:
    """The fact leg's `reviewed_only` narrowing (`memory/domain/search_sql._build_where`),
    on an additive arm: none without the field."""
    if not getattr(input, "reviewed_only", False):
        return []
    return [attested_copy_sql(alias)]


def _anchor_pool_where(
    input: Any, params: dict[str, Any], label: LabelScope, etype: TypeNames | None = None
) -> list[str]:
    """Identity predicates of the entity/temporal anchor pool: the fact leg's identity (the
    namespace condition of `label`, the request's label scope), the query's embedding
    model, the served statuses, the agent (own rows plus shared), the run, the request's
    hard tag filter and, under `entity_type`, the namespace's entity names `etype`
    (`SearchQuery.entity_names`); the caller binds `model` and adds the anchor terms.

    Without them the pool would read past what every other leg serves: another run's trace on
    the strength of the entities it carried, a superseded version or an unapproved proposal,
    or a cosine against another model's vectors."""
    parts = [
        "e.org = {org:String}",
        label_scope.namespaces_sql(label, params, alias="e"),
        "e.embedding_model = {model:String}",
        "e.tombstoned_at IS NULL",
        "e.embedding_dim > 0",
        served_status_sql(alias="e", **_served(input)),
    ]
    agent = agent_filter(getattr(input, "agent", ""))
    if agent:
        parts.append(agent_or_shared_predicate("e"))
        params["agent"] = agent
    run_id = str(getattr(input, "run_id", "") or "")
    if run_id:
        parts.append("e.run_id = {run_id:String}")
        params["run_id"] = run_id
    # The hard tag filter and entity names the fact leg carries, on this leg too.
    parts += hard_tag_where(input, params)
    parts += entity_type_where(etype, params)
    return (
        parts
        + _attested_where(input)
        + _live_window_where(input)
        + _read_scope_where(input, params)
    )


def anchor_pool_sql(where_sql: str, limit: int) -> str:
    """The entity / temporal anchor pool's statement: tags selected, plus the row's identity
    and scope so the post-fusion belt can judge the row in process, and its class and
    attestation, which the hit names for the fence and for memory.ask's probation.
    `where_sql` is `_anchor_pool_where` plus the anchor terms; `limit` is the pool's size,
    the value the caller binds to `{limit}`, which sets the shortlist a codes-first read
    rescores.

    Exact, one sort takes the pool: by distance, then in row order, so rows that hold one
    value, which tie on distance, are taken in row order, and the sort keeps no more rows
    than the pool has. A second sort key is a shape the codes-first read does not serve
    (`vector_search_settings`), so where the codes apply the inner read ranks by the bare
    distance alone and the outer one puts the rows it took in row order where they tie. It
    returns the rows its codes kept: of rows that hold one value any number can be missing,
    wherever they rank, as on every codes-first read."""
    codes = codes_first_applies(table="loom.memory_embeddings")
    settings_sql = vector_search_settings(
        limit=limit, quantized=codes, table="loom.memory_embeddings"
    )
    if not codes:
        return f"""
                SELECT e.memory_key AS memory_key,
                       e.memory_type AS memory_type,
                       e.content_excerpt AS content_excerpt,
                       1.0 - cosineDistance(e.embedding, {{qv:Array(Float32)}}) AS similarity,
                       toString(coalesce(e.temporal_anchor, toDateTime(0))) AS temporal_anchor,
                       e.temporal_confidence AS temporal_confidence,
                       toString(coalesce(e.valid_at, toDateTime(0))) AS valid_at,
                       e.session_id AS session_id,
                       ifNull(e.source_resource_id, '') AS source_resource_id,
                       e.source_class AS source_class,
                       e.verified AS verified,
                       e.tags AS tags,
                       e.agent AS agent,
                       e.user_id AS user_id,
                       e.version AS version,
                       e.status AS status,
                       e.content_sha256 AS content_sha256,
                       e.scope AS scope,
                       e.namespace AS namespace
                FROM loom.memory_embeddings AS e FINAL
                WHERE {where_sql}
                -- rows that hold one value tie on distance: take them in row order
                ORDER BY cosineDistance(e.embedding, {{qv:Array(Float32)}}) ASC,
                         e.agent, e.user_id, e.session_id, e.memory_key
                LIMIT {{limit:UInt32}}
                {settings_sql}
            """
    return f"""
                SELECT * EXCEPT (distance)
                FROM (
                    SELECT e.memory_key AS memory_key,
                           e.memory_type AS memory_type,
                           e.content_excerpt AS content_excerpt,
                           cosineDistance(e.embedding, {{qv:Array(Float32)}}) AS distance,
                           1.0 - distance AS similarity,
                           toString(coalesce(e.temporal_anchor, toDateTime(0))) AS temporal_anchor,
                           e.temporal_confidence AS temporal_confidence,
                           toString(coalesce(e.valid_at, toDateTime(0))) AS valid_at,
                           e.session_id AS session_id,
                           ifNull(e.source_resource_id, '') AS source_resource_id,
                           e.source_class AS source_class,
                           e.verified AS verified,
                           e.tags AS tags,
                           e.agent AS agent,
                           e.user_id AS user_id,
                           e.version AS version,
                           e.status AS status,
                           e.content_sha256 AS content_sha256,
                           e.scope AS scope,
                           e.namespace AS namespace
                    FROM loom.memory_embeddings AS e FINAL
                    WHERE {where_sql}
                    ORDER BY distance ASC
                    LIMIT {{limit:UInt32}}
                )
                -- the rows the codes kept: those that tie on distance go in row order
                ORDER BY distance ASC, agent, user_id, session_id, memory_key
                {settings_sql}
            """


# What `key_match._key_match_hit` reads of a row of `loom.memory_embeddings AS e`; the query's
# vector is bound as `qv`.
_HIT_COLUMNS = """e.memory_key AS memory_key,
               e.memory_type AS memory_type,
               e.content_excerpt AS content_excerpt,
               1.0 - cosineDistance(e.embedding, {qv:Array(Float32)}) AS similarity,
               toString(coalesce(e.temporal_anchor, toDateTime(0))) AS temporal_anchor,
               e.temporal_confidence AS temporal_confidence,
               toString(coalesce(e.valid_at, toDateTime(0))) AS valid_at,
               e.agent AS agent,
               e.user_id AS user_id,
               e.session_id AS session_id,
               e.namespace AS namespace,
               e.version AS version,
               e.status AS status,
               e.content_sha256 AS content_sha256,
               ifNull(e.source_resource_id, '') AS source_resource_id,
               e.source_class AS source_class,
               e.verified AS verified,
               toString(e.created_at) AS created_at,
               e.tags AS tags"""


def key_match_precheck_sql(names: str) -> str:
    """Can any key in the namespace (`names`, its names alone: `label_scope.key_sql`)
    satisfy the arm's stem predicate? Keys only — no FINAL,
    no vector column, no per-stem weights — stopping at the first row. `(matched >= 2 OR
    (matched >= 1 AND matched = key_parts))` is the wide statement's own qualification
    computed from `memory_key` alone, and every version of a row carries the same key, so an
    empty answer here means the wide statement (`key_match_sql`) would return nothing under any
    version rule; a row here says nothing about the strength filter, and the wide statement
    runs as usual."""
    return f"""
        SELECT 1 AS any_key
        FROM (
            SELECT arrayCount(t -> has({{stems:Array(String)}}, t), key_stems) AS matched,
                   length(key_stems) AS key_parts
            FROM (
                SELECT arrayMap(t -> stem(t, 'en'),
                                {KEY_PARTS}) AS key_stems
                FROM loom.memory_embeddings
                WHERE org = {{org:String}} AND {names}
            )
        )
        WHERE matched >= 2 OR (matched >= 1 AND matched = key_parts)
        LIMIT 1
    """


def _key_stats(names: str) -> str:
    """The idf weights of both key-match statements, from one narrow FINAL pass over the
    live keys of the namespace (`names`, its names alone): the key count, and for each
    query stem the keys that carry it (`sumMap` over each row's distinct matching stems)."""
    return f"""
            (SELECT (toFloat64(count()),
                     sumMap(arrayFilter(s -> has({{stems:Array(String)}}, s),
                                        arrayDistinct(arrayMap(
                                            t -> stem(t, 'en'),
                                            {KEY_PARTS}))) AS ks,
                            arrayResize([toUInt64(1)], length(ks), toUInt64(1))))
               FROM loom.memory_embeddings FINAL
              WHERE org = {{org:String}} AND {names}
                AND tombstoned_at IS NULL) AS stats,
            assumeNotNull(tupleElement(assumeNotNull(stats), 1)) AS n_keys,
            mapFromArrays(tupleElement(tupleElement(assumeNotNull(stats), 2), 1),
                          arrayMap(c -> toFloat64(c),
                                   tupleElement(tupleElement(assumeNotNull(stats), 2), 2))) AS df,
            arraySum(arrayMap(q -> log(1.0 + n_keys / greatest(1.0, df[q])),
                              {{stems:Array(String)}})) AS q_weight"""


def key_match_sql(where_sql: str, names: str) -> str:
    """The key-match arm's statement.

    Two passes over the namespace's keys (`names`, its names alone; `where_sql` holds the
    namespace condition): `n_keys` and the per-stem document
    frequencies come from one narrow FINAL scan (`_key_stats`: memory_key and the key
    columns only); the wide pass carries every column, the vectors included.
    The wide pass filters on the key in PREWHERE — a row whose key shares no stem with the query
    is dropped before its 6 KB of vectors are read. `memory_key` is in the table's ORDER BY, so
    the filter sees the same value on every version of a row and is safe under FINAL. Without
    it, a mid-size namespace read 239 MB and 110k rows per call to return 0–5 rows.
    """
    return f"""
        WITH{_key_stats(names)}
        SELECT {_HIT_COLUMNS},
               matched, key_parts,
               arraySum(arrayMap(q -> log(1.0 + n_keys / greatest(1.0, df[q])),
                        arrayFilter(k -> has({{stems:Array(String)}}, k),
                                    arrayDistinct(key_stems)))) / q_weight AS strength
        FROM (
            SELECT *,
                   arrayMap(t -> stem(t, 'en'),
                            {KEY_PARTS}) AS key_stems,
                   arrayCount(t -> has({{stems:Array(String)}}, t), key_stems) AS matched,
                   length(key_stems) AS key_parts
            FROM loom.memory_embeddings FINAL
            PREWHERE org = {{org:String}} AND {names}
              AND arrayExists(t -> has({{stems:Array(String)}}, stem(t, 'en')),
                              {KEY_PARTS})
            
        ) AS e
        WHERE {where_sql}
          AND (matched >= 2 OR (matched >= 1 AND matched = key_parts))
          AND strength >= {{min_strength:Float64}}
        -- the rows of a key tie on strength, and on distance when they hold one value
        ORDER BY strength DESC, cosineDistance(e.embedding, {{qv:Array(Float32)}}) ASC,
                 e.agent, e.user_id, e.session_id, e.memory_key
        -- replaced rows apart, as the block caps them (`cap_rows_per_key`)
        LIMIT {{per_key:UInt32}} BY e.memory_key, e.status = 'superseded'
        LIMIT {{limit:UInt32}}
    """


def key_match_component_sql(where_sql: str, names: str) -> str:
    """The key-match arm's component-only statement: the strength of the keys already in the
    pool, and nothing else. The same idf weights as `key_match_sql` (`_key_stats`) and the
    same predicate and floor, but the candidate read is restricted to `{pool_keys}` and
    touches no vector or text column: the wide FINAL pass that costs 289 of the full
    statement's 304 MiB on a 30k-row namespace is not issued.
    Used when the gate says only a pooled row can be affected (`pool_key`), so a row the pool
    missed would not have been served. The inner read selects the namespace condition's
    label columns at `/*label_columns*/`, which the caller fills (`label_scope.fill`): a scope
    with nothing to leave out selects none.
    """
    return f"""
        WITH{_key_stats(names)}
        SELECT e.memory_key AS memory_key,
               arraySum(arrayMap(q -> log(1.0 + n_keys / greatest(1.0, df[q])),
                        arrayFilter(k -> has({{stems:Array(String)}}, k),
                                    arrayDistinct(key_stems)))) / q_weight AS strength
        FROM (
            SELECT memory_key, org, namespace, agent, scope, run_id, embedding_model,
                   embedding_dim, tombstoned_at, status, tags,
                   -- read-scope and as-of columns (`_read_scope_where`)
                   user_id, session_id, created_at, valid_at, temporal_anchor, invalid_at,
                   -- liveness window (`_live_window_where`)
                   expires_at, valid_to,
                   -- `reviewed_only` narrowing (`_attested_where`)
                   verified,
                   -- `entity_type` narrowing (`_key_match_where`), then the label
                   -- columns of the namespace condition while it reads them
                   entities/*label_columns*/,
                   arrayMap(t -> stem(t, 'en'),
                            {KEY_PARTS}) AS key_stems,
                   arrayCount(t -> has({{stems:Array(String)}}, t), key_stems) AS matched,
                   length(key_stems) AS key_parts
            FROM loom.memory_embeddings FINAL
            WHERE org = {{org:String}} AND {names}
              AND memory_key IN {{pool_keys:Array(String)}}
              
        ) AS e
        WHERE {where_sql}
          AND (matched >= 2 OR (matched >= 1 AND matched = key_parts))
          AND strength >= {{min_strength:Float64}}
        ORDER BY strength DESC, e.memory_key
        LIMIT 1 BY e.memory_key
        LIMIT {{limit:UInt32}}
    """


def replaced_facts_sql(where_sql: str, names: str) -> str:
    """The rows that the rows of `{page}` replaced: in the page's order of the rows that
    replaced them, newest first, so the cap keeps what the best ones replaced. `where_sql` is
    the fact leg's own (`_build_where`), so a row the search's filters leave out is not among
    them; `names` holds the namespace's names alone, over bare columns.

    The link is the successor's `memory_id`, stored on the replaced row of `loom.memory`.
    The two inner reads take no `FINAL`: they only pick keys. The outer one judges the newest
    version of each row, and the read that names the successor confirms the link
    (`served_superseded.annotate_pool_superseded`). It takes the keys as a set: `IN` over the
    array itself does not use the primary key. The reads take one snapshot of the parts, and
    the condition cache is off: it keeps granules by part name, while the sets' rows change."""
    page = "{page:Array(Tuple(String, String, String, String, String))}"
    key = "(namespace, agent, user_id, session_id, memory_key)"
    hit_key = "(e.namespace, e.agent, e.user_id, e.session_id, e.memory_key)"
    return f"""
        WITH (
            SELECT groupArray(id)
            FROM (
                SELECT toString(memory_id) AS id
                FROM loom.memory
                PREWHERE org = {{org:String}} AND {key} IN {page}
                ORDER BY indexOf({page}, {key})
            )
        ) AS successors, (
            SELECT groupArray(replaced_key)
            FROM (
                SELECT {key} AS replaced_key
                FROM loom.memory
                PREWHERE org = {{org:String}} AND {names}
                  AND superseded_by IN (SELECT arrayJoin(successors))
                ORDER BY indexOf(successors, superseded_by), version DESC, replaced_key
            )
        ) AS replaced
        SELECT {_HIT_COLUMNS}
        FROM loom.memory_embeddings AS e FINAL
        WHERE {where_sql}
          AND e.status = 'superseded'
          AND {hit_key} IN (SELECT arrayJoin(replaced))
        ORDER BY indexOf(replaced, {hit_key})
        LIMIT {{top_k:UInt32}}
        SETTINGS enable_shared_storage_snapshot_in_query = 1, use_query_condition_cache = 0
    """


def _key_match_where(
    input: Any, params: dict[str, Any], label: LabelScope, etype: TypeNames | None = None
) -> list[str]:
    """The key-match arm's identity predicates: the fact leg's identity (the namespace
    condition of `label`, the request's label scope), the served statuses, the agent (own
    rows plus shared), the run, the request's hard tag filter and the entity names `etype`
    (`_anchor_pool_where`)."""
    where = [
        "e.org = {org:String}",
        label_scope.namespaces_sql(label, params, alias="e"),
        "e.embedding_model = {model:String}",
        "e.embedding_dim > 0",
        "e.tombstoned_at IS NULL",
        served_status_sql(alias="e", **_served(input)),
    ]
    agent = agent_filter(getattr(input, "agent", ""))
    if agent:
        where.append(agent_or_shared_predicate("e"))
        params["agent"] = agent
    if str(getattr(input, "run_id", "") or ""):
        # without it the key-match arm would read past the run
        where.append("e.run_id = {run_id:String}")
        params["run_id"] = str(input.run_id)
    where += hard_tag_where(input, params)
    where += entity_type_where(etype, params)
    return (
        where
        + _attested_where(input)
        + _live_window_where(input)
        + _read_scope_where(input, params)
    )


def _digest_descent_where(
    input: Any, params: dict[str, Any], label: LabelScope, etype: TypeNames | None = None
) -> list[str]:
    """The descent's predicates over one session's facts: identity (the namespace condition
    of `label`, the request's label scope), the served statuses, the agent (own plus
    shared), the run, the request's hard tag filter and the entity names `etype`
    (`_anchor_pool_where`). `params` gains the bound values it adds."""
    where = [
        "org = {org:String}",
        label_scope.namespaces_sql(label, params),
        "session_id = {sid:String}",
        "embedding_model = {model:String}",
        "embedding_dim > 0",
        "tombstoned_at IS NULL",
        served_status_sql(**_served(input)),
        # A raw tool observation (`obs:`) is the run ledger's row, not a fact the session
        # learned; the descent never serves one.
        "NOT startsWith(memory_key, 'obs:')",
    ]
    agent = agent_filter(getattr(input, "agent", ""))
    if agent:
        where.append(agent_or_shared_predicate(""))
        params["agent"] = agent
    if str(getattr(input, "run_id", "") or ""):
        # a session's facts can belong to several runs; under a run the
        # descent reads only its own
        where.append("run_id = {run_id:String}")
        params["run_id"] = str(input.run_id)
    where += hard_tag_where(input, params, alias="")
    where += entity_type_where(etype, params, alias="")
    return (
        where
        + _attested_where(input, alias="")
        + _live_window_where(input, alias="")
        + _read_scope_where(input, params, alias="")
    )


def digest_descent_sql(where_sql: str) -> str:
    """The descent's statement: one session's facts nearest the query, one row per writer and
    key, tags, class and attestation selected."""
    return f"""
                SELECT memory_key, memory_type, content_excerpt,
                       1.0 - cosineDistance(embedding, {{qv:Array(Float32)}}) AS similarity,
                       toString(coalesce(temporal_anchor, toDateTime(0))) AS temporal_anchor,
                       temporal_confidence,
                       toString(coalesce(valid_at, toDateTime(0))) AS valid_at,
                       ifNull(source_resource_id, '') AS source_resource_id,
                       source_class,
                       verified,
                       toString(created_at) AS created_at,
                       tags, namespace, agent, user_id, session_id, version, content_sha256
                FROM loom.memory_embeddings FINAL
                WHERE {where_sql}
                -- rows that hold one value tie on distance: take them in row order
                ORDER BY cosineDistance(embedding, {{qv:Array(Float32)}}) ASC,
                         agent, user_id, memory_key
                LIMIT 1 BY agent, user_id, memory_key
                LIMIT {{k:UInt32}}
            """
