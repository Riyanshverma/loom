"""The `ivf` method of a document namespace, on a real ClickHouse (and Postgres under the
Postgres authority) and through the server: a namespace whose `method` row says `ivf`
has its coded copy, which its writes fill, clustered by the build's turns, run in the
test's process. Below the scan threshold it is `ready` as one cluster, and its searches
read the whole copy and return the rows the exact scan returns, or rows that tie its
last. Past it the copy is clustered, checked and served: a search reads the clusters
nearest its query, finds the rows the exact scan ranks, finds a chunk written since in
the fresh tier, names the probes the threshold cut, and answers no other principal; a
user erasure moves every cluster to the mean of the rows left, as a new generation, and
deletes every generation taken before it.

A defect these fail on: a write that leaves a chunk out of the copy, a copy that drops a
chunk's label columns, or a build that never writes `ready`; a search of a copy read
whole that does not read it, that returns a row farther than the scan's last, or that
leaves out a row nearer than the scan's last for one that ties it; a clustered build
that never serves, a clustered read below the recall floor, one that misses a row
written after the training, one whose cut probes the answer does not name, one that
answers another org or a caller with no role on the namespace; an erasure after which an
erased row is returned, or a generation taken before it is left or still serves; and a
status with no `ivf` block, or one that does not say why the copy is read whole.

The test writes the method row `knowledge.vector_search_set` writes for `ivf` through
the state module. The clustered case sets the scan threshold and the rows a
cluster aims for at their least, in this process for the build's turns and on the
server for its reads, and seeds ten thousand chunks: ten topics, each of words of its
own, so each topic's chunks are one another's nearest.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import string
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from typing import Any

import httpx
import pytest

from server.core.vectors.index import domain as vi
from server.settings import settings
from tests.integration import _in_process, _vector_index
from tests.integration._eventually import eventually, overrides_adopted
from tests.integration._resources import past_rate_limit, unique_org
from tests.integration._vector_search import whole_scope

NS = "docs"
SUBJECTS = ("otters", "herons", "badgers", "lynxes", "marmots", "ibises", "tapirs", "gannets")
PLACES = ("north ridge", "salt marsh", "birch grove", "tidal flat", "chalk quarry")
QUERIES = ("herons wading in the salt marsh", "a lynx in the birch grove")
# A search may trust the state it read for one cache period.
STATE_READ_S = vi.STATE_CACHE_SECONDS + 15.0
_COPIED = (
    "SELECT source_uri, chunk_idx, cid, set_id, label_set_id, reach_removed "
    "FROM loom.chunk_ivf WHERE org = {org:String} AND namespace = {ns:String} "
    "ORDER BY source_uri, chunk_idx"
)
_CHUNKS = (
    "SELECT source_uri, chunk_idx, label_set_id, reach_removed FROM loom.chunks "
    "WHERE org = {org:String} AND namespace = {ns:String} AND embedding_dim > 0 "
    "AND doc_superseded_at IS NULL ORDER BY source_uri, chunk_idx"
)
# The clustered case: the scan threshold and a cluster's rows at their least, and ten
# topics of a little over a thousand chunks, so the build trains ten clusters and a
# read of all ten passes the threshold.
SCAN_ROWS = 10_000
CLUSTER_ROWS = 1_000
TOPICS, PER_TOPIC, TOPIC_WORDS = 10, 1_060, 24
# The documents of the first topic an end user writes, erased later.
ERASED_USER, ERASED_DOCS = "erin", 40
BULK = 500
_COPY_SPREAD = (
    "SELECT countIf(cid = 0) AS fresh, count() AS n, uniqExact(cid) AS clusters "
    "FROM loom.chunk_ivf WHERE org = {org:String} AND namespace = {ns:String}"
)
_STORED_CHUNKS = (
    "SELECT count() AS n FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String} "
    "AND embedding_dim > 0 AND doc_superseded_at IS NULL"
)
_GENERATIONS = (
    "SELECT DISTINCT generation FROM loom.vector_centroids "
    "WHERE org = {org:String} AND namespace = {ns:String} ORDER BY generation"
)
_USER_COPY_ROWS = (
    "SELECT count() AS n FROM loom.chunk_ivf "
    "WHERE org = {org:String} AND namespace = {ns:String} AND user_id = {uid:String}"
)


def _documents() -> list[dict[str, str]]:
    return [
        {"source_uri": f"doc://{s}/{p.replace(' ', '-')}", "content": f"{s} {s} at the {p}"}
        for s in SUBJECTS
        for p in PLACES
    ]


def _rows(answer: dict[str, Any]) -> set[tuple[str, int]]:
    return {(hit["source_uri"], hit["chunk_idx"]) for hit in answer["results"]}


async def _ready_scope(op: Callable[..., Awaitable[dict[str, Any]]]) -> dict[str, Any]:
    """The documents whole-namespace scope once a status names it `ready`: the phase is
    that of the state the answering process read, which it trusts for one cache period,
    and the build's turns run in the test's process."""

    async def ready() -> dict[str, Any] | None:
        scope = whole_scope(await op("knowledge.vector_search_status"))
        return scope if scope["phase"] == vi.READY else None

    found = await eventually(
        ready, max_wait=STATE_READ_S, interval=1.0, description="a ready status"
    )
    assert found is not None
    return found


@pytest.fixture
async def http(control_plane_url: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:
        yield c


async def test_an_ivf_namespace_below_the_threshold_reads_its_whole_copy(
    http: httpx.AsyncClient, mint_test_token: Any
) -> None:
    org = unique_org("ivf-one-cluster")
    admin = mint_test_token(org=org, namespaces=[NS], roles=["admin", "writer"], subject="ada")
    headers = {"Authorization": f"Bearer {admin}"}

    async def op(name: str, **body: Any) -> dict[str, Any]:
        sent = {"org": org, "namespace": NS, **body}
        r = await past_rate_limit(lambda: http.post(f"/v1/{name}", json=sent, headers=headers))
        assert r.status_code == 200, f"{name}: {r.status_code} {r.text[:300]}"
        return r.json()

    async def search(query: str, **over: Any) -> dict[str, Any]:
        asked = {"search_mode": "semantic", "collapse_sections": False, "top_k": 5, **over}
        return await op("knowledge.search", query=query, namespace_scope="this", **asked)

    async with _in_process.stores():
        await _vector_index.set_method(org, NS, vi.IVF)
    added = await op("knowledge.bulk_add", entries=_documents())
    assert len(added["written"]) == len(SUBJECTS) * len(PLACES), added

    async with _in_process.stores() as ch:
        outcomes = await _vector_index.ivf_until_ready(org, NS)
        params = {"org": org, "ns": NS}
        chunks = await ch.query_all(_CHUNKS, params)
        copied = await ch.query_all(_COPIED, params)
    assert outcomes[-1] == vi.READY, outcomes
    # every live chunk that holds a vector, in the fresh tier and set 0, its labels kept
    assert chunks and [{**r, "cid": 0, "set_id": 0} for r in chunks] == copied

    scope = await _ready_scope(op)
    assert (scope["configured"], scope["serving"], scope["ivf"] is None) == (vi.IVF, vi.IVF, False)
    assert (scope["generation"], scope["clusters"], scope["phase"]) == (0, None, vi.READY), scope
    assert scope["reason"] == "one_cluster", scope
    assert "vector_method_threshold_documents" in scope["detail"], scope

    for query in QUERIES:

        async def through_clusters(asked: str = query) -> dict[str, Any] | None:
            answer = await search(asked)
            return answer if answer["vector_methods"] == [vi.IVF] else None

        served = await eventually(
            through_clusters, max_wait=STATE_READ_S, interval=1.0, description="an ivf search"
        )
        exact = await search(query, brute_force=True)
        assert served is not None
        # Documents that share only a place or a subject with the query tie, and of the
        # rows tied at the fifth place each read keeps its own: this one the first by
        # key, the scan those ClickHouse returns first. Every row the scan ranks nearer
        # than that place is served.
        reference = _ranked(exact)
        floor = min(reference.values())
        nearer = {key for key, similarity in reference.items() if similarity > floor + _TIE}
        assert nearer <= _rows(served), query
        assert _found(served, exact) == 5 and len(_rows(served)) == 5, query


def _topics() -> list[list[str]]:
    """Each topic's words, of seven letters drawn at random: the words of two topics
    share few trigrams, so a chunk's nearest chunks are of its own topic."""
    rng = random.Random(7)
    return [
        ["".join(rng.choices(string.ascii_lowercase, k=7)) for _ in range(TOPIC_WORDS)]
        for _ in range(TOPICS)
    ]


