"""Knowledge plane end-to-end:
  - add → chunks land in CH with embeddings (fake-ngram)
  - search → hybrid (vector + tags + recency) returns ranked hits
  - has_similar → semantic dedup the canonical way

The fake embedder is deterministic and shares trigrams between similar
texts, so dedup actually exhibits the expected behavior on synthetic
findings. A real pipeline would use OpenAI text-embedding-3-small.
"""

from __future__ import annotations

import os

import pytest

from server.knowledge.domain.live_chunks import live_chunk_sql
from server.knowledge.store.lexical import WORDS


@pytest.mark.asyncio
async def test_knowledge_add_returns_metadata(agent) -> None:
    """Adding a document returns doc_id + embedding model info."""
    result = await agent.knowledge.add(
        "JOIN performance regression in vectorized aggregation",
        source_uri="github://pr/100",
        tags=["aurora", "regression"],
    )
    assert "doc_id" in result
    assert result["chunks_created"] == 1
    # Don't pin to a specific embedder: prod uses OpenAI
    # text-embedding-3-small (1536d); dev can swap to a fake-ngram one for
    # deterministic offline runs. Just assert the shape.
    assert isinstance(result["embedding_model"], str) and result["embedding_model"]
    assert isinstance(result["embedding_dim"], int) and result["embedding_dim"] > 0


@pytest.mark.asyncio
async def test_knowledge_search_returns_added_document(agent) -> None:
    """Adding then searching for similar text returns the added doc."""
    await agent.knowledge.add(
        "Possible NULL pointer dereference in retry loop on line 42",
        source_uri="github://pr/101",
        tags=["null-deref"],
    )
    hits = await agent.knowledge.search("NULL pointer dereference retry loop", top_k=5)
    assert len(hits) >= 1
    assert hits[0].source_uri == "github://pr/101"
    assert hits[0].similarity > 0.5  # similar text → high similarity


@pytest.mark.asyncio
async def test_knowledge_search_orders_by_similarity(agent) -> None:
    """Most-similar document ranks first."""
    await agent.knowledge.add(
        "Memory leak in materialized view background merge",
        source_uri="github://pr/200",
    )
    await agent.knowledge.add(
        "Authentication bypass in REST handler",
        source_uri="github://pr/201",
    )
    hits = await agent.knowledge.search(
        "materialized view background merge memory leak",
        top_k=2,
    )
    assert len(hits) == 2
    assert hits[0].source_uri == "github://pr/200"  # closer to the query
    assert hits[0].distance < hits[1].distance


@pytest.mark.asyncio
async def test_knowledge_search_filters_by_tags(agent) -> None:
    """`tags=` only returns chunks whose tags intersect."""
    await agent.knowledge.add(
        "Common content phrase that both findings will share completely",
        source_uri="github://pr/300",
        tags=["null-deref"],
    )
    await agent.knowledge.add(
        "Common content phrase that both findings will share completely",
        source_uri="github://pr/301",
        tags=["retry-loop"],
    )
    hits = await agent.knowledge.search(
        "Common content phrase that both findings will share completely",
        tags=["null-deref"],
    )
    uris = {h.source_uri for h in hits}
    assert "github://pr/300" in uris
    assert "github://pr/301" not in uris


@pytest.mark.asyncio
async def test_knowledge_search_names_the_reranker_and_refuses_a_url(agent) -> None:
    """`rerank="none"` reports no reranker; a URL is never a reranker a caller may name."""
    from loom.errors import ValidationError

    await agent.knowledge.add("Refunds are available within 14 days.", source_uri="doc://r")
    body = {"org": agent.org, "namespace": agent.namespace, "query": "refunds", "top_k": 3}
    out = await agent.transport.post("/v1/knowledge.search", {**body, "rerank": "none"})
    assert out["results"] and out["reranked_by"] == ""
    with pytest.raises(ValidationError):
        await agent.transport.post(
            "/v1/knowledge.search", {**body, "rerank": "https://example.com/rerank"}
        )


