"""Vector method slots this build reads but does not write, on a real ClickHouse (and
Postgres under the Postgres authority) and through the server: the status reports the
default method of every vector class; a namespace with no `method` row is scanned
although the documents default is `hnsw`, named below the graph minimum; a method a
newer build may store (`ivf` of a class other than documents, a slot of another class,
a word no build knows) is searched by the exact scan; and a `brute_force` set over such
a row writes the class's scan.

A defect these fail on: a status that drops a class or its default, or names a table
read exactly that the deployment holds coded (or the reverse); a search that reads a
graph for a namespace whose method no row sets; a stored method this build does not
serve that a search reads as anything but the scan, or that changes which rows a search
returns; and a `brute_force` set that answers "unchanged" over another stored method.

Each case writes its rows before the org's first read, so the server reads them at its
first read of the org's state rather than after its cache period.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from server.core.vectors.index import classes
from server.core.vectors.index import domain as vi
from tests.fixtures.vector_state import with_method
from tests.integration import _in_process, _vector_index
from tests.integration._resources import past_rate_limit, unique_org

NS = "docs"
SUBJECTS = ("otters", "herons", "badgers", "lynxes", "marmots", "ibises", "tapirs", "gannets")
PLACES = ("north ridge", "salt marsh", "birch grove", "tidal flat", "chalk quarry")
QUERIES = (
    "herons wading in the salt marsh",
    "otters at the north ridge",
    "a lynx in the birch grove",
    "marmots on the chalk quarry",
    "gannets over the tidal flat",
)
# Every vector column the deployment holds with a Quantized codec.
_CODED = (
    "SELECT table, name FROM system.columns "
    "WHERE database = 'loom' AND compression_codec LIKE '%Quantized(%'"
)


def _documents() -> list[dict[str, str]]:
    return [
        {"source_uri": f"doc://{s}/{p.replace(' ', '-')}", "content": f"{s} {s} at the {p}"}
        for s in SUBJECTS
        for p in PLACES
    ]


def _scope(status: dict[str, Any], cls: str, scope: str = "") -> dict[str, Any]:
    """One scope of a status answer; {} when its class lists none of that id."""
    (block,) = [c for c in status["classes"] if c["vector_class"] == cls]
    return next((s for s in block["scopes"] if s["scope"] == scope), {})


def _ranked(answer: dict[str, Any]) -> list[tuple[float, str, int]]:
    """The hits nearest first, two at one distance in key order, whichever a scan
    returned first."""
    return sorted(
        (round(hit["distance"], 6), hit["source_uri"], hit["chunk_idx"])
        for hit in answer["results"]
    )


class _Namespace:
    def __init__(self, http: httpx.AsyncClient, label: str, mint: Any) -> None:
        self.http, self.org = http, unique_org(label)
        admin = mint(org=self.org, namespaces=[NS], roles=["admin", "writer"], subject="ada")
        self.headers = {"Authorization": f"Bearer {admin}"}

    async def op(self, name: str, **body: Any) -> dict[str, Any]:
        sent = {"org": self.org, "namespace": NS, **body}
        r = await past_rate_limit(
            lambda: self.http.post(f"/v1/{name}", json=sent, headers=self.headers)
        )
        assert r.status_code == 200, f"{name}: {r.status_code} {r.text[:300]}"
        return r.json()

    async def filled(self) -> None:
        added = await self.op("knowledge.bulk_add", entries=_documents())
        assert len(added["written"]) == len(SUBJECTS) * len(PLACES), added

    async def search(self, query: str, **over: Any) -> dict[str, Any]:
        asked = {"search_mode": "semantic", "collapse_sections": False, "top_k": 5, **over}
        return await self.op("knowledge.search", query=query, namespace_scope="this", **asked)


@pytest.fixture
async def http(control_plane_url: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:
        yield c


async def _write(org: str, cls: classes.VectorClass, scope: str, method: str) -> None:
    async with _in_process.stores():
        await with_method(org, NS, cls, scope, method)


async def _methods(org: str) -> list[str]:
    """The value of each `method` row of the org's namespaces."""
    async with _in_process.stores():
        rows = await _vector_index.state_rows(org)
    return [r["value"] for r in rows if r["slot"] == vi.METHOD]