def _said(words: Sequence[str], rng: random.Random, n: int = 7) -> str:
    return " ".join(rng.sample(list(words), n))


# Two similarities closer than this tie.
_TIE = 1e-4


def _ranked(answer: dict[str, Any]) -> dict[tuple[str, int], float]:
    return {(hit["source_uri"], hit["chunk_idx"]): hit["similarity"] for hit in answer["results"]}


def _found(served: dict[str, Any], exact: dict[str, Any]) -> int:
    """The served hits among the exact scan's, a hit that ties the scan's last counted."""
    reference = _ranked(exact)
    floor = min(reference.values())
    return sum(
        1
        for key, similarity in _ranked(served).items()
        if key in reference or similarity >= floor - _TIE
    )


def _clamp(answer: dict[str, Any]) -> dict[str, Any] | None:
    return next((a for a in answer.get("applied") or [] if a["field"] == "probes"), None)


@contextlib.asynccontextmanager
async def _server_setting(base: str, name: str, value: int) -> AsyncIterator[None]:
    """Setting `name` at `value` in every process of the server, through the admin
    route, for the block."""
    key = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    async with httpx.AsyncClient(base_url=base, headers=headers, timeout=30) as admin:
        made = await admin.post("/v1/admin/settings.set", json={"name": name, "value": value})
        assert made.status_code == 200, made.text[:300]
        try:
            await overrides_adopted()
            yield
        finally:
            cleared = await admin.post("/v1/admin/settings.set", json={"name": name, "clear": True})
            assert cleared.status_code == 200, cleared.text[:300]
            await overrides_adopted()


