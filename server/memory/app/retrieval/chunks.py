"""The verbatim-chunk leg over loom.memory_chunks: stage-1 candidates,
the parent and date joins, the one-round-trip stage 2, neighbour windows,
and the rank score of one chunk hit.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from typing import Any, NamedTuple

from server.core import pg, request_work
from server.core.datetimes import to_naive_utc_second
from server.core.tag_sql import excluded_where, required_where
from server.core.vectors.search_settings import vector_search_settings
from server.memory.app.retrieval.memory_vector_leg import ChunkPlan, chunk_candidates
from server.memory.app.retrieval.retry import _call_retrying_empty_block
from server.memory.domain.fact_scope import SAME_REPOSITORY_SQL
from server.memory.domain.passage_trim import trim_chunk_excerpt
from server.memory.domain.provenance import chunk_class
from server.memory.domain.record_kinds import private_where
from server.memory.domain.search_parsing import _iso_date
from server.memory.domain.search_sql import hard_tag_filter, names_key_sql, names_sql, read_bounds
from server.memory.domain.search_types import (
    SearchHit,
    SearchQuery,
    _CHClient,
    hit_sort_key,
    row_identity,
    row_label,
    row_namespace,
)
from server.memory.domain.sensitivity import reads_high
from server.memory.domain.temporal_sql import served_statuses
from server.memory.store import pg_memory
from server.observability import degradations
from server.settings import settings

log = logging.getLogger("server.memory.app.retrieval")


# Ordinal-decay entity-overlap boost for the top-K parents matching a query's
# entity filter (rank 0 → 0.40 … rank 4 → 0.04). Boosting by overlap *rank*
# rather than raw count keeps magnitudes bounded on entity-dense rows.
_ENTITY_RANK_BOOSTS = [0.40, 0.25, 0.15, 0.08, 0.04]


def _chunk_candidates_sql(limit: int, agent_pred: str, *, with_writer: bool = False) -> str:
    """Stage 1 of the chunk leg: the one query shape the codes-first read
    serves — a bare `ORDER BY cosineDistance LIMIT` over the table with no
    FINAL and no JOIN — returning only the chunk identity, its parent key and
    its distance. `agent_pred` carries the whole namespace condition
    (`_chunk_identity_pred`), not the names alone, so a chunk the condition hides takes no
    candidate place; stage 2 re-reads each candidate under FINAL with it, so a version
    this read keeps and FINAL replaces is not served.

    The codec's shortlist over-fetch inherits the vector multiplier (3): 1
    changed the 180-candidate set on the largest tenant (Jaccard 0.636
    against 3; 3 against itself 1.000). No
    `max_threads` pin: on a no-FINAL scan the threads follow the marks
    and a pin of 4 cost 40% (106 -> 150-183 ms). The parent
    key rides along (lazily materialised for the LIMIT rows only) so stage 2
    can key its parent-date read instead of merging the namespace. With `with_writer`
    (under Postgres) the chunk's agent and user ride along too: the parent's head is
    read by the whole identity (`_ParentHeads`).
    """
    writer = "c.agent AS agent, c.user_id AS user_id, " if with_writer else ""
    return f"""
        SELECT
            {writer}c.session_id AS session_id,
            c.chunk_index AS chunk_index,
            c.parent_memory_key AS parent_memory_key,
            cosineDistance(c.embedding, {{q:Array(Float32)}}) AS distance
        FROM loom.memory_chunks AS c
        WHERE c.org = {{org:String}}
          AND c.embedding_model = {{model:String}}
          AND c.embedding_dim > 0
          AND c.tombstoned_at IS NULL
          {agent_pred}
        ORDER BY distance ASC
        LIMIT {{chunk_limit:UInt32}}
        {vector_search_settings(limit=limit, table="loom.memory_chunks")}
    """


def _chunk_graph_sql(agent_pred: str, *, with_writer: bool = False) -> str:
    """Stage 1 over the chunk rows a graph proposed (`memory_vector_leg.chunk_candidates`):
    the scan's rows, terms and order (`_chunk_candidates_sql`), keyed to the proposed
    rows' keys (`{g_sess}`, `{g_idx}`, `{g_sha}`), each ranked by the distance the graph
    measured on the text its key names, rescored there at full precision. A chunk revised
    since its index row was written has a new key, so the old row's distance names no
    live row. It reads no vector. `agent_pred` names those chunks (`_GRAPH_CHUNKS`) to
    the reads of their parents."""
    writer = "c.agent AS agent, c.user_id AS user_id, " if with_writer else ""
    return f"""
        SELECT
            {writer}c.session_id AS session_id,
            c.chunk_index AS chunk_index,
            c.parent_memory_key AS parent_memory_key,
            transform(concat(toString(c.session_id), '\\x1f', toString(c.chunk_index),
                             '\\x1f', toString(c.content_sha256)),
                      {{g_ident:Array(String)}}, {{g_dist:Array(Float32)}}, 1.0) AS distance
        FROM loom.memory_chunks AS c
        WHERE c.org = {{org:String}}
          AND c.embedding_model = {{model:String}}
          AND c.embedding_dim > 0
          AND c.tombstoned_at IS NULL
          AND (c.session_id, c.chunk_index, c.content_sha256)
              IN arrayZip({{g_sess:Array(String)}}, {{g_idx:Array(UInt32)}},
                          {{g_sha:Array(FixedString(64))}})
          {agent_pred}
        ORDER BY distance ASC, session_id, chunk_index
        LIMIT {{chunk_limit:UInt32}}
    """


class _ParentTerms(NamedTuple):
    """The terms of a read of the chunks' parents in `loom.memory` (`_chunk_parent_state`)."""

    names: list[str]  # the org and the namespace names, which a read of the chunks takes too
    identity: list[str]  # `names`, and the agent of a private, agent-bound read
    state: list[str]  # what a parent the read serves holds


def _chunk_parent_state(q: SearchQuery, params: dict[str, Any]) -> _ParentTerms:
    """Share the fact leg's status rules without depending on a vector projection. The
    identity names the namespace (`names_key_sql`); a row the read's label scope leaves
    out is one the read would not serve, so the namespace condition is a state term."""
    from server.memory.domain.temporal_sql import served_status_sql

    names = ["org = {org:String}", names_key_sql(q, params, alias="")]
    identity = list(names)
    if q.scope == "private" and q.agent not in ("*", "-"):
        identity.append("agent = {agent:String}")
        params["agent"] = q.agent
    state = [
        "tombstoned_at IS NULL",
        served_status_sql(
            include_duplicates=q.include_duplicates,
            include_superseded=q.include_superseded,
            include_proposed=q.include_proposed,
        ),
        names_sql(q, params, alias=""),
    ]
    return _ParentTerms(names, identity, state)


# The chunks a graph proposed to stage 1, as `_chunk_parent_pred` takes them.
_GRAPH_CHUNKS = (
    "(session_id, chunk_index) IN arrayZip({g_sess:Array(String)}, {g_idx:Array(UInt32)})"
)
# The chunks stage 2's two branches name, as `_chunk_parent_pred` takes them.
_CAND_CHUNKS = (
    "(session_id, chunk_index) IN arrayZip({cand_sess:Array(String)}, {cand_idx:Array(UInt32)})"
)
_NB_CHUNKS = (
    "(session_id, chunk_index) IN arrayZip({nb_sess:Array(String)}, {nb_idx:Array(UInt32)})"
)


