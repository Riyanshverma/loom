"""Summary legs: session summaries and entity summaries matched to the
query, the as-of predicate they share, and the per-process cache of which
entities have a summary at all.
"""

from __future__ import annotations

import logging
from typing import Any

from server.core import label_scope
from server.core.errors import caller_text
from server.core.ttl_cache import TtlCache
from server.core.vectors.index import class_index
from server.core.vectors.index.classes import BASES
from server.core.vectors.index.methods import AGENT_SCOPE
from server.core.vectors.search_settings import vector_search_settings
from server.memory.domain.pack_rule import PackRule
from server.memory.domain.search_parsing import _iso_date
from server.memory.domain.search_types import SearchHit
from server.memory.domain.sensitivity import without_high
from server.observability import degradations
from server.settings import settings

log = logging.getLogger("server.memory.app.retrieval")


# Top-N session summaries by cosine. Module constant, not a wire knob — the
# assembler re-balances planes via RRF so a larger N never floods the block.
_SESSION_SUMMARY_TOP_N = 5
# Characters of a digest a hit shows; the whole text is read, so it can be checked first.
_SUMMARY_EXCERPT_CHARS = 1200  # not a setting: wire bound on a hit's excerpt

# Extra candidates leave room for source-state exclusions and duplicate sessions.
# Deduplication in Python keeps LIMIT BY out of the codes-first vector shortlist.
_SESSION_SUMMARY_OVERFETCH = 4
# A pack leaves out a digest for any one memory it would not serve, so its shortlist is this
# many times as long; the sources of the further digests are read only when it is left short.
_PACK_SUMMARY_BATCHES = 2  # not a setting: bounds the source reads of one pack's digests


def dedup_summary_rows(rows: list[dict[str, Any]], *, n: int) -> list[dict[str, Any]]:
    """The first `n` rows with distinct `session_id` in `(distance, session_id)`
    order — what `ORDER BY distance ASC, session_id ASC LIMIT 1 BY session_id
    LIMIT n` would return. The statement orders by the bare distance (the
    shortlist's shape) and over-fetches; the deterministic tiebreak lives
    here."""

    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    ordered = sorted(
        rows, key=lambda r: (float(r.get("distance", 1.0)), str(r.get("session_id") or ""))
    )
    for r in ordered:
        sid = str(r.get("session_id") or "")
        if sid in seen:
            continue
        seen.add(sid)
        out.append(r)
        if len(out) >= n:
            break
    return out


# Pre-built per-entity summaries, top-N by cosine. Module-constant fallback;
# the handler threads settings.memory_search_entity_summaries_top_n.
_ENTITY_SUMMARY_TOP_N = 5