@pytest.mark.slow
async def test_a_clustered_ivf_namespace_serves_through_its_clusters(
    http: httpx.AsyncClient,
    control_plane_url: str,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Neither org id holds a word a refusal must not: a refusal quotes its org.
    org, other_org = unique_org("clustered"), unique_org("clustered-other")
    writer = mint_test_token(org=org, namespaces=[NS], roles=["admin", "writer"], subject="ada")
    erin = mint_test_token(org=org, namespaces=[NS], read_user_id=ERASED_USER, subject="erin")
    org_admin = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"], subject="ops"
    )
    monkeypatch.setattr(settings, "vector_method_threshold_documents", SCAN_ROWS)
    monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", CLUSTER_ROWS)
    params = {"org": org, "ns": NS}

    async def op(name: str, token: str = writer, **body: Any) -> dict[str, Any]:
        sent = {"org": org, "namespace": NS, **body}
        headers = {"Authorization": f"Bearer {token}"}
        r = await past_rate_limit(lambda: http.post(f"/v1/{name}", json=sent, headers=headers))
        assert r.status_code == 200, f"{name}: {r.status_code} {r.text[:300]}"
        return r.json()

    async def search(query: str, **over: Any) -> dict[str, Any]:
        asked = {"search_mode": "semantic", "collapse_sections": False, "top_k": 10, **over}
        return await op("knowledge.search", query=query, namespace_scope="this", **asked)

    topics = _topics()
    rng = random.Random(11)
    entries = [
        {"source_uri": f"doc://t{t}/{i:04d}", "content": _said(words, rng)}
        for t, words in enumerate(topics)
        for i in range(PER_TOPIC)
    ]
    erased = [
        {"source_uri": f"doc://erin/{i:02d}", "content": _said(topics[0], rng)}
        for i in range(ERASED_DOCS)
    ]
    queries = [_said(words, rng, 5) for words in topics for _ in range(3)]
    total = len(entries) + len(erased)

    async with _in_process.stores():
        await _vector_index.set_method(org, NS, vi.IVF)
    for at in range(0, len(entries), BULK):
        added = await op("knowledge.bulk_add", entries=entries[at : at + BULK])
        assert len(added["written"]) == len(entries[at : at + BULK])
    assert len((await op("knowledge.bulk_add", erin, entries=erased))["written"]) == ERASED_DOCS

    async with _in_process.stores() as ch:

        async def stored() -> bool:
            return int((await ch.query_one(_STORED_CHUNKS, params))["n"]) == total

        await eventually(stored, max_wait=60.0, interval=1.0, description="every chunk stored")
        outcomes = await _vector_index.ivf_until_ready(org, NS)
        ready_at = time.monotonic()
        spread = await ch.query_one(_COPY_SPREAD, params)
    assert outcomes[-1] == vi.READY, outcomes
    # every row moved out of the fresh tier into one of ten clusters
    assert (spread["fresh"], spread["n"], spread["clusters"]) == (0, total, TOPICS), spread

    # The build serves generation 2: the training's centroids, generation 1, moved to the
    # means of their clusters' rows once every row is in one.
    scope = await _ready_scope(op)
    assert (scope["generation"], scope["clusters"], scope["phase"]) == (2, TOPICS, vi.READY)
    assert scope["recall"] >= vi.RECALL_FLOOR_METHOD, scope
    block = scope["ivf"]
    assert block["probes"] >= settings.vector_ivf_probes and block["codes_multiplier"] >= 50

    async with _server_setting(control_plane_url, "vector_method_threshold_documents", SCAN_ROWS):
        # Every server process reads the generation once its cached state is renewed.
        await asyncio.sleep(max(0.0, ready_at + STATE_READ_S - time.monotonic()))

        # Recall@10 of the clustered read against the exact scan, ties counted; each
        # read probes the clusters nearest it, cut where all ten would pass the threshold.
        found = 0
        for query in queries:
            served = await search(query)
            exact = await search(query, brute_force=True)
            assert served["vector_methods"] == [vi.IVF], served
            assert exact["vector_methods"] == ["brute_force"] and len(exact["results"]) == 10
            clamp = _clamp(served)
            assert clamp is not None and clamp["requested"] == TOPICS, served["applied"]
            assert 1 <= clamp["served"] < TOPICS
            assert clamp["setting"] == "vector_method_threshold_documents"
            found += _found(served, exact)
        assert found >= vi.RECALL_FLOOR_METHOD * 10 * len(queries), found

        # A chunk written since the training is found by the next search.
        fresh = f"{_said(topics[3], rng)} {_said(topics[3], rng)}"
        await op("knowledge.add", source_uri="doc://fresh/0", content=fresh)

        async def written() -> dict[str, Any] | None:
            answer = await search(fresh)
            hits = [hit["source_uri"] for hit in answer["results"]]
            return answer if hits[:1] == ["doc://fresh/0"] else None

        answer = await eventually(written, max_wait=30.0, interval=0.5, description="the chunk")
        assert answer["vector_methods"] == [vi.IVF], answer

        await _answers_no_other_principal(http, mint_test_token, org, other_org, queries[0])

        # A user erasure moves every cluster to the mean of the rows left, since a centroid
        # can hold an erased chunk's vector: generation 3 serves, generations 1 and 2 are
        # deleted, then the user's copy rows. The build stays ready, and no search returns
        # an erased chunk.
        async with _in_process.stores():
            await _vector_index.fills_aged(org, NS)
        erasure = await http.post(
            "/v1/erasure.request",
            json={
                "org": org,
                "scope_type": "user_id",
                "scope_value": ERASED_USER,
                "requester": "ops@example.com",
            },
            headers={"Authorization": f"Bearer {org_admin}"},
            timeout=300.0,
        )
        assert erasure.status_code == 200, erasure.text[:300]
        assert erasure.json()["status"] == "completed", erasure.json()
        async with _in_process.stores() as ch:
            left = await ch.query_one(_USER_COPY_ROWS, {**params, "uid": ERASED_USER})
            assert int(left["n"]) == 0
            assert [r["generation"] for r in await ch.query_all(_GENERATIONS, params)] == [3]
            assert await _vector_index.ivf_until_ready(org, NS) == [vi.READY]
            assert [r["generation"] for r in await ch.query_all(_GENERATIONS, params)] == [3]
        scope = whole_scope(await op("knowledge.vector_search_status"))
        assert (scope["generation"], scope["clusters"]) == (3, TOPICS), scope

        gone = {e["source_uri"] for e in erased}
        for entry in erased[:5]:
            answer = await search(entry["content"])
            assert not gone & {hit["source_uri"] for hit in answer["results"]}, answer


