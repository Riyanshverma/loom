"""The upgrade's pin of a document namespace from before the staging build to its scan, on
a real ClickHouse (or Postgres, under the Postgres authority) and through the server: an
org's turn of the pass keeps a namespace whose chunks are older than the cutoff on
`codes_first` with no build, its status warns past the minimum, and a set of `default`
adopts the class default.

A defect these fail on: a namespace newer than the cutoff kept, a kept namespace with a
queued build, an org with no marker or audit row, a status that names the override an
admin's or does not warn, and a set of `default` that leaves the upgrade's row, or asks
for no graph the build then builds.

The deployment's minimum chunk count is lowered for the test and cleared after it; the
org's turn runs in the test's process, with cutoffs either side of the chunks' time.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from server.core.ch import get_client
from server.core.vectors.index import domain as vi
from server.core.vectors.index import methods
from server.core.vectors.index import state as index_state
from server.knowledge.app import vector_index_upgrade as upgrade
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.settings import settings
from tests.integration import _in_process, _vector_index
from tests.integration._eventually import eventually, overrides_adopted
from tests.integration._vector_search import (
    NS,
    PLACES,
    STATE_READ_S,
    SUBJECTS,
    Namespace,
    corpus,
    document_text,
    whole_scope,
)

pytestmark = pytest.mark.oldest_clickhouse

MIN_CHUNKS = "knowledge_vector_index_min_chunks"
_AUDITED = (
    "SELECT subject FROM loom.audit_log WHERE org = {org:String} AND event_type = {event:String}"
)


@pytest.fixture
async def http(control_plane_url: str) -> AsyncIterator[httpx.AsyncClient]:
    """A client of a deployment whose minimum chunk count is below the test's
    namespace, cleared again after the test."""
    token = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0, headers=headers) as c:
        lowered = await c.post("/v1/admin/settings.set", json={"name": MIN_CHUNKS, "value": 10})
        assert lowered.status_code == 200, lowered.text
        await overrides_adopted()
        try:
            yield c
        finally:
            cleared = await c.post(
                "/v1/admin/settings.set", json={"name": MIN_CHUNKS, "clear": True}
            )
            assert cleared.status_code == 200, cleared.text
            await overrides_adopted()


async def _turn(org: str, cutoff: int, model: str) -> tuple[int, list[dict[str, Any]], Any]:
    """The org's turn of the pass in this process: the namespaces it kept, the method and
    build rows after it, and the org's marker."""
    async with _in_process.stores():
        kept = await upgrade.keep(org, cutoff, model=model)
        rows = [
            r for r in await _vector_index.state_rows(org) if r["slot"] in (vi.METHOD, vi.BUILD)
        ]
        (marker,) = [
            r
            for r in await index_state.read_slots(DOCUMENT_INDEX, [methods.UPGRADE_SLOT], org=org)
            if r["namespace"] == methods.ORG_WIDE
        ]
    return kept, rows, marker


async def test_a_namespace_from_before_the_cutoff_keeps_its_scan_until_default_is_set(
    http: httpx.AsyncClient, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, MIN_CHUNKS, 10)
    ns = Namespace(http, "vs-upgrade", mint_test_token)
    added = await ns.op("knowledge.bulk_add", entries=corpus())
    assert len(added["written"]) == len(SUBJECTS) * len(PLACES), added
    model = added["embedding_model"]

    # A cutoff before the chunks: the namespace is newer, and only the marker is written.
    kept, rows, marker = await _turn(ns.org, int(time.time()) - 3600, model)
    assert (kept, rows) == (0, []), rows
    assert (marker["value"], marker["detail"]) == ("done", {"kept": 0, "past_min": 0})

    # A cutoff after them: the namespace is kept on the scan, with no build.
    kept, rows, marker = await _turn(ns.org, int(time.time()) + 3600, model)
    assert kept == 1
    assert [(r["slot"], r["value"], r["detail"]) for r in rows] == [
        (vi.METHOD, vi.CODES_FIRST, {"source": "upgrade"})
    ]
    assert marker["detail"] == {"kept": 1, "past_min": 1}

    async def audited() -> list[Any]:
        async with _in_process.stores():
            found = await get_client().query_all(
                _AUDITED, {"org": ns.org, "event": upgrade.KEPT_EVENT}
            )
        return [json.loads(r["subject"]) for r in found]

    assert await eventually(audited, max_wait=30.0, interval=1.0) == [{"kept": 1, "past_min": 1}]

    async def warned() -> dict[str, Any] | None:
        scope = whole_scope(await ns.op("knowledge.vector_search_status"))
        return scope if scope["source"] == "upgrade" else None

    scope = await eventually(warned, max_wait=STATE_READ_S, interval=1.0)
    assert (scope["configured"], scope["serving"]) == ("codes_first", "codes_first"), scope
    assert scope["warnings"] == [
        {
            "code": "kept_by_upgrade",
            "text": (
                "Kept on compressed scan by the upgrade although past the minimum size; "
                "choose the class default (HNSW) to adopt it."
            ),
        }
    ], scope

    # `default` adopts the class default: a reset and a queued build ask for its graph,
    # the warning leaves, and the build builds the graph, which searches then read.
    adopted = await ns.op("knowledge.vector_search_set", method="default")
    assert adopted["changed"] is True, adopted
    scope = whole_scope(adopted)
    assert (scope["configured"], scope["source"], scope["warnings"]) == ("hnsw", "default", [])
    async with _in_process.stores():
        rows = await _vector_index.state_rows(ns.org)
    held = {r["slot"]: (r["value"], r["detail"]) for r in rows}
    assert held[vi.METHOD] == ("default", {}), rows
    assert held[vi.RESET][1] == {"reason": vi.RESET_SET}, rows
    assert held[vi.BUILD][0] == vi.QUEUED and held[vi.BUILD][1]["method"] == "hnsw", rows
    async with _in_process.stores():
        state = await _vector_index.build_until_ready(ns.org, NS, model=model)
    assert state.asks_graph() and state.detail["rows"] == len(SUBJECTS) * len(PLACES)
    await ns.ranked_by(document_text("herons", "salt marsh"), "hnsw")