def _chunk_parent_pred(q: SearchQuery, params: dict[str, Any], chunks: str = "") -> str:
    """Exclude an unserved known parent on every read; retain session-only evidence.

    The parent identity keeps anonymous spellings equivalent and named writers
    and sessions distinct. Canonical rows carry status even without a vector.
    Hard tags additionally require a matching searchable parent, and excluded tags a
    parent key whose searchable rows carry none of them, among the rows within the read's
    user, session and run bounds (`read_bounds`). A pack's repositories (`repo_tags`) leave
    out a parent key that only other repositories' rows hold, and `private_tag` the key of
    a private note the read does not ask for. Both stages and neighbour windows use this
    predicate. Long point-write chunks have a synthetic session; the pool checks those
    against their current value.

    `chunks` is a predicate over `loom.memory_chunks` for a statement that
    names the chunks it reads. Only their parents can match, so the read of
    `loom.memory` is keyed to those parents' identities, in both anonymous
    spellings, and the tag tests to their keys, instead of merging every row of
    the namespace. The chunk read has no FINAL: a superset of identities excludes
    the same rows.

    Under Postgres the statements read no `loom.memory`: the leg reads the parents'
    heads beside them (`_ParentHeads`), and the predicate holds the tag tests alone: the
    required tags' semi-join and the anti-joins of the excluded keys, of the other
    repositories' and of the private notes', over the mirror's tags.
    """
    terms = _chunk_parent_state(q, params)
    parent = "" if pg.enabled() else _unserved_parent_pred(terms, chunks)
    hard = hard_tag_filter(q)
    asked = private_where(q.private_tag, params)
    if hard is None and not q.repo_tags and not asked:
        return parent
    # A key's rows the read may reach, as the fact leg bounds them: a row outside the
    # read's user, session or run decides nothing about the chunks it serves.
    reached = [*terms.identity, *read_bounds(q, params, alias="")]
    named = []
    if chunks:
        named.append(f"memory_key IN (SELECT parent_memory_key {_named_chunks(terms, chunks)})")

    def parents(kept: str, state: Sequence[str] = terms.state) -> str:
        rows = " AND ".join([*reached, *state, *named])
        return f"(SELECT memory_key FROM loom.memory_embeddings FINAL WHERE {rows} {kept})"

    if hard is not None and hard.tags:
        required = parents(f"AND {required_where(hard, params)}")
        parent += f"\nAND c.parent_memory_key IN {required}"
    if hard is not None and hard.exclude:
        # A key, not a row: the key of a row carrying one leaves every row's chunks out.
        excluded = parents(f"AND {excluded_where(hard, params)}")
        parent += f"\nAND c.parent_memory_key NOT IN {excluded}"
    if q.repo_tags:
        # One served row keeps its key's chunks: the fold tells whose each is
        # (`pool._set_chunk_rows`).
        elsewhere = parents(f"GROUP BY memory_key HAVING NOT max({SAME_REPOSITORY_SQL})")
        parent += f"\nAND c.parent_memory_key NOT IN {elsewhere}"
        params["repo_tags"] = list(q.repo_tags)
    if asked:
        # Whatever a note's status: the chunks of one replaced or on trial are in the table
        # too. One served row the read does ask for keeps its key's chunks, as above.
        served = " AND ".join([*asked, *terms.state])
        notes = parents(
            f"GROUP BY memory_key HAVING NOT (min({asked[0]}) OR max({served}))", state=()
        )
        parent += f"\nAND c.parent_memory_key NOT IN {notes}"
    return parent


def _named_chunks(terms: _ParentTerms, chunks: str) -> str:
    """The FROM and WHERE of a read of the chunks a statement names (`_chunk_parent_pred`)."""
    return f"FROM loom.memory_chunks WHERE {' AND '.join(terms.names)} AND {chunks}"


def _unserved_parent_pred(terms: _ParentTerms, chunks: str) -> str:
    """ClickHouse's exclusion of a chunk whose known parent in `loom.memory` the read
    would not serve (`_chunk_parent_pred`)."""
    known = terms.identity
    if chunks:
        known = [
            *terms.identity,
            "(agent, user_id, session_id, memory_key) IN (SELECT agent, "
            "arrayJoin(if(user_id IN ('', '-'), ['', '-'], [user_id])), "
            "arrayJoin(if(session_id IN ('', '-'), ['', '-'], [session_id])), "
            f"parent_memory_key {_named_chunks(terms, chunks)})",
        ]
    return (
        "AND (c.agent, if(c.user_id = '', '-', c.user_id), "
        "if(c.session_id = '', '-', c.session_id), c.parent_memory_key) NOT IN "
        "(SELECT agent, if(user_id = '', '-', user_id), "
        "if(session_id = '', '-', session_id), memory_key FROM loom.memory FINAL WHERE "
        + " AND ".join(known)
        + " AND NOT ("
        + " AND ".join(terms.state)
        + "))"
    )


# The joined subqueries expose their keys under names the chunk query never
# uses bare. The chunk statements filter on `session_id` / `chunk_index`; once
# a joined relation carries a column of the same name, the analyzer (26.5 and
# 26.8 alike) rejects the bare identifier as ambiguous (code 207), and every
# neighbor-window read would fail that way and fall open to no neighbors.
# Belt and braces: the joined keys are prefixed AND the chunk
# predicates are table-qualified.
# The parent-date side is one row per memory_key. `memory_embeddings` is keyed
# by (agent, user, session, key), so a key that recurs across sessions has
# many rows (hundreds for one key on a large tenant), and a bare join would
# multiply every chunk by its parent's row count (72.9x over 180 candidates):
# the stage-2 LIMIT of 90 rows then carries 31 distinct chunks.
#
# Keyed, it reads only what the statement already names. The parent side is one row per
# memory_key and the digest side one row per session_id, so a filter on the group key
# changes nothing about the max() each group returns — it only stops the read from
# merging every row of the namespace under FINAL (52k `memory_embeddings` rows for a
# 3-chunk window on the largest tenant). The candidates' parent keys come from stage 1;
# the neighbour rows' parents are not known before the read, so they come from a narrow
# primary-key read of `memory_chunks` over the neighbour windows (no FINAL: a superset
# of keys is harmless, the join is by key). Stage 2 and the separate neighbour statement
# both key their joins this way.
_PARENT_KEYS = "memory_key IN {pd_keys:Array(String)}"


def _parent_date_join(q: SearchQuery, params: dict[str, Any], keys: str) -> str:
    """The parent-date side over the parents the read serves (`names_sql`), keyed by
    `keys`, a term over `memory_key` that holds at least the parent key of every chunk the
    statement returns: the newest dates of each parent key's live rows, the classes they
    store (`provenance.chunk_class`), and whether one of them is an `external` row no
    attestation covers (`verified`), which probation reads for the chunk; a chunk whose
    parent the read finds no row of joins 0."""
    return f"""
        LEFT JOIN (
            SELECT memory_key AS pd_memory_key,
                   max(temporal_anchor) AS temporal_anchor,
                   max(valid_at) AS valid_at,
                   groupUniqArray(source_class) AS parent_classes,
                   countIf(source_class = 'external' AND verified = 0) > 0
                       AS parent_unattested_external
            FROM loom.memory_embeddings FINAL
            WHERE org = {{org:String}}
              AND {names_sql(q, params, alias="")}
              AND tombstoned_at IS NULL
              AND {keys}
            GROUP BY memory_key
        ) AS pd ON pd.pd_memory_key = c.parent_memory_key"""


