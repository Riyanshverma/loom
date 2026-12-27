"""`knowledge.vector_search_set` and `knowledge.vector_search_status`, on a real
ClickHouse and through the server: a namespace set to `hnsw` gets an index built from
the documents it holds, searches rank through it and return the rows brute force
returns, and a namespace set back to `brute_force` is ranked by the class's scan and
loses its partition.

A defect these fail on: a set that writes no method row, a build that finds nothing to
do after the set, a status that says a graph serves while searches scan, a dry run that
writes or answers no figure, a refusal that writes, a `brute_force` set that leaves
searches on the index or does not name the scan it resolved to, a partition left behind
once the method is off, and a scope listed for a call's latency reading.

The deployment's minimum chunk count is lowered for the test and cleared after it; the
build's turns run in the test's process.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from server.core.ch import get_client
from server.core.vectors.index import build as engine
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import VECTOR_CLASSES
from server.knowledge.app import vector_index_build as build
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.observability import events_stream
from tests.integration import _in_process, _vector_index
from tests.integration._eventually import overrides_adopted
from tests.integration._vector_search import (
    NS,
    PLACES,
    SUBJECTS,
    Namespace,
    corpus,
    document_text,
    whole_scope,
)

pytestmark = pytest.mark.oldest_clickhouse

MIN_CHUNKS = "knowledge_vector_index_min_chunks"


def _rows(answer: dict[str, Any]) -> set[tuple[str, int]]:
    return {(hit["source_uri"], hit["chunk_idx"]) for hit in answer["results"]}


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


async def _index_rows(org: str) -> int:
    ch = get_client()
    await ch.connect()
    try:
        row = await ch.query_one(
            "SELECT count() AS n FROM loom.chunk_vectors WHERE org = {org:String}", {"org": org}
        )
        return int((row or {}).get("n") or 0)
    finally:
        await ch.disconnect()


async def _turned_off(org: str) -> str:
    """The build's turn for a namespace whose method is a scan, with no wait:
    every search of the test has read the method by the time this runs, and the fill
    statements of its build ran in this process and have returned."""

    async def no_fill_runs(spec: vi.IndexSpec, org: str, namespaces: Any) -> float:
        return 0.0

    whole_after_ms, engine.whole_after_ms = engine.whole_after_ms, lambda: 0
    unread_after_ms, engine.unread_after_ms = engine.unread_after_ms, lambda: 0
    fill_wait = index_state.fill_wait_seconds
    index_state.fill_wait_seconds = no_fill_runs
    try:
        async with _in_process.stores():
            state = await index_state.build_state(DOCUMENT_INDEX, org, NS)
            return await engine.turn_off(build.DOCUMENTS, state)
    finally:
        engine.whole_after_ms = whole_after_ms
        engine.unread_after_ms = unread_after_ms
        index_state.fill_wait_seconds = fill_wait


async def test_a_namespace_set_to_hnsw_is_searched_through_its_index_and_back(
    http: httpx.AsyncClient, mint_test_token: Any
) -> None:
    ns = Namespace(http, "vs-option", mint_test_token)
    added = await ns.op("knowledge.bulk_add", entries=corpus())
    chunks = len(SUBJECTS) * len(PLACES)
    assert len(added["written"]) == chunks, added
    query = document_text("herons", "salt marsh")
    exact = await ns.search(query, brute_force=True)
    assert len(_rows(exact)) == 5

    before = await ns.op("knowledge.vector_search_status")
    held = whole_scope(before)
    assert (held["configured"], held["source"]) == ("hnsw", "default"), before
    assert held["serving"] in ("exact", "codes_first") and held["refused"] == {}, before
    # No discovery has run: the namespace that follows the class default reads below the
    # graph minimum until the build's hourly discovery finds it past it.
    assert held["rows"] == chunks and held["reason"] == "below_min_size", before
    assert held["phase"] == "below_minimum", before
    (documents,) = [c for c in before["classes"] if c["vector_class"] == "documents"]
    assert documents["embedding_model"] == added["embedding_model"]
    scan = held["serving"]

    # A dry run answers what a set would cost, and writes nothing.
    dry = await ns.op("knowledge.vector_search_set", method="hnsw", dry_run=True)
    assert dry["changed"] is False and dry["dry_run"]["method"] == "hnsw", dry
    assert dry["dry_run"]["memory_bytes"] > 0 and dry["dry_run"]["storage_bytes"] > 0, dry
    assert [c["vector_class"] for c in dry["classes"]] == ["documents"], dry
    assert whole_scope(await ns.op("knowledge.vector_search_status"))["source"] == "default"

    switched = await ns.op("knowledge.vector_search_set", method="hnsw")
    assert switched["changed"] is True and switched["dry_run"]["method"] == "hnsw", switched
    set_to = whole_scope(switched)
    assert (set_to["configured"], set_to["source"]) == ("hnsw", "override"), switched
    assert set_to["serving"] == scan, switched
    again = await ns.op("knowledge.vector_search_set", method="hnsw")
    assert again["changed"] is False, again

    # The build copies the documents the namespace held before the set.
    async with _in_process.stores():
        state = await _vector_index.build_until_ready(ns.org, NS, model=added["embedding_model"])
    assert state.detail["rows"] == chunks, state.detail
    through = await ns.ranked_by(query, "hnsw")
    assert through["vector_index_skipped"] == [] and "degraded" not in through
    assert _rows(through) == _rows(exact)

    ready = whole_scope(await ns.op("knowledge.vector_search_status"))
    assert (ready["configured"], ready["serving"], ready["phase"]) == ("hnsw", "hnsw", "ready")
    assert (ready["reason"], ready["detail"]) == ("", ""), ready
    assert ready["indexed_rows"] == chunks and ready["parts"] >= 1, ready
    assert ready["built_at"] and ready["verified_at"] and ready["storage_bytes"] > 0, ready

    back = await ns.op("knowledge.vector_search_set", method="brute_force")
    assert back["changed"] is True, back
    # Every field of the entry: a method's set names no bounding setting, reason or count.
    assert back["applied"] == [
        {
            "field": "method",
            "requested": "brute_force",
            "served": scan,
            "setting": None,
            "reason": None,
            "left_out": None,
        }
    ]
    assert (whole_scope(back)["configured"], whole_scope(back)["serving"]) == (scan, scan), back
    scanned = await ns.ranked_by(query, "brute_force")
    assert scanned["vector_index_skipped"] == [] and "degraded" not in scanned
    assert _rows(scanned) == _rows(exact)

    assert await _index_rows(ns.org) == chunks  # held until the build's turn drops it
    assert await _turned_off(ns.org) == vi.OFF
    assert await _index_rows(ns.org) == 0
    after = await ns.search(query)
    assert after["vector_methods"] == ["brute_force"] and _rows(after) == _rows(exact)
    off = whole_scope(await ns.op("knowledge.vector_search_status"))
    assert (off["configured"], off["serving"], off["phase"]) == (scan, scan, "ready"), off


async def test_a_dry_run_below_the_minimum_warns_and_a_refusal_writes_nothing(
    http: httpx.AsyncClient, mint_test_token: Any
) -> None:
    ns = Namespace(http, "vs-refused", mint_test_token)
    added = await ns.op("knowledge.add", source_uri="doc://one", content="one short note")
    assert added["embedding_model"]

    # Below the size a graph pays off from: a warning that names the setting, no refusal.
    dry = await ns.op("knowledge.vector_search_set", method="hnsw", dry_run=True)
    warned = {w["code"]: w for w in dry["dry_run"]["warnings"]}
    assert warned["below_min_size"]["setting"] == MIN_CHUNKS, dry
    assert dry["changed"] is False, dry

    # A scope the class does not have, and a method the class does not serve.
    for body, reason in (
        ({"method": "hnsw", "vector_class": "memory", "scope": "nowhere"}, "invalid_scope"),
        ({"method": "ivf", "vector_class": "memory"}, "method_unavailable"),
    ):
        for dry_run in (True, False):
            refused = await ns.post("knowledge.vector_search_set", dry_run=dry_run, **body)
            assert refused.status_code == 422, refused.text[:300]
            assert refused.json()["detail"]["reason"] == reason, refused.text[:300]
    unknown = await ns.post("knowledge.vector_search_set", method="graph9")
    assert unknown.status_code == 422, unknown.text[:300]

    status = await ns.op("knowledge.vector_search_status")
    assert whole_scope(status)["source"] == "default", status
    async with _in_process.stores():
        rows = await _vector_index.state_rows(ns.org)
    assert rows == []


async def test_a_call_over_its_budget_lists_no_scope(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A call over its latency budget leaves a reading on `loom.events` in its namespace
    (`events_stream`), which records that the call ran and holds no vector. A namespace
    that holds nothing else lists no scope of any class; fails when a class counts the
    reading as a row of its vectors."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as client:
        ns = Namespace(client, "vs-slow-call", mint_test_token)
        reading = events_stream.to_event(
            events_stream.BUDGET_VIOLATION_KIND,
            {"org": ns.org, "namespace": NS, "operation": "knowledge.search", "budget_ms": 0},
        )
        ch_client.insert("loom.events", [list(reading.values())], column_names=list(reading))
        status = await ns.op("knowledge.vector_search_status")
    assert [block["scopes"] for block in status["classes"]] == [[]] * len(VECTOR_CLASSES), status