async def _answers_no_other_principal(
    http: httpx.AsyncClient, mint_test_token: Any, org: str, other_org: str, query: str
) -> None:
    """A caller with no role on the clustered namespace gets the answer a namespace that
    does not exist gives, and another org's namespace of the same name answers its own
    row by its own method, never one of the clustered namespace's."""
    outsider = mint_test_token(org=org, namespaces=["elsewhere"], roles=["writer"])
    asked = {"org": org, "query": query, "namespace_scope": "this"}
    refused, absent = [
        await http.post(
            "/v1/knowledge.search",
            json={**asked, "namespace": name},
            headers={"Authorization": f"Bearer {outsider}"},
        )
        for name in (NS, "nowhere")
    ]
    assert refused.status_code == absent.status_code == 403, refused.text[:300]
    assert refused.json()["detail"]["code"] == absent.json()["detail"]["code"]
    assert "ivf" not in refused.text and "doc://t" not in refused.text

    stranger = mint_test_token(org=other_org, namespaces=[NS], roles=["writer"])
    crossed = {"Authorization": f"Bearer {stranger}"}
    own = "minutes of the allotment society"
    put = await http.post(
        "/v1/knowledge.add",
        json={"org": other_org, "namespace": NS, "source_uri": "doc://t0/0000", "content": own},
        headers=crossed,
    )
    assert put.status_code == 200, put.text[:300]
    for asked_for in (own, query):
        theirs = await http.post(
            "/v1/knowledge.search",
            json={
                "org": other_org,
                "namespace": NS,
                "query": asked_for,
                "namespace_scope": "this",
                "search_mode": "semantic",
                "top_k": 10,
            },
            headers=crossed,
        )
        assert theirs.status_code == 200, theirs.text[:300]
        contents = [hit["content"] for hit in theirs.json()["results"]]
        assert contents == [own] or (asked_for != own and contents == []), contents
        assert theirs.json()["vector_methods"] == ["brute_force"]
    into = await http.post("/v1/knowledge.search", json={**asked, "namespace": NS}, headers=crossed)
    assert into.status_code == 403 and "doc://t" not in into.text, into.text[:300]