# A chunk's length in words, split as the ranked lexical statement splits it: what the
# stored `doc_len` must equal.
_WORDS = f"length({WORDS})"
# N and the mean length by splitting each chunk's text, and each term's document
# frequency summed over the namespaces: the numbers the statistics must equal.
_SPLIT_CORPUS_SQL = (
    f"SELECT count() AS n, avg({_WORDS}) AS avgdl FROM loom.chunks"
    " WHERE org = {org:String} AND namespace IN {nss:Array(String)}"
    " AND embedding_model = {model:String} AND "
    + live_chunk_sql(namespaces="nss", model="model")
    + " AND content != ''"
)
_SUMMED_DF_SQL = (
    "SELECT term, sum(df) AS df FROM (SELECT term, namespace, uniqExactMerge(df_state) AS df"
    " FROM loom.chunk_term_freq WHERE org = {org:String} AND namespace IN {nss:Array(String)}"
    " AND term IN {terms:Array(String)} GROUP BY term, namespace) GROUP BY term"
)
_STATS_DOCS = [
    ("doc://stats-refunds", "Refund policy", "Refunds are available within 14 days. " * 3),
    ("doc://stats-shipping", "Shipping", "Orders ship in 2 days; refunds follow the policy."),
    (
        "doc://stats-alphabet",
        "",
        "~ k8s snake_case naïve café a b cd 2024 refunds 这项研究将在明年发表",
    ),
]


@pytest.mark.asyncio
async def test_statistics_are_equal_before_and_after_the_stored_length(agent, ch_client) -> None:
    """Fails when N, the mean length or a term's idf read from the stored length and
    the cached frequencies differs from the same numbers read by splitting every chunk's
    text, over two namespaces of which one holds a single short document."""
    from server.core import bm25 as core_bm25
    from server.core.ch import get_client
    from server.knowledge.app import bm25

    other = f"{agent.namespace}-b"
    model = ""
    for uri, title, text in _STATS_DOCS:
        ns = other if uri == "doc://stats-alphabet" else agent.namespace
        added = await agent.transport.post(
            "/v1/knowledge.add",
            {"org": agent.org, "namespace": ns, "source_uri": uri, "title": title, "content": text},
        )
        model = added["embedding_model"]
    scope = {"org": agent.org, "nss": [agent.namespace, other]}
    [(n, avgdl)] = ch_client.query(
        _SPLIT_CORPUS_SQL, parameters={**scope, "model": model}
    ).result_rows
    assert n >= 3 and avgdl > 0
    terms = [*bm25.tokenize(" ".join(f"{t} {x}" for _, t, x in _STATS_DOCS)), "absentterm"]
    dfs = dict(ch_client.query(_SUMMED_DF_SQL, parameters={**scope, "terms": terms}).result_rows)
    assert dfs["refunds"] == n and "absentterm" not in dfs  # every chunk holds the word

    ch = get_client()
    connected_here = not ch.connected
    if connected_here:
        await ch.connect()
    bm25.reset_cache()
    try:
        for _ in range(2):  # read from ClickHouse, then from the cache
            got_avgdl, idfs = await bm25.lexical_stats(
                ch, org=agent.org, namespaces=scope["nss"], embedding_model=model, tokens=terms
            )
            assert got_avgdl == pytest.approx(avgdl, rel=1e-6)
            assert idfs == [core_bm25.idf(int(dfs.get(t, 0)), n) for t in terms]
        got_n, _ = await bm25.corpus_stats(
            ch, org=agent.org, namespaces=scope["nss"], embedding_model=model
        )
        assert got_n == n
    finally:
        bm25.reset_cache()
        if connected_here:
            await ch.disconnect()


