"""ANN entity-boost lookup over entity_vectors, for memory.search."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from server.core.ch import get_client
from server.core.vectors.index import class_index
from server.core.vectors.index.classes import BASES
from server.core.vectors.private_first import each
from server.core.vectors.search_settings import vector_search_settings
from server.embedding.bound import bounded_embed
from server.memory.app import graph_support
from server.observability import degradations
from server.observability.otel import traced

log = logging.getLogger(__name__)

_BASE = BASES["entity_vectors"]


async def _ann_entity_boosts(
    *,
    org: str,
    namespaces: list[str],
    agent: str,
    user_id: str | None,
    query_entities: list[str],
    embedder: Any,
    actual_work: dict[str, Any] | None = None,
    namespaces_of: Mapping[str, list[str]] | None = None,
) -> dict[tuple[str, str], float]:
    """Compute per-(namespace, memory_key) entity-boost via ANN over entity_vectors.

    For each query entity, embed it and run cosineDistance against the
    entity_vectors table, in the namespaces `namespaces_of` gives it (every one of
    `namespaces` when it gives none), less those whose graph the request reads none of
    (`graph_support.withheld`). Matches above a 0.5 similarity threshold
    contribute boost weighted by similarity, attenuated when a query
    entity links to many memories (the spread factor).

    Returns: (namespace, memory_key) → cumulative boost (capped per-key
    at 0.5 so a single strong entity match can't dominate the composite rank).
    """
    if not query_entities:
        return {}
    ch = get_client()
    withheld = await graph_support.withheld(org, namespaces)

    from server.settings import settings as _s

    top_entities = int(_s.memory_search_entity_boost_top_entities)
    max_pairs = int(_s.memory_search_entity_boost_max_pairs)

    async def _one_entity(entity: str) -> list[tuple[str, str, float]]:
        scoped = [ns for ns in (namespaces_of or {}).get(entity, namespaces) if ns not in withheld]
        if not scoped:
            return []
        # Two stages, because `loom.entity_vectors` stores one row per
        # (entity_text, memory_key) EDGE with the entity's vector copied onto
        # every edge. A flat `ORDER BY distance LIMIT 20` therefore returns 20
        # edges, not 20 entities — in the worst case the whole budget goes to
        # a single well-connected entity while semantically closer but
        # less-connected entities never appear.
        # Stage 1 ranks DISTINCT entities by their best distance; stage 2
        # expands the winners to their edges. `max_pairs` bounds the expansion,
        # since a hub entity can carry hundreds of edges.
        # The GROUP BY forfeits ClickHouse's vector-search rewrite (the plan-shape
        # note in search_sql.py). With the entities class on `hnsw`, a read of one
        # namespace ranks only the edges its graph proposes (`class_index.nearest`):
        # stage 1 over those keys, stage 2 still over every edge of the winners.

        async def edge_rows(
            keys: list[Any] | None, limit: int, *, codes: bool
        ) -> list[dict[str, Any]]:
            keyed = f"AND {_BASE.key_restriction}" if keys is not None else ""
            fragment = vector_search_settings(
                limit=max_pairs,
                table="loom.entity_vectors",
                column="entity_embedding",
                quantized=None if codes else False,
            )
            sql = f"""
                WITH top_ents AS (
                    SELECT entity_text
                    FROM loom.entity_vectors FINAL
                    WHERE org = {{org:String}}
                      AND namespace IN {{namespaces:Array(String)}}
                      AND agent = {{agent:String}}
                      AND user_id = {{uid:String}}
                      AND embedding_dim > 0
                      AND tombstoned_at IS NULL
                      {keyed}
                    GROUP BY entity_text
                    ORDER BY min(
                        cosineDistance(entity_embedding, {{q:Array(Float32)}})
                    ) ASC
                    LIMIT {int(limit)}
                )
                SELECT namespace,
                       memory_key,
                       entity_text,
                       cosineDistance(entity_embedding, {{q:Array(Float32)}}) AS distance
                FROM loom.entity_vectors FINAL
                WHERE org = {{org:String}}
                  AND namespace IN {{namespaces:Array(String)}}
                  AND agent = {{agent:String}}
                  AND user_id = {{uid:String}}
                  AND embedding_dim > 0
                  AND tombstoned_at IS NULL
                  AND entity_text IN (SELECT entity_text FROM top_ents)
                ORDER BY distance ASC
                LIMIT {max_pairs}
                {fragment}
            """
            params = {
                "q": emb,
                "org": org,
                "namespaces": list(scoped),
                "agent": agent,
                "uid": user_id or "-",
                **({"ck": keys} if keys is not None else {}),
            }
            rows: list[dict[str, Any]] = await ch.query_all(sql, params=params)
            return rows

        def entities(rows: list[dict[str, Any]]) -> int:
            # A page's rows are edges, and `top_entities` counts entities.
            return len({r.get("entity_text") for r in rows})

        def enough(rows: list[dict[str, Any]]) -> bool:
            # A page is whole once it holds `top_entities` entities or `max_pairs` edges.
            return len(rows) >= max_pairs or entities(rows) >= top_entities

        # The boost runs as a task beside the vector legs, so it is charged to no `stage_ms`
        # stage; this span is the only place its wall is attributable.
        try:
            emb = await bounded_embed(embedder, entity, actual_work)
            with traced(
                "ch.query.entity_vectors",
                op="entity_boost",
                entities=len(query_entities),
                namespaces=len(scoped),
            ):
                if len(scoped) == 1:
                    rows = await class_index.nearest(
                        "entity_vectors",
                        org,
                        scoped[0],
                        model=str(embedder.model_name),
                        vector=emb,
                        limit=top_entities,
                        run=edge_rows,
                        size=entities,
                        enough=enough,
                        ch=ch,
                    )
                else:
                    rows = await edge_rows(None, top_entities, codes=True)
        except Exception as e:  # noqa: BLE001 — entity boost is optional; search runs without it
            degradations.partial("memory.search", "entity_boost_dropped", e)
            # The entity's length, not its name: an entity-follow search names one drawn
            # from rows' text.
            log.warning("entity boost failed for an entity of %d characters: %s", len(entity), e)
            return []
        return [
            (str(r["namespace"]), str(r["memory_key"]), sim)
            for r in rows
            if (sim := 1.0 - float(r["distance"])) >= 0.5
        ]

    per_entity = await each(_one_entity)(query_entities)

    # Aggregate by entity fan-out. A query entity that matches many
    # memories is a hub-like weak signal, so each hit from that entity is
    # attenuated by spread before accumulating per memory_key. Because stage 2 expands every
    # edge, `spread` is the entity's true fan-out: a hub entity with 461 edges attenuates to
    # 0.005, which is the intent (a hub entity is a weak signal).
    by_key: dict[tuple[str, str], float] = {}
    for hits in per_entity:
        spread = len(hits)
        attenuation = 1.0 / (1.0 + 0.001 * (spread - 1) ** 2)
        for namespace, memory_key, sim in hits:
            key = (namespace, memory_key)
            by_key[key] = by_key.get(key, 0.0) + 0.5 * sim * attenuation

    return {key: min(boost, 0.5) for key, boost in by_key.items()}