async def _exact_tables() -> dict[str, list[str]]:
    """Each class's tables whose vector column the deployment holds without a codec."""
    async with _in_process.stores() as ch:
        coded = {(r["table"], r["name"]) for r in await ch.query_all(_CODED)}
    return {
        cls: sorted({t for t, col in classes.columns_of(cls) if (t, col) not in coded})
        for cls in classes.VECTOR_CLASSES
    }


async def test_a_fresh_deployment_reports_a_default_for_every_class(
    http: httpx.AsyncClient, mint_test_token: Any
) -> None:
    ns = _Namespace(http, "vm-defaults", mint_test_token)
    status = await ns.op("knowledge.vector_search_status")
    exact = await _exact_tables()
    assert [(c["vector_class"], c["default"], c["exact_tables"]) for c in status["classes"]] == [
        (
            cls,
            "hnsw" if cls == "documents" else "codes_first",
            [] if cls == "documents" else exact[cls],
        )
        for cls in classes.VECTOR_CLASSES
    ]
    # An empty namespace holds no vectors and no state row: no class lists a scope.
    assert [c["scopes"] for c in status["classes"]] == [[]] * len(classes.VECTOR_CLASSES)
    # Neither table has a codec on any deployment.
    assert "code_chunks_prefix" in exact["code"]
    assert "query_nodes" in exact["other"]

    # The documents default is reported, and no search reads it: a namespace whose
    # method no row sets is scanned, below the graph minimum, which the search names.
    await ns.filled()
    answer = await ns.search(QUERIES[0])
    assert (answer["vector_methods"], answer["vector_index_skipped"]) == (
        ["brute_force"],
        [{"namespace": NS, "reason": "below_min_size"}],
    )


@pytest.mark.parametrize(
    ("cls", "scope", "method"),
    [("code", "repo@main", "ivf"), ("documents", "", "graph9")],
)
async def test_a_method_this_build_does_not_serve_reads_as_the_exact_scan(
    http: httpx.AsyncClient,
    mint_test_token: Any,
    cls: classes.VectorClass,
    scope: str,
    method: str,
) -> None:
    ns = _Namespace(http, "vm-unserved", mint_test_token)
    await _write(ns.org, cls, scope, method)
    await ns.filled()
    # A row of another class leaves the documents scope on its default, `hnsw`, below the
    # graph minimum; a word no build knows is the exact scan, which names no reason.
    skipped = [{"namespace": NS, "reason": "below_min_size"}] if cls != "documents" else []
    for query in QUERIES:
        served = await ns.search(query)
        assert (served["vector_methods"], served["vector_index_skipped"]) == (
            ["brute_force"],
            skipped,
        )
        exact = await ns.search(query, brute_force=True)
        assert _ranked(served) == _ranked(exact) and len(_ranked(served)) == 5, query
    status = await ns.op("knowledge.vector_search_status")
    for held in (_scope(status, "documents"), _scope(status, cls, scope)):
        assert held["serving"] in ("exact", "codes_first"), status
    if cls == "documents":  # the row the searches read, as written
        assert await _methods(ns.org) == [method]


@pytest.mark.parametrize("method", ["ivf", "graph9"])
async def test_brute_force_set_replaces_a_stored_unknown_method(
    http: httpx.AsyncClient, mint_test_token: Any, method: str
) -> None:
    ns = _Namespace(http, "vm-replace", mint_test_token)
    await _write(ns.org, "documents", "", method)
    replaced = await ns.op("knowledge.vector_search_set", method="brute_force")
    (applied,) = replaced["applied"]
    assert replaced["changed"] is True and applied["requested"] == "brute_force", replaced
    assert applied["served"] in ("exact", "codes_first"), replaced
    assert _scope(replaced, "documents")["configured"] == applied["served"], replaced
    assert await _methods(ns.org) == [applied["served"]]
    again = await ns.op("knowledge.vector_search_set", method="brute_force")
    assert again["changed"] is False, again
