"""A document namespace that follows the class default, `hnsw`, gets its graph with no
admin step once it holds the graph minimum's chunks and its sources have listed in full,
on a real ClickHouse (or Postgres, under the Postgres authority) and through the server:
the build's discovery queues the graph, the build builds it, and searches read it.

A defect these fail on: a namespace below the minimum queued, one past it not queued, a
queued row the build or a search does not take for a graph, a status that says a graph
is coming before the discovery found the namespace, a graph that misses a chunk written
while it was built, an audit row that does not say the graph was the discovery's, a
namespace queued while a source of it has not completed its first full listing or not
queued once it has, a discovery that moves while a server below its gate is live, a
build that moves while one below the staging table's migration is, and a namespace an
admin set to a scan queued.

The deployment's minimum chunk count is set for the test and cleared after it; the
discovery's turn of the org and the build's turns run in the test's process.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.core import instances
from server.core.ch import get_client
from server.core.vectors.index import build as engine
from server.core.vectors.index import domain as vi
from server.core.vectors.index import methods
from server.core.vectors.index import state as index_state
from server.knowledge.app import vector_index_discovery as discovery
from server.knowledge.app import vector_index_upgrade as upgrade
from server.knowledge.domain.sources import FIRST_FULL_KEY
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.settings import settings
from tests.integration import _in_process, _vector_index
from tests.integration._eventually import eventually, overrides_adopted
from tests.integration._source_states import rewrite_detail
from tests.integration._sources import seed_source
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
CHUNKS = len(SUBJECTS) * len(PLACES)
# The documents written while the build runs.
LATER = ("pelicans", "voles")
SOURCE = "field-notes"
_AUDITED = (
    "SELECT subject FROM loom.audit_log WHERE org = {org:String} AND event_type = {event:String}"
)
# The keys of the namespace's chunks of the model, and of its index rows.
_SCOPE = (
    "WHERE org = {org:String} AND namespace = {ns:String} AND embedding_model = {model:String} "
    "ORDER BY source_uri, chunk_idx"
)
_CHUNK_KEYS = f"SELECT source_uri, chunk_idx FROM loom.chunks {_SCOPE}"
_INDEX_KEYS = f"SELECT source_uri, chunk_idx FROM loom.chunk_vectors {_SCOPE}"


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


def _rows(answer: dict[str, Any]) -> set[tuple[str, int]]:
    return {(hit["source_uri"], hit["chunk_idx"]) for hit in answer["results"]}


async def _discover(org: str, model: str) -> tuple[discovery.Discovered, dict[str, Any]]:
    """The discovery's turn of the org in this process, and the namespace's state rows
    and the org's row after it, by slot."""
    async with _in_process.stores():
        turned = await discovery.discover(org, model=model)
        rows = {r["slot"]: r for r in await _vector_index.state_rows(org) if r["namespace"] == NS}
        (found,) = await index_state.read_slots(
            DOCUMENT_INDEX, [methods.DISCOVERY_SLOT], org=org, namespace=methods.ORG_WIDE
        )
    return turned, {**rows, methods.DISCOVERY_SLOT: found}


async def _keys(sql: str, org: str, model: str) -> list[tuple[Any, ...]]:
    async with _in_process.stores():
        rows = await get_client().query_all(sql, {"org": org, "ns": NS, "model": model})
    return [tuple(r.values()) for r in rows]


def _past_fill(state: vi.IndexState) -> bool:
    """The build has filled its staging table and is not ready yet."""
    after = (
        vi.PHASE_MERGE,
        vi.PHASE_MATERIALIZE,
        vi.PHASE_VERIFY,
        vi.PHASE_REPLACE,
        vi.PHASE_CATCH_UP,
    )
    return state.build == vi.BUILDING and state.detail.get("phase") in after