@pytest.mark.asyncio
async def test_a_rebuilt_embedding_and_a_moved_document_carry_the_length(
    agent, ch_client, monkeypatch, tmp_path
) -> None:
    """Fails when a chunk copied to another namespace by `knowledge.move`, or to the twin
    table of a vector rebuild, loses its stored length or holds another than its words:
    both copies are `SELECT *`, which leaves the column for the insert to compute."""
    import re
    from datetime import UTC

    from scripts.ops import vector_codec_rebuild as vcr
    from server.core.ch_names import NamedClient
    from server.core.schema import table_rebuild as tr
    from server.settings import settings
    from tests.integration._resources import ch_client_from_env

    def lengths(table: str) -> str:
        return (
            f"SELECT chunk_idx, doc_len, {_WORDS} AS words FROM loom.{table}"
            " WHERE org = {org:String} AND namespace = {ns:String} ORDER BY chunk_idx"
        )

    # A moved document: its chunks are copied inside ClickHouse.
    there, uri = f"{agent.namespace}-moved", "doc://stats-moved"
    text = "Drain a stalled ingest lane.\n\n" + "Replay the dead-letter queue. " * 80
    await agent.transport.post(
        "/v1/knowledge.add",
        {"org": agent.org, "namespace": agent.namespace, "source_uri": uri, "content": text},
    )
    moved = await agent.transport.post(
        "/v1/knowledge.move",
        {
            "org": agent.org,
            "namespace": agent.namespace,
            "to_namespace": there,
            "source_uris": [uri],
        },
    )
    assert [m["moved"] for m in moved["results"]] == [True], moved
    rows = ch_client.query(
        lengths("chunks"), parameters={"org": agent.org, "ns": there}
    ).result_rows
    assert len(rows) > 1 and all(stored == words > 0 for _, stored, words in rows)

    # A rebuilt vector column: a table with the definition of loom.chunks and a plain
    # vector column is rebuilt through its twin.
    monkeypatch.setattr(settings, "embedding_dim", 8)
    monkeypatch.chdir(tmp_path)
    name = f"vcr_it_{os.urandom(4).hex()}"
    client = ch_client_from_env(settings={"session_timezone": "UTC"}, tz_source="server")
    client.server_tz = UTC
    ch = NamedClient(client)
    try:
        ddl = ch.query("SHOW CREATE TABLE loom.chunks").result_rows[0][0]
        ddl, vectors = re.subn(
            r"`embedding` Array\(\w+\)[^\n]*,\n", "`embedding` Array(Float32),\n", ddl
        )
        assert vectors == 1 and "`doc_len` UInt32 MATERIALIZED" in ddl
        ch.command(ddl.replace("CREATE TABLE loom.chunks\n", f"CREATE TABLE loom.{name}\n", 1))
        for idx, words in ((0, "one"), (1, "one two"), (2, "one two three")):
            ch.command(
                f"INSERT INTO loom.{name} (org, namespace, embedding_model, source_uri, chunk_idx,"
                " content, context, embedding) VALUES ('o', 'n', 'm', 'doc', "
                f"{idx}, '{words}', 'Title', {[float(i == idx) for i in range(8)]})"
            )
        flags = ["--table", name, "--columns", "embedding", "--cluster", "", "--settle-s", "0"]
        job = vcr.VectorRebuild(ch, vcr.parse(flags))
        if why := job.codec_refusal():
            pytest.skip(why)
        assert vcr.main([*flags, "--yes"], ch=ch) == tr.OK
        rebuilt = ch.query(lengths(name), parameters={"org": "o", "ns": "n"}).result_rows
        assert rebuilt == [(0, 2, 2), (1, 3, 3), (2, 4, 4)]
        # The rebuilt table is the twin: its parts store the column.
        stored = ch.query(
            "SELECT countIf(column = 'doc_len') FROM system.parts_columns WHERE database = 'loom'"
            " AND table = {t:String} AND active GROUP BY name",
            parameters={"t": name},
        ).result_rows
        assert stored and all(count == 1 for (count,) in stored)
        assert (
            "`embedding` Array(BFloat16) CODEC(Quantized("
            in ch.query(f"SHOW CREATE TABLE loom.{name}").result_rows[0][0]
        )
    finally:
        for suffix in ("", tr.TWIN_SUFFIX, tr.PRE_SUFFIX):
            ch.command(f"DROP TABLE IF EXISTS loom.{name}{suffix} SYNC")
        client.close()
