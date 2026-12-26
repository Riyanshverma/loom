"""The mined decisions a deployment decision stratum reads from the lineage edges
(`loom.decision_sources`, docs/architecture/decision-lineage.md): the candidates its
precision sample is drawn from, one statement, so each origin's sample is fixed by the
edges and by what the drawer's read serves of the documents they name; and the edges on
the documents it labelled, which its report scores."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any, Final

from server.core import ch_params, label_scope
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.lineage import EXTRACTOR_AGENT

# Per decision key with a live edge: its first live edge by item time (where it was first
# said: the origin, the item and its revision, its source) and its newest edge's memory id.
# Edges said at one time are told apart by their document, which is one edge's per key, so
# every read files a decision under the same edge. The outer query keeps the origins, item
# times and sources asked and the decisions whose first item the drawer's read serves
# (`/*names*/` and `/*served*/` over the documents, read only at the addresses a live edge
# names), and gives each origin its own first `n` in the hash order of the seed, whatever
# the other origins hold.
_CANDIDATES: Final = f"""
SELECT first_origin AS origin, namespace, memory_key, memory_id, first_doc_namespace AS
       doc_namespace, first_source_uri AS source_uri, first_doc_revision AS doc_revision,
       first_source_name AS source_name
FROM (
    SELECT namespace, memory_key,
           argMin((origin, doc_namespace, source_uri, doc_revision, source_name),
                  (assumeNotNull(item_time), doc_namespace, source_uri)) AS first_edge,
           first_edge.1 AS first_origin,
           first_edge.2 AS first_doc_namespace,
           first_edge.3 AS first_source_uri,
           first_edge.4 AS first_doc_revision,
           first_edge.5 AS first_source_name,
           min(assumeNotNull(item_time)) AS first_said,
           toString(argMax(memory_id, version)) AS memory_id
    FROM loom.decision_sources FINAL
    WHERE org = {{org:String}} AND namespace IN {{namespaces:Array(String)}}
      AND agent = '{EXTRACTOR_AGENT}' AND user_id = '-' AND session_id = '-'
      AND state = 'live' AND source_uri != '' AND item_time IS NOT NULL
    GROUP BY namespace, memory_key
)
WHERE first_origin IN {{origins:Array(String)}}
  AND first_said >= {{since:DateTime64(3)}} AND first_said <= {{until:DateTime64(3)}}
  AND first_source_name IN {{sources:Array(String)}}
  AND (first_doc_namespace, first_source_uri) IN (
      SELECT namespace, source_uri FROM loom.documents FINAL
      WHERE org = {{org:String}} AND /*names*/
        AND (namespace, source_uri) IN (
            SELECT doc_namespace, source_uri FROM loom.decision_sources
            WHERE org = {{org:String}} AND namespace IN {{namespaces:Array(String)}}
              AND agent = '{EXTRACTOR_AGENT}' AND state = 'live'
        )/*served*/
  )
ORDER BY origin, cityHash64({{seed:UInt64}}, namespace, memory_key), namespace, memory_key
LIMIT {{n:UInt32}} BY origin"""


async def mined_candidates(
    org: str,
    namespaces: Sequence[str],
    *,
    origins: Sequence[str],
    per_origin: int,
    seed: int,
    since: datetime,
    until: datetime,
    sources: Sequence[str],
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The extractor's decisions of `namespaces` with a live edge whose first live edge
    by item time is of one of `origins`, said within [since, until] (naive UTC) in an item
    of `namespaces` written by one of `sources`, whose document, live or deleted, the
    request's label condition keeps over the namespaces' own rows and `exclude` (a term
    over `namespace` and `source_uri` that sets its values in the parameters it is given)
    does not leave out: each origin's first `per_origin` in the hash order of `seed`,
    origin by origin. Rows of `origin`, `namespace`, `memory_key`, `memory_id`,
    `doc_namespace`, `source_uri`, `doc_revision` and `source_name`."""
    if not namespaces or not origins or not sources or per_origin <= 0:
        return []
    params: dict[str, Any] = {
        "org": org,
        "namespaces": list(namespaces),
        "origins": list(origins),
        "n": per_origin,
        "seed": seed,
        "since": since,
        "until": until,
        "sources": list(sources),
    }
    scope = label_scope.without_shadows(await label_scope.scope(org, namespaces))
    names = label_scope.namespaces_sql(scope, params)
    served = exclude(params) if exclude is not None else ""
    sql = _CANDIDATES.replace("/*names*/", names).replace(
        "/*served*/", f" AND {served}" if served else ""
    )
    return await (ch or _default_client()).query_all(sql, params)


# The live edges of the extractor's decisions of the namespaces on each document address at
# one revision, with their quotes; `source_uri` narrows the read by its bloom index.
_ON_ITEMS: Final = f"""
SELECT namespace, memory_key, doc_namespace, source_uri, quotes
FROM loom.decision_sources FINAL
WHERE org = {{org:String}} AND namespace IN {{namespaces:Array(String)}}
  AND agent = '{EXTRACTOR_AGENT}' AND user_id = '-' AND session_id = '-'
  AND state = 'live' AND source_uri IN {{uris:Array(String)}}
  AND (doc_namespace, source_uri, doc_revision) IN {{items:Array(Tuple(String, String, UInt64))}}
ORDER BY namespace, memory_key, doc_namespace, source_uri"""


async def edges_on_items(
    org: str,
    namespaces: Sequence[str],
    items: Sequence[tuple[str, str, int]],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The live edges of the extractor's decisions of `namespaces` on each of `items`
    (doc_namespace, source_uri, revision) at that revision: rows of `namespace`,
    `memory_key`, `doc_namespace`, `source_uri` and `quotes`, one read for each slice of
    the items that fits one form field (`ch_params.chunks`), every read made together."""
    if not namespaces or not items:
        return []
    client = ch or _default_client()
    found = await asyncio.gather(
        *(
            client.query_all(
                _ON_ITEMS,
                {
                    "org": org,
                    "namespaces": list(namespaces),
                    "uris": sorted({uri for _, uri, _ in part}),
                    "items": part,
                },
            )
            for part in ch_params.chunks(sorted(set(items)))
        )
    )
    return [row for rows in found for row in rows]