async def fetch_session_summaries(
    ch: Any,
    *,
    org: str,
    namespace: str,
    agent: str,
    user_id: str | None,
    query_vec: list[float],
    embedding_model: str,
    n: int = _SESSION_SUMMARY_TOP_N,
    run_id: str | None = None,
    session_id: str | None = None,
    session_ids: list[str] | None = None,
    rule: PackRule | None = None,
) -> list[SearchHit]:
    """Top-N session summaries by cosine.

    `run_id`: when set, only digests written under that run
    are eligible — the same predicate the fact and chunk legs carry, so a
    run-scoped read does not fold other runs' digests into the pool.
    `session_id` / `session_ids` are the read's session bound (an own_session
    read scope, the caller's session pick), applied as the fact leg applies
    them; None / empty = every session. `rule` is a pack's: a digest of any memory the
    pack would not serve is left out (`current_summary_sources`). A digest repeats its
    memories word for word, so its hit names the copied class of the strictest of them,
    read from the heads its text was checked against, and whether one of those heads is an
    `external` head no attestation covers, which probation reads.

    Reads `loom.session_summaries` (one RMT(version) row per session, embedded
    with the same model/dim as facts so the cosine is comparable). Returns
    ``source="summary"`` hits that compete in RRF — they do NOT bypass fusion
    as pinned rows.

    Agent scope mirrors `_build_where`: an explicit agent (not ``"*"``) filters
    on it; ``"*"`` drops the predicate so cross-agent summaries are visible.

    Fail-open ``[]`` on any error — the summary plane is additive.
    """
    where = [
        "org = {org:String}",
        "namespace = {ns:String}",
        "user_id = {uid:String}",
        "embedding_model = {model:String}",
        "embedding_dim > 0",
        "tombstoned_at IS NULL",
    ]
    params: dict[str, Any] = {
        "q": query_vec,
        "org": org,
        "ns": namespace,
        "uid": user_id or "-",
        "model": embedding_model,
    }
    if agent and agent not in ("*", "-"):
        where.append("agent = {agent:String}")
        params["agent"] = agent
    if run_id is not None:
        where.append("run_id = {run_id:String}")
        params["run_id"] = run_id
    if session_id is not None:
        where.append("session_id = {session_id:String}")
        params["session_id"] = session_id
    if session_ids:
        where.append("session_id IN {session_ids:Array(String)}")
        params["session_ids"] = [str(x) for x in session_ids]
    where_sql = " AND ".join(where)
    # Leave room for source-state exclusions and, across agents, duplicate sessions.
    # The shortlist stays bounded; source checks precede deduplication and top-n.
    batch = int(n) * _SESSION_SUMMARY_OVERFETCH
    lim = batch if rule is None else batch * _PACK_SUMMARY_BATCHES
    base = BASES["session_summaries"]

    async def session_rows(
        keys: list[Any] | None, limit: int, *, codes: bool
    ) -> list[dict[str, Any]]:
        keyed = f"AND {base.key_restriction}" if keys is not None else ""
        fragment = vector_search_settings(
            limit=limit,
            table="loom.session_summaries",
            column="summary_embedding",
            quantized=None if codes else False,
        )
        sql = f"""
            SELECT agent, user_id, session_id, version,
                   summary_text,
                   cosineDistance(summary_embedding, {{q:Array(Float32)}}) AS distance,
                   -- The alias is not `valid_at`: under the analyzer a SELECT alias
                   -- shadows the base column in every other clause.
                   toString(coalesce(valid_at, toDateTime(0))) AS valid_at_iso,
                   derived_from, key_facts
            FROM loom.session_summaries FINAL
            WHERE {where_sql} {keyed}
            -- No `LIMIT 1 BY` and no `session_id` tiebreak here:
            -- a LimitByStep between the sort and the LIMIT blocks the lazy column
            -- read, and anything but the bare distance in ORDER BY blocks the
            -- codes-first shortlist (the plan-shape note in search_sql), so the
            -- statement would read every digest's vector and text. The
            -- per-session dedup is load-bearing — with agent='*' one session can
            -- carry a row per agent — and the (distance, session_id) order is the
            -- served order; both happen in Python below over an over-fetched
            -- shortlist.
            ORDER BY distance ASC
            LIMIT {{lim:UInt32}}
            {fragment}
        """
        bound = {**params, "lim": limit, **({"ck": keys} if keys is not None else {})}
        rows: list[dict[str, Any]] = await ch.query_all(sql, params=bound)
        return rows

    named = agent if agent and agent not in ("*", "-") else ""
    try:
        rows = await class_index.nearest(
            "session_summaries",
            org,
            namespace,
            model=embedding_model,
            vector=query_vec,
            limit=lim,
            run=session_rows,
            scope=f"{AGENT_SCOPE}{named}" if named else "",
            filtered=run_id is not None or session_id is not None or bool(session_ids),
            spans_scopes=not named,
            ch=ch,
        )
        from server.memory.store.summary_sources import current_summary_sources

        # A digest one of whose sources the reader's label scope hides is withheld whole.
        scope = await label_scope.scope(org, [namespace])
        served: list[dict[str, Any]] = []
        for start in range(0, len(rows), batch):
            served += await current_summary_sources(
                ch,
                rows[start : start + batch],
                org=org,
                namespace=namespace,
                rule=rule,
                classed=True,
                scope=scope,
            )
            if len({r["session_id"] for r in served}) >= n:
                break
    except Exception as e:  # noqa: BLE001 — the session-summary leg is additive; fail open
        degradations.partial("memory.search", "session_summary_leg_dropped", e)
        log.warning("fetch_session_summaries failed (fail-open): %s", e)
        return []
    # A stored vector does not establish that the digest passes the sensitivity check.
    rows = without_high(served, lambda r: str(r.get("summary_text") or ""))
    rows = dedup_summary_rows(rows, n=int(n))
    out: list[SearchHit] = []
    for r in rows:
        session_id = str(r.get("session_id") or "")
        distance = float(r.get("distance", 1.0))
        sim = 1.0 - distance
        out.append(
            SearchHit(
                memory_key=f"summary:{session_id}",
                memory_type="semantic",
                content_excerpt=str(r.get("summary_text") or "")[:_SUMMARY_EXCERPT_CHARS],
                distance=distance,
                rank_score=sim,
                temporal_anchor="",
                # valid_at is a per-line label only, never a sort key.
                valid_at=_iso_date(str(r.get("valid_at_iso") or "")),
                source="summary",
                # The digest names its session and the keys it compressed.
                session_id=session_id,
                derived_from=[str(k) for k in (r.get("derived_from") or []) if str(k)],
                source_class=str(r["source_class"]),
                repeats_unattested_external=bool(r["repeats_unattested_external"]),
                score_components={"summary_cosine": sim, "rank_score": sim},
            )
        )
    return out