def _neighbour_parent_keys(q: SearchQuery, params: dict[str, Any], windows: str) -> str:
    """The parent-date term of the neighbour rows a statement reads: the parent keys of
    the chunks `windows` names (a predicate over `loom.memory_chunks`), the namespace's
    names alone bound in `params` (`names_key_sql`)."""
    return f"""memory_key IN (
                       SELECT parent_memory_key
                       FROM loom.memory_chunks
                       WHERE org = {{org:String}}
                         AND {names_key_sql(q, params, alias="")}
                         AND {windows})"""


# The digest side, keyed by every session the statement reads (`all_sess`).
_CHUNK_SESSION_DATE_JOIN = """
        LEFT JOIN (
            SELECT session_id AS ss_session_id, max(valid_at) AS session_date
            FROM loom.session_summaries FINAL
            WHERE org = {org:String}
              AND namespace = {ns:String}
              AND tombstoned_at IS NULL
              AND valid_at IS NOT NULL
              AND session_id IN {all_sess:Array(String)}
            GROUP BY session_id
        ) AS ss ON ss.ss_session_id = c.session_id"""


# What a chunk statement selects of its parent's classes and attestation
# (`_parent_date_join`); a chunk whose parent the read finds no row of joins `[]` and 0.
_PARENT_SIDE = (
    "pd.parent_classes AS parent_classes,\n"
    "            pd.parent_unattested_external AS parent_unattested_external"
)


def _chunk_date_sql(
    q: SearchQuery,
    params: dict[str, Any],
    source: str | None = None,
    *,
    keys: str,
) -> tuple[str, str]:
    """SELECT expressions and JOIN clauses that date a verbatim chunk and carry its parent
    side: the classes its parent key's live rows store (`parent_classes`) and whether one of
    them is an `external` row no attestation covers (`parent_unattested_external`), `[]` and
    0 for a chunk whose parent the read finds no row of.

    `session` (default): the conversation date — the session digest's
    `valid_at`, which the ingest set from `observation_date` — with the parent
    fact's event anchor as the fallback for sessions that have no digest.
    `parent`: the parent fact's event anchor only.
    Both return the epoch sentinel for undated rows; `_iso_date` maps it to
    ''. The clauses use the `org` / `ns` query parameters every chunk query
    already binds, and bind the namespace condition of the parents' read in `params`.
    Both sides are keyed: the parent side by `keys` (`_parent_date_join`), the digest
    side by the sessions in `all_sess`, which the caller binds.

    Under Postgres the parent's dates, classes and attestation come from its key's heads
    (`_ParentHeads.fill`), so the statement joins no parent side (`keys` goes unused) and
    selects the session digest's date alone, as `session_date` (empty under `parent`).
    """
    if source is None:
        source = str(settings.memory_search_chunk_date_source)
    if pg.enabled():
        if source == "parent":
            return "'' AS session_date", ""
        return (
            "toString(coalesce(ss.session_date, toDateTime(0))) AS session_date",
            _CHUNK_SESSION_DATE_JOIN,
        )
    pd_join = _parent_date_join(q, params, keys)
    if source == "parent":
        select = (
            "toString(coalesce(pd.temporal_anchor, toDateTime(0))) AS temporal_anchor,\n"
            "            toString(coalesce(pd.valid_at, toDateTime(0))) AS valid_at,\n"
            f"            {_PARENT_SIDE}"
        )
        return select, pd_join
    select = (
        "toString(coalesce(ss.session_date, pd.temporal_anchor, toDateTime(0)))"
        " AS temporal_anchor,\n"
        "            toString(coalesce(ss.session_date, pd.valid_at, toDateTime(0)))"
        " AS valid_at,\n"
        f"            {_PARENT_SIDE}"
    )
    return select, _CHUNK_SESSION_DATE_JOIN + pd_join


def _chunk_query_tokens(s: str) -> set[str]:
    """Lowercased alpha-only tokens of length >= 3 (skips stopword-grade
    tokens); the chunk leg's density signal and its "does the query carry
    words at all" test for neighbour expansion."""
    out: set[str] = set()
    cur: list[str] = []
    for ch_ in s.lower():
        if ch_.isalpha():
            cur.append(ch_)
        else:
            if len(cur) >= 3:
                out.add("".join(cur))
            cur = []
    if len(cur) >= 3:
        out.add("".join(cur))
    return out


# How many of stage 1's best distinct chunks get their ±1
# window read in the same statement as the re-read. The anchors are the top
# three rows stage 2 returns; stage 2 keeps stage 1's order, so its top three
# are the first three of stage 1's distinct identities that survive FINAL.
# Reading windows for six covers up to three collapsed or tombstoned
# versions ahead of them; an anchor outside the six falls back to the
# separate neighbour statement (correct, one round trip slower).
_CHUNK_ANCHOR_PREFETCH = 6


def _chunk_anchor_prefetch(candidates: list[dict[str, Any]]) -> list[tuple[str, int]]:
    """The first `_CHUNK_ANCHOR_PREFETCH` distinct (session, index) pairs of
    stage 1 in stage 2's order (distance, session, index)."""
    best: dict[tuple[str, int], float] = {}
    for r in candidates:
        key = (str(r["session_id"]), int(r["chunk_index"]))
        d = float(r.get("distance") or 0.0)
        if key not in best or d < best[key]:
            best[key] = d
    ordered = sorted(best.items(), key=lambda kv: (kv[1], kv[0][0], kv[0][1]))
    return [k for k, _d in ordered[:_CHUNK_ANCHOR_PREFETCH]]


def _chunk_window_idents(anchors: list[tuple[str, int]]) -> list[tuple[str, int]]:
    """(session, idx-1..idx+1) for every anchor, deduplicated, index >= 0."""
    out: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for sess, idx in anchors:
        for i in range(max(0, idx - 1), idx + 2):
            if (sess, i) not in seen:
                seen.add((sess, i))
                out.append((sess, i))
    return out