async def test_a_namespace_past_the_minimum_is_built_with_no_admin_step(
    http: httpx.AsyncClient, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ns = Namespace(http, "vs-auto", mint_test_token)
    added = await ns.op("knowledge.bulk_add", entries=corpus())
    assert len(added["written"]) == CHUNKS, added
    model = added["embedding_model"]
    query = document_text("herons", "salt marsh")
    exact = await ns.search(query, brute_force=True)

    # No discovery has run: the namespace reads below the minimum, and searches name it.
    scope = whole_scope(await ns.op("knowledge.vector_search_status"))
    assert (scope["configured"], scope["source"]) == ("hnsw", "default"), scope
    assert (scope["phase"], scope["reason"]) == ("below_minimum", "below_min_size"), scope
    scanned = await ns.search(query)
    assert scanned["vector_index_skipped"] == [{"namespace": NS, "reason": "below_min_size"}]

    # Below a minimum past its chunks, the discovery queues nothing.
    monkeypatch.setattr(settings, MIN_CHUNKS, CHUNKS + 1)
    turned, rows = await _discover(ns.org, model)
    assert turned == discovery.Discovered(0, False) and set(rows) == {methods.DISCOVERY_SLOT}
    assert rows[methods.DISCOVERY_SLOT]["detail"] == {vi.WAITING: [], vi.OVER_BUDGET: []}

    # Past it, with no source to wait for: a reset with the reason `auto`, then the queued
    # graph.
    monkeypatch.setattr(settings, MIN_CHUNKS, 10)
    turned, rows = await _discover(ns.org, model)
    assert turned == discovery.Discovered(1, False), rows
    assert rows[vi.RESET]["detail"] == {"reason": vi.RESET_AUTO}, rows
    assert rows[vi.BUILD]["value"] == vi.QUEUED and rows[vi.BUILD]["detail"]["method"] == "hnsw"
    assert vi.METHOD not in rows

    # Documents written once the build has filled its staging table are in the graph when
    # searches move to it, each chunk once.
    async with _in_process.stores():
        await _vector_index.build_until(ns.org, NS, model=model, done=_past_fill)
    later = [
        {"source_uri": f"doc://{s}/{p.replace(' ', '-')}", "content": document_text(s, p)}
        for s in LATER
        for p in PLACES
    ]
    written = await ns.op("knowledge.bulk_add", entries=later)
    assert len(written["written"]) == len(later), written
    async with _in_process.stores():
        state = await _vector_index.build_until_ready(ns.org, NS, model=model)
    assert state.asks_graph(), state.detail
    chunks = await _keys(_CHUNK_KEYS, ns.org, model)
    assert len(chunks) == CHUNKS + len(later)
    assert await _keys(_INDEX_KEYS, ns.org, model) == chunks
    through = await ns.ranked_by(query, "hnsw")
    assert through["vector_index_skipped"] == [] and _rows(through) == _rows(exact)
    newer = document_text(LATER[0], "salt marsh")
    through = await ns.ranked_by(newer, "hnsw")
    assert _rows(through) == _rows(await ns.search(newer, brute_force=True))

    async def ready() -> dict[str, Any] | None:
        found = whole_scope(await ns.op("knowledge.vector_search_status"))
        return found if found["serving"] == "hnsw" else None

    scope = await eventually(ready, max_wait=STATE_READ_S, interval=1.0)
    assert (scope["source"], scope["phase"], scope["reason"]) == ("default", "ready", ""), scope

    async def audited() -> list[Any]:
        async with _in_process.stores():
            found = await get_client().query_all(
                _AUDITED, {"org": ns.org, "event": engine.METHOD_SERVING_EVENT}
            )
        return [json.loads(r["subject"]) for r in found]

    (subject,) = await eventually(audited, max_wait=30.0, interval=1.0)
    assert subject["reason"] == vi.RESET_AUTO, subject

    # A namespace the discovery queued is not queued again.
    turned, _ = await _discover(ns.org, model)
    assert turned == discovery.Discovered(0, False)


async def test_a_namespace_waits_for_its_sources_first_full_listing(
    http: httpx.AsyncClient, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch, ch_client: Any
) -> None:
    monkeypatch.setattr(settings, MIN_CHUNKS, 10)
    ns = Namespace(http, "vs-auto-source", mint_test_token)
    added = await ns.op("knowledge.bulk_add", entries=corpus())
    assert len(added["written"]) == CHUNKS, added
    model = added["embedding_model"]
    seed_source(ch_client, ns.org, NS, SOURCE)

    # Its source has not completed a full listing: no reset and no build, and the org's
    # row lists the namespace as waiting, which its status reads.
    turned, rows = await _discover(ns.org, model)
    assert turned == discovery.Discovered(0, False) and set(rows) == {methods.DISCOVERY_SLOT}
    assert rows[methods.DISCOVERY_SLOT]["detail"] == {vi.WAITING: [NS], vi.OVER_BUDGET: []}

    async def waiting() -> dict[str, Any] | None:
        found = whole_scope(await ns.op("knowledge.vector_search_status"))
        return found if found["reason"] == "backfill_pending" else None

    scope = await eventually(waiting, max_wait=STATE_READ_S, interval=1.0)
    assert (scope["configured"], scope["source"], scope["phase"]) == ("hnsw", "default", "queued")
    assert scope["serving"] in ("exact", "codes_first"), scope

    async def unnamed() -> dict[str, Any] | None:
        # A search names no reason for a namespace that waits for its sources.
        answer = await ns.search(document_text("otters", "north ridge"))
        return answer if answer["vector_index_skipped"] == [] else None

    scanned = await eventually(unnamed, max_wait=STATE_READ_S, interval=1.0)
    assert scanned["vector_methods"] == ["brute_force"], scanned

    # The source records the end of its first full listing: the next turn queues the
    # graph, and the build builds it with no admin step.
    listed = datetime.now(UTC).isoformat()
    rewrite_detail(ch_client, ns.org, NS, SOURCE, lambda d: {**d, FIRST_FULL_KEY: listed})
    turned, rows = await _discover(ns.org, model)
    assert turned == discovery.Discovered(1, False), rows
    assert rows[vi.RESET]["detail"] == {"reason": vi.RESET_AUTO}, rows
    assert rows[vi.BUILD]["value"] == vi.QUEUED and rows[vi.BUILD]["detail"]["method"] == "hnsw"
    assert rows[methods.DISCOVERY_SLOT]["detail"] == {vi.WAITING: [], vi.OVER_BUDGET: []}
    async with _in_process.stores():
        state = await _vector_index.build_until_ready(ns.org, NS, model=model)
    assert state.asks_graph() and state.detail["rows"] == CHUNKS, state.detail
    await ns.ranked_by(document_text("otters", "north ridge"), "hnsw")


async def test_nothing_moves_while_an_older_server_is_live(
    http: httpx.AsyncClient, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a live server stubbed below the gate of the graphs of the class default no
    org is due and a pass of the discovery reads and writes nothing; with one below the
    staging table's migration a graph the discovery queued before waits `queued`."""
    monkeypatch.setattr(settings, MIN_CHUNKS, 10)
    ns = Namespace(http, "vs-auto-fleet", mint_test_token)
    added = await ns.op("knowledge.bulk_add", entries=corpus())
    model = added["embedding_model"]
    async with _in_process.stores():
        # The upgrade's marker, with a cutoff before the chunks: the org is due.
        await upgrade.keep(ns.org, int(time.time()) - 3600, model=model)
    below = False

    async def fleet_state(ch: Any, migration: int) -> bool:
        return not below or migration < vi.DEFAULT_GRAPH_MIGRATION

    monkeypatch.setattr(instances, "fleet_state", fleet_state)
    async with _in_process.stores():
        due = await discovery.due()
    assert due is not None and ns.org in due.orgs

    below = True
    discovery.reset()
    async with _in_process.stores():
        assert await discovery.due() is None
        passed = await discovery.run_once(
            model=lambda: model, check_stop=lambda: None, note_failure=lambda e, what: None
        )
        found = await index_state.read_slots(
            DOCUMENT_INDEX, [methods.DISCOVERY_SLOT], org=ns.org, namespace=methods.ORG_WIDE
        )
        rows = [r for r in await _vector_index.state_rows(ns.org) if r["namespace"] == NS]
    assert (passed, found, rows) == ({}, [], [])

    # A graph queued before waits for the server: the build's turn writes nothing.
    turned, rows = await _discover(ns.org, model)
    assert turned == discovery.Discovered(1, False), rows
    read_below_both = instances.read_below_both

    async def staging_live(ch: Any, migration: int, later: int) -> instances.Below:
        below = await read_below_both(ch, migration, later)
        return below._replace(lowest_live=DOCUMENT_INDEX.staging_migration - 1)

    monkeypatch.setattr(instances, "read_below_both", staging_live)
    async with _in_process.stores():
        assert await _vector_index.turn(ns.org, NS, model=model) == engine.WAITING_FLEET
        state = await index_state.build_state(DOCUMENT_INDEX, ns.org, NS)
    assert (state.build, state.detail) == (vi.QUEUED, rows[vi.BUILD]["detail"])


async def test_a_namespace_an_admin_set_to_a_scan_is_never_queued(
    http: httpx.AsyncClient, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, MIN_CHUNKS, 10)
    ns = Namespace(http, "vs-auto-scan", mint_test_token)
    added = await ns.op("knowledge.bulk_add", entries=corpus())
    assert len(added["written"]) == CHUNKS, added
    switched = await ns.op("knowledge.vector_search_set", method="codes_first")
    assert switched["changed"] is True, switched

    turned, rows = await _discover(ns.org, added["embedding_model"])

    assert turned == discovery.Discovered(0, False)
    # The set's own queued row, of the scan, which the build turns off: no reset, no graph.
    assert vi.RESET not in rows and rows[vi.BUILD]["detail"]["method"] == "codes_first", rows