# The entity-summary plane doubles as the vocabulary of "entities we hold a
# consolidation for". A short-TTL cache of that vocabulary lets the read leg
# match a query's word-tokens against real summary entities (bare user names,
# not only @handles) without an LLM enrichment call or a
# per-query round trip. Keyed by (org, sorted namespaces); values are lowercased
# entity strings. Populated only while the read leg is enabled.
# (org, namespaces) -> (read's start, entities, failed read's text or ""); the reader checks
# the start against the live TTL too.
_SUMMARY_ENTITY_CACHE: TtlCache[tuple[str, tuple[str, ...]], tuple[float, frozenset[str], str]] = (
    TtlCache(
        lambda: settings.memory_summary_entity_ttl_s, name="memory.summary_entities", maxsize=4096
    )
)


async def summary_entities_present(ch: Any, org: str, namespaces: list[str]) -> frozenset[str]:
    """Lowercased set of entities that have a live summary row in `namespaces`.

    Cached per (org, namespaces) for a short TTL — the summary plane changes
    only when the offline worker runs, so brief staleness is fine and the hot
    path pays at most one small DISTINCT scan per minute. A summary carries the
    removals of the rows it was built from, so the cache is kept and served only under
    the plain namespace filter (`LabelScope.plain`), the test for keeping one reader's
    read for another: a request whose label scope leaves rows of a namespace out, or
    reads a shadow's label sets, reads past it. No writer stores a summary under a
    shadow, so the shadow term changes no answer; the cache follows `plain` whole all the
    same. Fail-open to the empty set (the leg simply falls back to its
    @handle/enrichment seeds)."""
    import time

    key = (org, tuple(sorted(set(namespaces))))
    scope = await label_scope.scope(org, key[1])
    now = time.monotonic()
    cached = _SUMMARY_ENTITY_CACHE.get(key) if scope.plain else None
    if cached is not None and (now - cached[0]) < settings.memory_summary_entity_ttl_s:
        if cached[2]:  # each search served from a failed read names it
            degradations.partial("memory.search", "summary_entities_unread", cached[2])
        return cached[1]
    failure = ""
    try:
        params: dict[str, Any] = {"org": org}
        names = label_scope.namespaces_sql(scope, params)
        rows = await ch.query_all(
            f"""
            SELECT DISTINCT lower(entity) AS e
            FROM loom.entity_summaries FINAL
            WHERE org = {{org:String}}
              AND {names}
              AND tombstoned_at IS NULL
              AND embedding_dim > 0
            """,
            params=params,
        )
        ents = frozenset(str(r.get("e") or "") for r in rows if r.get("e"))
    except Exception as e:  # noqa: BLE001 — a failed vocabulary read disables the summary gate
        degradations.partial("memory.search", "summary_entities_unread", e)
        log.warning("summary_entities_present failed (fail-open): %s", e)
        ents, failure = frozenset(), caller_text(e)
    if scope.plain:
        _SUMMARY_ENTITY_CACHE.put(key, (now, ents, failure), started=now)
    return ents