def _chunk_stage2_one_trip_sql(
    *,
    cand_pred: str,
    nb_pred: str,
    overlap_join: str,
    overlap_count_select: str,
    distance_select: str,
    date_select: str,
    date_join: str,
    neighbors: bool,
) -> str:
    """Stage 2 of the chunk leg in one round trip.

    Two primary-key reads of `memory_chunks FINAL` in one statement, each scoped by
    its predicate (`cand_pred`, `nb_pred`), which carries the namespace condition: the
    candidate re-read (stage 1's identities, distance looked up by identity,
    the entity-overlap join and the LIMIT) and, when the query carries words, the
    ±1 windows of stage 1's best chunks with their exact `cosineDistance` —
    the 6 KB vector is read for those few rows only, never for the
    candidates' granules. The date joins sit outside the union so both
    branches are dated the same way; they are keyed (see
    `_parent_date_join`) so nothing merges the namespace. Plain
    WHERE under FINAL; `use_skip_indexes = 0` because both reads are
    primary-key lookups.

    `optimize_move_to_prewhere_if_final = 1` lets the planner move the
    sorting-key predicates (org, namespace, the identity IN lists,
    `memory_key IN`, `session_id IN`) ahead of the wide columns; ClickHouse
    moves nothing else under FINAL (`embedding_model`, `tombstoned_at`,
    `embedding_dim` stay in WHERE, checked by EXPLAIN), and every version of
    a row shares its key, so the FINAL collapse sees the same rows. Without
    it a FINAL read materialises the whole granule: the window branch read
    55 MB of `embedding` for 18 chunks, 5.5 MB with it; the statement 66 →
    17 MB. The fact leg's identity PREWHERE is the same move written by hand.
    """
    identity = """
              WHERE c.org = {org:String}
                AND c.embedding_model = {model:String}
                AND c.embedding_dim > 0
                AND c.tombstoned_at IS NULL
                """
    cand_branch = f"""
            (SELECT
                c.namespace AS namespace,
                c.agent AS agent,
                c.user_id AS user_id,
                c.session_id AS session_id,
                c.chunk_index AS chunk_index,
                c.content_sha256 AS content_sha256,
                c.created_at AS created_at,
                c.parent_memory_key AS parent_memory_key,
                c.source_url AS source_url,
                c.label_set_id AS label_set_id,
                c.reach_removed AS reach_removed,
                c.content AS content,
                {distance_select} AS distance,
                {overlap_count_select} AS entity_overlap_count,
                0 AS is_neighbor
            FROM loom.memory_chunks AS c FINAL
            {overlap_join}
            {identity}{cand_pred}
                AND (c.session_id, c.chunk_index) IN arrayZip({{cand_sess:Array(String)}}, {{cand_idx:Array(UInt32)}})
            ORDER BY distance ASC, c.session_id ASC, c.chunk_index ASC,
                     c.created_at DESC, c.content_sha256 ASC
            LIMIT {{chunk_limit:UInt32}})"""
    nb_branch = ""
    if neighbors:
        nb_branch = f"""
            UNION ALL
            (SELECT
                c.namespace AS namespace,
                c.agent AS agent,
                c.user_id AS user_id,
                c.session_id AS session_id,
                c.chunk_index AS chunk_index,
                c.content_sha256 AS content_sha256,
                c.created_at AS created_at,
                c.parent_memory_key AS parent_memory_key,
                c.source_url AS source_url,
                c.label_set_id AS label_set_id,
                c.reach_removed AS reach_removed,
                c.content AS content,
                cosineDistance(c.embedding, {{q:Array(Float32)}}) AS distance,
                0 AS entity_overlap_count,
                1 AS is_neighbor
            FROM loom.memory_chunks AS c FINAL
            {identity}{nb_pred}
                AND (c.session_id, c.chunk_index) IN arrayZip({{nb_sess:Array(String)}}, {{nb_idx:Array(UInt32)}}))"""
    return f"""
        SELECT
            concat('chunk:', toString(c.session_id),
                   ':', toString(c.chunk_index)) AS memory_key,
            'episodic' AS memory_type,
            substring(c.content, 1, 1200) AS content_excerpt,
            c.content AS content_full,
            c.namespace AS namespace,
            c.agent AS agent,
            c.user_id AS user_id,
            c.session_id AS session_id,
            c.chunk_index AS chunk_index,
            c.content_sha256 AS content_sha256,
            c.created_at AS created_at,
            c.parent_memory_key AS parent_memory_key,
            c.source_url AS source_url,
            c.label_set_id AS label_set_id,
            c.reach_removed AS reach_removed,
            c.distance AS distance,
            c.entity_overlap_count AS entity_overlap_count,
            c.is_neighbor AS is_neighbor,
            {date_select}
        FROM (
            {cand_branch}
            {nb_branch}
        ) AS c
        {date_join}
        SETTINGS use_skip_indexes = 0, optimize_move_to_prewhere_if_final = 1
    """


def _chunk_row_sha(r: dict[str, Any]) -> str:
    v = r.get("content_sha256")
    if isinstance(v, bytes | bytearray):
        return bytes(v).decode("ascii", "replace")
    return str(v or "")


def _chunk_row_age(r: dict[str, Any]) -> float:
    """Negative creation time, so a sort ascending puts the newest first;
    0.0 for a row without one (the stub clients)."""
    v = r.get("created_at")
    if v is None or v == "":
        return 0.0
    if hasattr(v, "timestamp"):
        return -float(v.timestamp())
    try:
        return -float(v)
    except (TypeError, ValueError):
        return 0.0


def _chunk_stage2_order(r: dict[str, Any]) -> tuple[float, str, int, float, str]:
    """The candidate branch's order (`ORDER BY distance, session_id,
    chunk_index`), applied in Python to the union's candidate rows so the
    anchor choice and the parent-boost ranking see the rows in that order —
    completed with the newest version first (`created_at DESC`, the table's
    own ReplacingMergeTree rule) and the row's `content_sha256`, the last
    column of the sorting key. Two stored versions of one chunk (same
    identity, different content) share distance, session and index; without
    the tie-breakers their order, and which of them falls on the LIMIT
    boundary, is the sort's plan-dependent order. The same total order as
    `hit_sort_key`, applied to the version.
    """
    return (
        float(r.get("distance") or 0.0),
        str(r.get("session_id") or ""),
        int(r.get("chunk_index") or 0),
        _chunk_row_age(r),
        _chunk_row_sha(r),
    )


