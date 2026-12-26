"""The centroids a document namespace's `ivf` reads route by and its writers assign by:
the serving generation its `generation` state row names, loaded once per (namespace,
model, row value) and kept in this process.

A generation is written whole and never changed, so a loaded one stays right for as
long as the row names it; the row is read from the org's cached state
(`STATE_CACHE_SECONDS`). The row's value carries a token of the serve that wrote it
(`methods.generation_value`), so the generation 1 of a namespace erased and clustered
again is another key than the one loaded before the erasure. A loaded one is kept
ROUTER_CACHE_SECONDS, so a generation no read routes by any more leaves the process.
The concurrent reads and writes of a namespace that miss share one load, which reads
the generation in one response under a pool slot, never behind the stream slots that
downloads hold (`vector_centroids.read_generation`).

With no serving generation, while `ivf` does not serve (a `method` row of another
method, unless a move from `ivf` to it is still checked, or a move to `ivf` whose check
has not passed), with every index turned off for the deployment (the memory budget at
0) or when the row or the centroids cannot be read, there are no centroids: a read
scans the whole coded copy as one cluster and a writer stores its rows in the fresh
tier (`cid` 0), which every read probes. Nothing here fails a read or a write.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Final

from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import MISS, TtlCache
from server.core.vectors.index import budget, ivf, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_centroids

log = logging.getLogger(__name__)

# How long a loaded generation is kept since its load.
# not a setting: a load reads one generation's rows, and the state row says which one
# serves.
ROUTER_CACHE_SECONDS: Final = 600.0
# How long a failed load is remembered.
# not a setting: it bounds how often a failing store is read again.
_UNREAD_SECONDS: Final = 5.0
# The centroids this process keeps, in bytes. A generation holds at most
# TRAIN_SAMPLE_BYTES / 2 / SAMPLE_PER_CLUSTER float32 values (`ivf.clusters_for` caps
# its clusters times their dimensions there), about 27 MiB, so this holds 38 of the
# largest. not a setting: a process memory bound
ROUTER_CACHE_BYTES: Final = 1 << 30

# (org, namespace, model, the `generation` row's value)
Key = tuple[str, str, str, str]

_routers: TtlCache[Key, ivf.Centroids | None] = TtlCache(
    ROUTER_CACHE_SECONDS,
    name="knowledge.ivf_routers",
    maxsize=4096,
    weigh=lambda c: 0 if c is None else int(c.matrix.nbytes),
    maxweight=ROUTER_CACHE_BYTES,
)
_loads: SingleFlight[Key, ivf.Centroids | None] = SingleFlight()


def reset_cache() -> None:
    """Tests only."""
    _routers.clear()


async def serving_value(org: str, namespace: str) -> str:
    """The value of the namespace's `generation` row while `ivf` serves by its `method`
    row (`methods.method_from`): set, or moved from until the move's check passes; from
    the org's cached state. '' with none, for another method, whose reads route by no
    cluster, or when the state cannot be read."""
    values = await index_state.slot_values(DOCUMENT_INDEX, org)
    if values is None:
        return ""
    held = methods.method_from(values, namespace, "documents")
    if held.source == "default" or held.serving != vi.IVF:
        return ""
    return values.get((namespace, methods.GENERATION_SLOT), "")


async def centroids(org: str, namespace: str, model: str) -> ivf.Centroids | None:
    """The namespace's serving centroids of `model`, loaded through the default client
    into the process's cache; None with none to route by."""
    if budget.switched_off():
        return None
    value = await serving_value(org, namespace)
    if not methods.generation_of(value):
        return None
    key = (org, namespace, model, value)
    held = _routers.get(key, MISS)
    if held is not MISS:
        return held
    return await _loads.run(key, lambda: _cached_load(key))


async def _cached_load(key: Key) -> ivf.Centroids | None:
    """`load_generation` of the key, kept in the cache; a load that fails is remembered
    as none for a few seconds."""
    org, namespace, model, value = key
    started_at = _routers.generation
    try:
        found = await load_generation(org, namespace, model, value)
    except Exception as e:  # noqa: BLE001 — unread centroids read the copy as one cluster
        log.warning(
            "ivf centroids of %s unread; read as one cluster: %s",
            log_value(namespace),
            error_summary(e),
        )
        _routers.put(key, None, ttl_s=_UNREAD_SECONDS, generation=started_at)
        return None
    _routers.put(key, found, generation=started_at)
    return found


async def load_generation(org: str, namespace: str, model: str, value: str) -> ivf.Centroids | None:
    """The centroids of the generation the `generation` row's `value` names, read now,
    with the fresh tier, probes and multiplier the row recorded while it holds that
    value; with the settings' once it holds another (`centroids_of` of no detail). The
    band is the namespace's whichever generation is loaded, from its `table/documents`
    row, so a writer files its rows in the band's partitions. None when the table holds
    none of `model`. A generation that is gone was replaced, by an erasure's re-centre
    or a split, after the org's cached state was read: the generation the row names now
    is loaded in its place, with the row's detail."""
    generation = methods.generation_of(value)
    rows = {
        str(r["slot"]): r
        for r in await index_state.read_slots(
            DOCUMENT_INDEX,
            [methods.GENERATION_SLOT, methods.TABLE_SLOT],
            org=org,
            namespace=namespace,
        )
    }
    row = rows.get(methods.GENERATION_SLOT) or {}
    now = str(row.get("value") or "")
    named = dict(row.get("detail") or {})
    table = rows.get(methods.TABLE_SLOT)
    held = await vector_centroids.read_generation(
        org, namespace, "documents", "", model=model, generation=generation
    )
    if held is None:
        replaced = methods.generation_of(now)
        if not replaced or replaced == generation:
            return None
        generation, value = replaced, now
        held = await vector_centroids.read_generation(
            org, namespace, "documents", "", model=model, generation=generation
        )
        if held is None:
            return None
    detail = named if now == value else {}
    if table is not None:
        detail = {**detail, "band": table["detail"].get("band") or 0}
    return centroids_of(held, generation, detail)


def centroids_of(
    held: vector_centroids.Generation, generation: int, detail: Mapping[str, Any]
) -> ivf.Centroids:
    """A generation as a read routes by it, with what its `generation` row's detail
    records: the band, the fresh tier's rows, the probes and the codes multiplier."""
    return ivf.Centroids(
        generation=generation,
        matrix=held.matrix,
        ids=held.ids,
        sizes={**held.rows, 0: int(detail.get("fresh_rows") or 0)},
        band=int(detail.get("band") or 0),
        empty=ivf.empty_ids(held.ids, held.matrix),
        probes=int(detail.get("probes") or 0),
        codes_multiplier=int(detail.get("codes_multiplier") or 0),
    )