async def fetch_entity_summaries(
    ch: Any,
    *,
    org: str,
    namespace: str,
    agent: str,
    user_id: str | None,
    query_vec: list[float],
    embedding_model: str,
    entity_filter: list[str],
    n: int = _ENTITY_SUMMARY_TOP_N,
) -> list[SearchHit]:
    """Top-N pre-built per-entity summaries for the query's entities, by cosine.

    Reads the worker-owned `loom.entity_summaries` plane (one RMT(version) row
    per canonical entity, embedded with the same model/dim as facts so the
    cosine is directly comparable). Returns ``source="entity_summary"`` hits
    that compete in RRF as additive dense rows — they do NOT bypass fusion or
    displace pool hits. Pure CH read of pre-built rows, no LLM on the hot path. A
    summary keeps its key facts but not the memories they came from, which may be
    copied, so its hit names `imported`.

    Scoped to the query's entities (``entity_filter``, already canonical/alias-
    expanded by the caller); an empty filter yields ``[]``. Agent scope mirrors
    the search's `scope: "private"`: an explicit agent (anything but ``"*"``)
    filters on it. Fail-open ``[]`` on any error — additive, never critical-path.
    """
    ents = sorted({e for e in (entity_filter or []) if e})
    if not ents:
        return []
    params: dict[str, Any] = {
        "q": query_vec,
        "org": org,
        "uid": user_id or "-",
        "model": embedding_model,
        "ents": ents,
        "n": int(n),
    }
    where = [
        "org = {org:String}",
        # A summary carries the removals of the rows it was built from.
        await label_scope.where(params, org=org, targets=[namespace]),
        "user_id = {uid:String}",
        "embedding_model = {model:String}",
        "embedding_dim > 0",
        "tombstoned_at IS NULL",
        "entity IN {ents:Array(String)}",
    ]
    if agent and agent not in ("*", "-"):
        # A named agent reads its own summaries plus the shared ones: rows
        # written with agent '*' are shared by construction (the community
        # summaries are the only writer of that marker).
        where.append("agent IN ({agent:String}, '*')")
        params["agent"] = agent
    where_sql = " AND ".join(where)
    sql = f"""
        SELECT entity,
               substring(summary_text, 1, 1200) AS content_excerpt,
               cosineDistance(summary_embedding, {{q:Array(Float32)}}) AS distance,
               -- The alias is not `valid_from`: it would shadow the base column.
               -- See fetch_session_summaries.
               toString(coalesce(valid_from, toDateTime(0))) AS valid_from_iso
        FROM loom.entity_summaries FINAL
        WHERE {where_sql}
        -- `LIMIT 1 BY entity` blocks the vector-search rewrite, same as the
        -- session-summary plane above; the per-entity dedup is worth it here.
        ORDER BY distance ASC, entity ASC
        LIMIT 1 BY entity
        LIMIT {{n:UInt32}}
        {vector_search_settings(limit=n, table="loom.entity_summaries", column="summary_embedding")}
    """
    try:
        rows = await ch.query_all(sql, params=params)
    except Exception as e:  # noqa: BLE001 — the entity-summary leg is additive; fail open
        degradations.partial("memory.search", "entity_summary_leg_dropped", e)
        log.warning("fetch_entity_summaries failed (fail-open): %s", e)
        return []
    out: list[SearchHit] = []
    for r in rows:
        entity = str(r.get("entity") or "")
        distance = float(r.get("distance") or 1.0)
        sim = 1.0 - distance
        out.append(
            SearchHit(
                memory_key=f"entity_summary:{entity}",
                memory_type="semantic",
                content_excerpt=str(r.get("content_excerpt") or ""),
                distance=distance,
                rank_score=sim,
                temporal_anchor="",
                # valid_from is a per-line LABEL only, never a sort key. The
                # "1970-01-01" sentinel (coalesce default) reads as undated.
                valid_at=_iso_date(str(r.get("valid_from_iso") or "")),
                source="entity_summary",
                source_class="imported",
                score_components={"entity_summary_cosine": sim, "rank_score": sim},
            )
        )
    return out