async def _chunk_query(ch: _CHClient, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """One chunk-leg statement under the fresh-part retry. The leg catches
    its own errors to fail open, so the retry has to run inside it: only a
    code 10 that outlives the retries, or any other error, degrades the leg."""
    return await _call_retrying_empty_block(lambda: ch.query_all(sql, params=params), leg="chunk")


# A chunk's parent as `_chunk_parent_pred` matches it: (agent, user_id, session_id,
# parent key), a blank user or session read as '-'.
_Parent = tuple[str, str, str, str]


def _dash(value: Any) -> str:
    text = str(value or "")
    return "-" if text in ("", "-") else text


def _parent_of(r: dict[str, Any]) -> _Parent:
    return (
        str(r.get("agent") or ""),
        _dash(r.get("user_id")),
        _dash(r.get("session_id")),
        str(r.get("parent_memory_key") or ""),
    )


def _spellings(value: str) -> tuple[str, ...]:
    """Both stored spellings of an anonymous user or session."""
    return ("", "-") if value == "-" else (value,)


def _stored(parent: _Parent) -> list[tuple[str, str, str, str]]:
    """The keys a head of `parent` may be stored under."""
    agent, user, session, key = parent
    return [(agent, u, s, key) for u in _spellings(user) for s in _spellings(session)]


def _ch_text(value: Any) -> str:
    """A head's date as ClickHouse prints a DateTime; '' for none."""
    return to_naive_utc_second(value).strftime("%Y-%m-%d %H:%M:%S") if value else ""


_UNREAD = pg_memory.KeyHeads(None, None, (), False)


class _ParentHeads:
    """Under Postgres, what the heads say of the chunks' parents, each read once a search.
    They decide what `NOT IN loom.memory FINAL` decides on ClickHouse, by the parent's
    whole identity: a chunk whose parent has a head the read would not serve is dropped,
    and one whose parent has none (session-only evidence, a memory.set chunk) stays. A
    chunk takes the classes of its parent key's live heads under any identity, whether one
    of them is an `external` head no attestation covers, and, when its session has no
    digest, their newest dates, as ClickHouse's parent-date join gives them."""

    def __init__(self, q: SearchQuery) -> None:
        self._q = q
        self._statuses = served_statuses(
            include_duplicates=q.include_duplicates,
            include_superseded=q.include_superseded,
            include_proposed=q.include_proposed,
        )
        self._served: dict[_Parent, bool] = {}
        self._keys: dict[str, pg_memory.KeyHeads] = {}

    async def keep(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """`rows` less those of an unserved parent, reading only the parents not read yet."""
        new = sorted({_parent_of(r) for r in rows} - self._served.keys())
        if new:
            await self._read_heads(new)
        return [r for r in rows if self._served[_parent_of(r)]]

    async def _read_heads(self, parents: Sequence[_Parent]) -> None:
        keys = [k for p in parents if p[3] for k in _stored(p)]
        new_keys = sorted({p[3] for p in parents if p[3]} - self._keys.keys())
        read = await pg_memory.parent_heads(self._q.org, self._q.namespace, keys, new_keys)
        for parent in parents:
            found = [read.heads[k] for k in _stored(parent) if k in read.heads]
            self._served[parent] = all(not h.deleted and h.status in self._statuses for h in found)
        for key in new_keys:
            self._keys[key] = read.key_heads.get(key, _UNREAD)

    def fill(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """`rows` (already kept) with their parent key's `parent_classes` and
        `parent_unattested_external`, and their `temporal_anchor` and `valid_at`: the
        session digest's date, else their parent key's, as ClickHouse's parent and date
        joins give them."""
        for r in rows:
            parent = self._keys.get(str(r.get("parent_memory_key") or ""), _UNREAD)
            r["parent_classes"] = list(parent.classes)
            r["parent_unattested_external"] = parent.unattested_external
            session = _iso_date(str(r.get("session_date") or ""))
            if session:
                r["temporal_anchor"] = r["valid_at"] = session
                continue
            r["temporal_anchor"] = _ch_text(parent.temporal_anchor)
            r["valid_at"] = _ch_text(parent.valid_at)
        return rows


def _heads_read_failed(dropped: str, e: Exception) -> None:
    degradations.partial("memory.search", dropped, e)
    log.warning("chunk leg: parent heads read failed, %s: %s", dropped, e)


async def _stage_one(
    ch: _CHClient,
    heads: _ParentHeads | None,
    pred: str,
    params: dict[str, Any],
    graph: tuple[ChunkPlan, str] | None = None,
) -> list[dict[str, Any]]:
    """Stage 1's candidates, at most its LIMIT.

    With `graph`, the plan whose graph proposed chunks and the predicate that names them
    to their parents' reads, stage 1 ranks those chunks (`_graph_stage_one`), and the
    scan below serves only when their page comes back short while the graph had more to
    give.

    Under Postgres (`heads`) the statement does not drop unserved parents' chunks, so the
    leg drops them after it. While fewer than LIMIT remain, stage 1 runs again at double
    its last LIMIT, reading only the new parents' heads, until a run comes back short
    (the scope has no more chunks) or LIMIT reaches 8 times the first: each run scans the
    scope's chunks, and a scope whose best chunks are mostly under retired parents would
    otherwise be read whole. A failed head read drops the leg (`chunk_leg_dropped`)."""
    want = limit = int(params["chunk_limit"])
    if graph is not None:
        found = await _graph_stage_one(ch, heads, graph, params)
        if found is not None:
            return found
    if heads is None:
        return await _chunk_query(ch, _chunk_candidates_sql(limit, pred), params)
    while True:
        rows = await _chunk_query(
            ch,
            _chunk_candidates_sql(limit, pred, with_writer=True),
            {**params, "chunk_limit": limit},
        )
        try:
            kept = await heads.keep(rows)
        except Exception as e:  # noqa: BLE001 — the fact leg answers without the chunk rows
            _heads_read_failed("chunk_leg_dropped", e)
            return []
        if len(kept) >= want or len(rows) < limit or limit >= 8 * want:
            return kept[:want]
        limit *= 2


async def _graph_stage_one(
    ch: _CHClient,
    heads: _ParentHeads | None,
    graph: tuple[ChunkPlan, str],
    params: dict[str, Any],
) -> list[dict[str, Any]] | None:
    """Stage 1 over the chunks the graph proposed (`_chunk_graph_sql`), at most its
    LIMIT; None when the page is short of it while the graph gave every candidate asked
    for, so more chunks lie past them: the scan reads it again. Under Postgres the
    statement reads up to 8 times its LIMIT, the scan's widest, before the unserved
    parents' chunks are dropped."""
    plan, pred = graph
    chunks = plan.chunks or ()
    if not chunks:
        return []
    want = int(params["chunk_limit"])
    sessions, indexes, shas, distances = zip(*chunks, strict=True)
    keyed = {
        **params,
        "chunk_limit": want if heads is None else 8 * want,
        "g_sess": list(sessions),
        "g_idx": list(indexes),
        "g_sha": list(shas),
        "g_ident": [f"{s}\x1f{i}\x1f{sha}" for s, i, sha, _d in chunks],
        "g_dist": list(distances),
    }
    rows = await _chunk_query(ch, _chunk_graph_sql(pred, with_writer=heads is not None), keyed)
    if heads is not None:
        try:
            rows = await heads.keep(rows)
        except Exception as e:  # noqa: BLE001 — the fact leg answers without the chunk rows
            _heads_read_failed("chunk_leg_dropped", e)
            return []
    if len(rows) < want and plan.full:
        return None
    return rows[:want]


async def _kept_by_heads(
    heads: _ParentHeads | None, rows: list[dict[str, Any]], dropped: str
) -> list[dict[str, Any]]:
    """Under Postgres (`heads`), `rows` less those of an unserved parent, dated and with
    their parent's classes; on ClickHouse their statement did all three. A failed read
    drops every row, noted as `dropped` in the search's `degraded`."""
    if heads is None:
        return rows
    try:
        return heads.fill(await heads.keep(rows))
    except Exception as e:  # noqa: BLE001 — the fact leg answers without the chunk rows
        _heads_read_failed(dropped, e)
        return []


def _chunk_identity_pred(q: SearchQuery, params: dict[str, Any]) -> str:
    """The chunk leg's identity terms (both stages carry them), binding their
    parameters into `params`: the namespace condition (`names_sql`) first. Per-agent and
    per-user scoping mirror
    `_build_where` ('*'/'-' = deliberate cross-agent read; no user = every
    user); run scope reads a run's own passages. The session bound of the read (an own_session read scope, or
    the caller's session pick) holds here as on the fact leg; session_id
    leads the chunk table's sort key after the namespace, so it also prunes
    the scan."""
    terms = [f"AND {names_sql(q, params, alias='c')}"]
    if q.scope == "private" and q.agent not in ("*", "-"):
        terms.append("AND c.agent = {agent:String}")
        params["agent"] = q.agent
    # A user-bounded read (read_scope own_user, a pinned token, a user filter) reads only
    # chunks stamped with that user; chunks stamped '-' are excluded (fail closed).
    terms += [f"AND {bound}" for bound in read_bounds(q, params, alias="c")]
    return "\n          ".join(terms)


def _chunk_overlap_join(q: SearchQuery, chunk_params: dict[str, Any]) -> tuple[str, str]:
    """The entity-overlap LEFT JOIN and the count it selects, or ('', '0') with
    no entity filter.

    entity_overlap_count MUST come from a non-correlated LEFT JOIN keyed on
    memory_key: a correlated scalar subquery raises Code 48 NOT_IMPLEMENTED
    (CH can't decorrelate it). Parent rows are FINAL-collapsed pre-JOIN so
    each parent contributes one count."""
    if not q.entity_filter:
        return "", "0"
    # The entities a parent shares with the filter: a cluster's names count once.
    chunk_params["ent_groups"] = q.entity_groups_lower()
    overlap_join = f"""
            LEFT JOIN (
                SELECT memory_key,
                       arrayCount(g -> hasAny(entities, g),
                                  {{ent_groups:Array(Array(String))}})
                           AS entity_overlap_count
                FROM loom.memory_embeddings FINAL
                WHERE org = {{org:String}}
                  AND {names_sql(q, chunk_params, alias="")}
                  AND tombstoned_at IS NULL
            ) AS eo ON eo.memory_key = c.parent_memory_key
        """
    return overlap_join, "ifNull(eo.entity_overlap_count, 0)"


def _chunk_parent_boosts(rows: list[dict[str, Any]]) -> dict[str, float]:
    """Rank parents with entity overlap by count desc; assign boosts by rank."""
    parents_by_count: dict[str, int] = {}
    for r in rows:
        pk = r.get("parent_memory_key") or ""
        cnt = int(r.get("entity_overlap_count") or 0)
        if cnt > 0 and pk:
            parents_by_count[pk] = max(parents_by_count.get(pk, 0), cnt)
    ranked_parents = sorted(parents_by_count.items(), key=lambda kv: -kv[1])
    parent_boost: dict[str, float] = {}
    for i, (pk, _cnt) in enumerate(ranked_parents):
        if i >= len(_ENTITY_RANK_BOOSTS):
            break
        parent_boost[pk] = _ENTITY_RANK_BOOSTS[i]
    return parent_boost


def _chunk_primary_hit(
    r: dict[str, Any],
    q: SearchQuery,
    q_tokens: set[str],
    q_tokens_all: set[str],
    *,
    boost: float,
    parity: bool,
    alpha: float,
) -> SearchHit:
    """One stage-2 chunk row as a hit: cosine, the parent's entity boost, a
    capped token-density bonus and (under hybrid parity) a lexical score."""
    # Token-density bonus, capped so it can't outweigh cosine.
    token_overlap = len(q_tokens & _chunk_query_tokens(r.get("content_full") or ""))
    density_bonus = min(0.10, 0.02 * token_overlap)
    distance = float(r["distance"])
    _lex = 0.0
    if parity and q_tokens_all:
        _full = (r.get("content_full") or "").lower()
        _lex = sum(1 for t in q_tokens_all if t in _full) / float(len(q_tokens_all))
    rank_score = chunk_rank_score(
        distance, boost, density_bonus, lexical=_lex, alpha=alpha, parity=parity
    )
    # Trim the excerpt to the query-relevant turn(s); ranking already
    # scored content_full above, so this is display-only.
    return SearchHit(
        memory_key=r["memory_key"],
        memory_type=str(r["memory_type"]),
        content_excerpt=trim_chunk_excerpt(r["content_excerpt"], q.query_text or ""),
        distance=distance,
        rank_score=rank_score,
        temporal_anchor=_iso_date(str(r.get("temporal_anchor", ""))),
        temporal_confidence=float(r.get("temporal_confidence") or 0.0),
        valid_at=_iso_date(str(r.get("valid_at", ""))),
        source="chunk",
        parent_memory_key=str(r.get("parent_memory_key") or ""),
        session_id=str(r.get("session_id") or ""),
        identity=row_identity(r),
        row_namespace=row_namespace(r),
        label=row_label(r),
        chunk_sha256=_chunk_row_sha(r),
        source_class=chunk_class(r),
        repeats_unattested_external=bool(r.get("parent_unattested_external")),
        score_components={
            "semantic": max(0.0, 1.0 - distance),
            "chunk_parent_boost": float(boost),
            "token_density": float(density_bonus),
            "rank_score": float(rank_score),
        },
    )


def _chunk_anchor_keys(rows: list[dict[str, Any]]) -> list[tuple[str, int]]:
    """The (session, index) of the top-3 anchors whose ±1 neighbours are pulled
    in. The same anchor can surface more than once (one row per parent fact);
    one window per distinct (session, index) — a repeated OR arm is a
    repeated scan for the same rows."""
    anchor_keys: list[tuple[str, int]] = []
    for r in rows[:3]:
        sess = str(r.get("session_id") or "")
        idx = int(r.get("chunk_index") or 0)
        if sess and (sess, idx) not in anchor_keys:
            anchor_keys.append((sess, idx))
    return anchor_keys


async def _chunk_anchor_windows(
    ch: _CHClient,
    anchor_keys: list[tuple[str, int]],
    *,
    prefetched: list[tuple[str, int]],
    window_rows: list[dict[str, Any]],
    q: SearchQuery,
    chunk_params: dict[str, Any],
    heads: _ParentHeads | None = None,
) -> list[dict[str, Any]]:
    """The neighbour rows of the chosen anchors. The windows of stage 1's best
    chunks came back with the re-read; an anchor the prefetch did not cover
    (more than three of stage 1's best collapsed under FINAL) reads its window
    in a separate statement. Under Postgres (`heads`) the rows of an unserved parent
    are dropped then, in one read of the parents not read yet."""
    covered = [a for a in anchor_keys if a in prefetched]
    fallback_anchors = [a for a in anchor_keys if a not in prefetched]
    wanted = set(_chunk_window_idents(covered))
    neighbor_rows = [
        r
        for r in window_rows
        if (str(r.get("session_id") or ""), int(r.get("chunk_index") or 0)) in wanted
    ]
    if fallback_anchors:
        neighbor_sql, neighbor_params = _chunk_neighbor_sql(
            fallback_anchors, q=q, base_params=chunk_params
        )
        try:
            neighbor_rows.extend(await _chunk_query(ch, neighbor_sql, neighbor_params))
        except Exception as e:  # noqa: BLE001 — neighbour chunks are optional context around the hits
            degradations.partial("memory.search", "chunk_windows_dropped", e)
            log.warning("chunk leg: neighbour window read failed (served without): %s", e)
    return await _kept_by_heads(heads, neighbor_rows, "chunk_windows_dropped")


def _chunk_neighbor_hit(r: dict[str, Any], q: SearchQuery, q_tokens: set[str]) -> SearchHit:
    """A neighbour chunk as a hit: cosine + density only (no entity boost), so
    neighbours rank below the anchors they were pulled in by."""
    overlap = len(q_tokens & _chunk_query_tokens(r.get("content_full") or ""))
    density_bonus = min(0.10, 0.02 * overlap)
    distance = float(r["distance"])
    rank_score = (1.0 - distance) + density_bonus
    return SearchHit(
        memory_key=r["memory_key"],
        memory_type=str(r["memory_type"]),
        content_excerpt=trim_chunk_excerpt(r["content_excerpt"], q.query_text or ""),
        distance=distance,
        rank_score=rank_score,
        temporal_anchor=_iso_date(str(r.get("temporal_anchor", ""))),
        temporal_confidence=float(r.get("temporal_confidence") or 0.0),
        valid_at=_iso_date(str(r.get("valid_at", ""))),
        source="chunk",
        parent_memory_key=str(r.get("parent_memory_key") or ""),
        session_id=str(r.get("session_id") or ""),
        identity=row_identity(r),
        row_namespace=row_namespace(r),
        label=row_label(r),
        chunk_sha256=_chunk_row_sha(r),
        source_class=chunk_class(r),
        repeats_unattested_external=bool(r.get("parent_unattested_external")),
        score_components={
            "semantic": max(0.0, 1.0 - distance),
            "token_density": float(density_bonus),
            "rank_score": float(rank_score),
        },
    )


def _chunk_primary_hits(
    rows: list[dict[str, Any]], q: SearchQuery, q_tokens: set[str]
) -> list[SearchHit]:
    """Stage 2's rows as hits in rank order: each row's cosine, its parent's entity boost
    (`_chunk_parent_boosts`), its token density and, under the lexical modes, its lexical
    score (`_chunk_primary_hit`)."""
    parent_boost = _chunk_parent_boosts(rows)

    _parity = q.search_mode in ("lexical", "hybrid", "bm25_hybrid", "rrf")
    # Digit runs (PR/issue/test numbers) count as tokens for
    # the parity score: the alpha-only tokenizer `_chunk_query_tokens` drops them, so a
    # chunk that cites "107585" would get no credit while the fact leg pins the number.
    q_tokens_all = q_tokens | set(re.findall(r"\d{4,}", q.query_text or ""))
    _alpha = float(q.alpha or 0.5)

    primary_hits = [
        _chunk_primary_hit(
            r,
            q,
            q_tokens,
            q_tokens_all,
            boost=parent_boost.get(r.get("parent_memory_key") or "", 0.0),
            parity=_parity,
            alpha=_alpha,
        )
        for r in rows
    ]
    primary_hits.sort(key=hit_sort_key)
    return primary_hits


async def _search_memory_chunks(
    ch: _CHClient,
    q: SearchQuery,
    parent_params: dict[str, Any],
) -> list[SearchHit]:
    """Cosine + rank-decayed entity-overlap boost + neighbor expansion.

    The verbatim-chunks layer is a parallel retrieval source: extracted facts
    come from memory_embeddings, raw chunks from here. Three signals stack:
      1. Cosine to query (base rank).
      2. Rank-decayed entity-overlap boost (parents ranked by overlap count,
         magnitudes from _ENTITY_RANK_BOOSTS; rank 5+ gets nothing).
      3. Neighbor expansion: top anchors pull their chunk_index ±1 neighbors
         so multi-chunk passages stay together, re-ranked by token density.

    Returns hits with memory_key prefix 'chunk:{session}:{idx}'. Empty on
    empty table, or on a CH error that outlives the fresh-part retry.
    """
    chunk_params = {
        "q": parent_params["q"],
        "org": q.org,
        "ns": q.namespace,
        "model": q.embedding_model,
        # Over-fetch for anchors + neighbor-expansion headroom.
        "chunk_limit": min(200, int(q.top_k) * 3),
    }
    # Identity terms here; the read's tag filter and served statuses
    # are carried through the parent row.
    identity_pred = _chunk_identity_pred(q, chunk_params)

    def scoped(chunks: str = "") -> str:
        """The leg's identity and parent predicates, for a statement reading `chunks`."""
        return f"{identity_pred}\n          {_chunk_parent_pred(q, chunk_params, chunks)}"

    stage1_pred = scoped()  # binds the predicates' parameters before the stages copy them
    graph_pred = scoped(_GRAPH_CHUNKS)
    overlap_join, overlap_count_select = _chunk_overlap_join(q, chunk_params)

    # Two stages. Stage 1 is the shape the codes-first read accepts
    # (bare ORDER BY cosineDistance LIMIT, no FINAL, no JOIN) and returns only
    # chunk identities; stage 2 is the full query below restricted to those
    # identities — a primary-key lookup under FINAL with skip indexes off, so
    # every version of a candidate is seen and collapses properly. A single
    # query that joined the parent dates between the vector read and the LIMIT
    # could not take the codes-first read: a full-precision scan of every
    # chunk in the namespace on every search.

    q_tokens = _chunk_query_tokens(q.query_text or "")
    stage1_params = {
        **chunk_params,
        # Over-fetch so versions that collapse in stage 2 leave >= n rows.
        "chunk_limit": int(chunk_params["chunk_limit"]) * 2,
    }
    heads = _ParentHeads(q) if pg.enabled() else None
    try:
        plan = await chunk_candidates(q, int(stage1_params["chunk_limit"]), ch=ch)
        graph = None if plan.chunks is None else (plan, graph_pred)
        candidates = await _stage_one(ch, heads, stage1_pred, stage1_params, graph)
    except Exception as err:  # the fact leg answers without the chunk plane
        degradations.partial("memory.search", "chunk_leg_dropped", err)
        log.exception(
            "chunk plane query failed; degrading to fact-only retrieval "
            "(namespace=%s entity_filter=%s stage=candidates)",
            q.namespace,
            bool(q.entity_filter),
        )
        return []
    # Only rows carrying a chunk identity are candidates; anything else
    # (a stub, a malformed row) is ignored rather than raised on.
    candidates = [
        r
        for r in candidates
        if r.get("session_id") not in (None, "") and r.get("chunk_index") is not None
    ]
    if not candidates:
        return []
    chunk_params["cand_sess"] = [str(r["session_id"]) for r in candidates]
    chunk_params["cand_idx"] = [int(r["chunk_index"]) for r in candidates]
    # Stage 2 never touches `c.embedding` for a candidate. Stage 1 already
    # paid for every candidate's distance; stage 2 looks it up by chunk
    # identity instead of re-reading a 6 KB vector per row of every
    # granule the candidates land in (568 MB → the content column only on
    # a 100k-chunk namespace). 1.0 is the fallback for a row the lookup
    # misses, which the identity IN makes impossible.
    chunk_params["cand_ident"] = [
        f"{r['session_id']}\x1f{int(r['chunk_index'])}" for r in candidates
    ]
    chunk_params["cand_dist"] = [float(r.get("distance") or 0.0) for r in candidates]
    distance_select = (
        "transform(concat(toString(c.session_id), '\\x1f', toString(c.chunk_index)), "
        "{cand_ident:Array(String)}, {cand_dist:Array(Float32)}, 1.0)"
    )

    # Stage 2 is one round trip: the candidate re-read, the ±1 windows of
    # stage 1's best chunks and the keyed date reads ride in one statement.
    # A chunk is dated by the conversation it was said in:
    # the session digest's valid_at is the observation date the ingest was
    # given, so the reader resolves "yesterday" against the right day. The
    # parent fact's event anchor is the fallback (older ingests with no
    # digest); orphan chunks (no digest, no parent) get NULL → empty.
    # Neighbour expansion only happens for a query that carries words
    # (the density signal needs them); without them the union has one
    # branch and the date reads are keyed by the candidates alone.
    neighbors = bool(q_tokens)
    windows: list[tuple[str, int]] = []
    prefetched: list[tuple[str, int]] = []
    if neighbors:
        prefetched = _chunk_anchor_prefetch(candidates)
        windows = _chunk_window_idents(prefetched)
        chunk_params["nb_sess"] = [sess for sess, _i in windows]
        chunk_params["nb_idx"] = [i for _sess, i in windows]
    if heads is None:  # under Postgres the parents' dates come from their heads
        chunk_params["pd_keys"] = sorted({r.get("parent_memory_key") or "" for r in candidates})
    chunk_params["all_sess"] = sorted(
        set(chunk_params["cand_sess"]) | {sess for sess, _i in windows}
    )
    # The candidates' parent keys, or a window row's.
    keys = _PARENT_KEYS
    if neighbors:
        nb_keys = _neighbour_parent_keys(q, chunk_params, _NB_CHUNKS)
        keys = f"({_PARENT_KEYS} OR {nb_keys})"
    date_select, date_join = _chunk_date_sql(q, chunk_params, keys=keys)
    sql = _chunk_stage2_one_trip_sql(
        cand_pred=scoped(_CAND_CHUNKS),
        nb_pred=scoped(_NB_CHUNKS),
        overlap_join=overlap_join,
        overlap_count_select=overlap_count_select,
        distance_select=distance_select,
        date_select=date_select,
        date_join=date_join,
        neighbors=neighbors,
    )
    try:
        rows = await _chunk_query(ch, sql, chunk_params)
    except Exception as err:  # the fact leg answers without the chunk plane
        degradations.partial("memory.search", "chunk_leg_dropped", err)
        # Degrade to fact-only retrieval rather than 500'ing the query, but
        # log it — a silently-disabled chunk plane must leave a trace.
        log.exception(
            "chunk plane query failed; degrading to fact-only retrieval "
            "(namespace=%s entity_filter=%s)",
            q.namespace,
            bool(q.entity_filter),
        )
        return []
    # The union comes back unordered; the candidate rows take their
    # distance order, the window rows wait for the anchors below.
    window_rows = sorted(
        (r for r in rows if int(r.get("is_neighbor") or 0)), key=_chunk_stage2_order
    )
    rows = sorted((r for r in rows if not int(r.get("is_neighbor") or 0)), key=_chunk_stage2_order)
    # Under Postgres the candidates' parents were read after stage 1; the window rows are
    # judged after the windows are read.
    rows = await _kept_by_heads(heads, rows, "chunk_leg_dropped")
    if not rows:
        return []

    primary_hits = _chunk_primary_hits(rows, q, q_tokens)

    # Neighbor expansion: for the top-3 anchors, fetch ±1 chunk_index
    # neighbors from the same session, ranked below their anchor.
    if not primary_hits or not q_tokens:
        return _served(primary_hits, rows, int(q.top_k))

    anchor_keys = _chunk_anchor_keys(rows)
    if not anchor_keys:
        return _served(primary_hits, rows, int(q.top_k))
    neighbor_rows = await _chunk_anchor_windows(
        ch,
        anchor_keys,
        prefetched=prefetched,
        window_rows=window_rows,
        q=q,
        chunk_params=chunk_params,
        heads=heads,
    )
    seen_keys = {h.memory_key for h in primary_hits}
    for r in neighbor_rows:
        mk = r["memory_key"]
        if mk in seen_keys:
            continue
        seen_keys.add(mk)
        primary_hits.append(_chunk_neighbor_hit(r, q, q_tokens))

    primary_hits.sort(key=hit_sort_key)
    return _served(primary_hits, [*rows, *neighbor_rows], int(q.top_k) * 3)


def _served(hits: list[SearchHit], rows: list[dict[str, Any]], n: int) -> list[SearchHit]:
    """The first `n` hits whose chunk text does not read as high. A chunk written
    as one has no vector and never gets here; this holds back one an earlier build embedded.
    Every embedded version of a key the read returned is checked: a hit is held back when
    any of them reads as high, whichever one the hit came from. The run's record takes the
    namespace and label columns of each hit kept: memory.ask can hand the model a chunk
    its results leave out, which no receipt then names."""
    versions: dict[str, list[str]] = {}
    for r in rows:
        versions.setdefault(str(r["memory_key"]), []).append(str(r["content_full"]))
    served: list[SearchHit] = []
    for hit in hits:
        if len(served) >= n:
            break
        if not any(reads_high(text) for text in versions[hit.memory_key]):
            served.append(hit)
            label = hit.label
            request_work.note_served_row(
                hit.row_namespace,
                label_set_id=None if label is None else label[0],
                reach_removed=None if label is None else label[1],
            )
    return served


def _chunk_neighbor_sql(
    anchor_keys: list[tuple[str, int]],
    *,
    q: SearchQuery,
    base_params: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """The separate ±1 neighbour-window statement: a third round trip, only
    for an anchor the stage-2 prefetch did not cover. Neighbours are dated
    the same way as their anchors and scoped like them (the leg's identity and
    parent predicates). Its date joins are keyed as stage 2's are: the parent side by
    the parent keys of the chunks in the windows, the digest side by the anchors'
    sessions."""
    neighbor_params: dict[str, Any] = {
        "q": base_params["q"],
        "org": base_params["org"],
        "ns": base_params["ns"],
        "model": base_params["model"],
        "all_sess": sorted({sess for sess, _idx in anchor_keys}),
    }
    for i, (sess, idx) in enumerate(anchor_keys):
        neighbor_params[f"ns{i}"] = sess
        neighbor_params[f"lo{i}"] = max(0, idx - 1)
        neighbor_params[f"hi{i}"] = idx + 1

    def windows(col: str) -> str:
        return " OR ".join(
            f"({col}session_id = {{ns{i}:String}} "
            f" AND {col}chunk_index BETWEEN {{lo{i}:UInt32}} "
            f" AND {{hi{i}:UInt32}})"
            for i in range(len(anchor_keys))
        )

    # The statement's own predicate is `c.`-qualified, as every chunk statement's
    # is; the parents' subqueries read the chunk table alone and name its columns bare.
    # The identity terms carry the run (`run_id`), user and session bounds; both
    # builders bind the parameters they name.
    named = f"({windows('')})"
    date_select, date_join = _chunk_date_sql(
        q, neighbor_params, keys=_neighbour_parent_keys(q, neighbor_params, named)
    )
    identity_pred = _chunk_identity_pred(q, neighbor_params)
    parent_pred = _chunk_parent_pred(q, neighbor_params, named)
    neighbor_sql = f"""
            SELECT
                concat('chunk:', toString(c.session_id),
                       ':', toString(c.chunk_index)) AS memory_key,
                'episodic' AS memory_type,
                substring(c.content, 1, 1200) AS content_excerpt,
                c.content AS content_full,
                cosineDistance(c.embedding, {{q:Array(Float32)}}) AS distance,
                c.namespace AS namespace,
                c.agent AS agent,
                c.user_id AS user_id,
                c.session_id AS session_id,
                c.parent_memory_key AS parent_memory_key,
                c.source_url AS source_url,
                c.label_set_id AS label_set_id,
                c.reach_removed AS reach_removed,
                c.content_sha256 AS content_sha256,
                {date_select}
            FROM loom.memory_chunks AS c FINAL
            {date_join}
            WHERE c.org = {{org:String}}
              AND c.embedding_model = {{model:String}}
              AND c.embedding_dim > 0
              AND c.tombstoned_at IS NULL
              {identity_pred}
              {parent_pred}
              AND ({windows("c.")})
        """
    return neighbor_sql, neighbor_params


def chunk_rank_score(
    distance: float,
    parent_boost: float,
    density_bonus: float,
    *,
    lexical: float = 0.0,
    alpha: float = 0.5,
    parity: bool = False,
) -> float:
    """Rank of one verbatim-chunk hit. The default shape is cosine + parent
    boost + token density. With `parity` the
    lexical modes score a chunk the way they score a fact row —
    alpha * lexical + (1 - alpha) * cosine — so a chunk that carries the
    query's identifier competes with the fact rows that carry it, instead of
    every hybrid window being facts only."""
    cosine = 1.0 - distance
    base = alpha * lexical + (1.0 - alpha) * cosine if parity else cosine
    return base + parent_boost + density_bonus
