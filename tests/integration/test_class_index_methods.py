"""The code, conversation, entity, tracker and other vector classes on their graph
tables, on a real ClickHouse: a namespace's index of a class builds to `ready` from the
rows of its base tables, its reads rank through its own partitions of the graph table as
the exact scan ranks, and a scan method takes the namespace's partitions away. The graph
tables hold every namespace's and every agent's rows, so the reads here ask for rows
that another namespace and another agent hold twins of.

A defect these fail on: a build that does not reach `ready`; a read of a ready graph that
does not read it, or whose page misses the exact scan's beyond the recall floor; a
candidate or a row of another namespace or agent served through the shared tables; a
read that spans agents ranked through one agent's graph; a namespace set to a scan that
keeps its partitions; and a statement ClickHouse refuses.

The rows are written straight into the base tables and the build's turns run in the
test's process (`tests.integration._class_vectors`).
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.code.store.index.repo import CodeRepo
from server.core.ch import get_client
from server.core.vectors.index import build as engine
from server.core.vectors.index import class_index, class_store, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import BASES, CLASS_INDEXES, VectorClass
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.app.conversation_search import ConversationVectorQuery, vector_search
from server.knowledge.domain.session_reach import NamespaceReach, Reach
from server.memory.app import class_index_build
from tests.integration import _class_vectors, _in_process
from tests.integration._class_vectors import MODEL, hex_key
from tests.integration._resources import unique_org

if not os.environ.get("LOOM_CH_HOST"):
    pytest.skip("needs LOOM_CH_HOST", allow_module_level=True)

ROWS = 300
QUERIED = (3, 41, 122, 207, 288)

# A candidate read of a graph table: (class, base, namespace, scope, the item keys found).
_Read = tuple[str, str, str, str, tuple[str, ...]]


@pytest.fixture(autouse=True)
async def reads(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[list[_Read]]:
    """The candidate reads of the graph tables. The test is the namespace's only writer
    and no search holds an older state, so the build waits for neither, and it takes
    the staging table's parts as they are once their count stops falling."""
    seen: list[_Read] = []

    async def candidates(
        cls: VectorClass, base: str, org: str, namespace: str, *, scope: str, **kw: Any
    ) -> list[dict[str, Any]]:
        found = await class_store.candidates(cls, base, org, namespace, scope=scope, **kw)
        seen.append((cls, base, namespace, scope, tuple(str(r["item_key"]) for r in found)))
        return found

    monkeypatch.setattr(class_index, "candidates", candidates)
    monkeypatch.setattr(engine, "whole_after_ms", lambda: 0)
    monkeypatch.setattr(engine, "unread_after_ms", lambda: 0)
    monkeypatch.setattr(vi, "MERGE_SETTLE_SECONDS", 0)
    index_state.reset_cache()
    class_index.reset_caches()
    async with _in_process.stores():
        yield seen
    index_state.reset_cache()
    class_index.reset_caches()


def _where(**values: str) -> tuple[str, dict[str, Any]]:
    """The `WHERE` of one row by its string columns."""
    terms = " AND ".join(f"{c} = {{{c}:String}}" for c in values)
    return terms, values


async def _exact_paths(org: str, ns: str, q: list[float]) -> list[str]:
    """The paths of the 10 nearest live chunks by the exact scan: no codes read."""
    rows = await get_client().query_all(
        "SELECT path FROM loom.code_chunks FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND embedding_model = {model:String} "
        "AND tombstoned_at IS NULL "
        "ORDER BY cosineDistance(embedding, {q:Array(Float32)}) ASC LIMIT 10",
        {"org": org, "ns": ns, "model": MODEL, "q": q},
    )
    return [str(r["path"]) for r in rows]


async def test_class_index_namespace(reads: list[_Read]) -> None:
    """Code: namespace N on `hnsw` beside N2 on `codes_first`, N2 holding a twin of every
    chunk of N under a path of its own. N's reads rank through N's partition alone, at
    recall@10 against the exact scan at the floor or above; N2's scan returns N2's rows."""
    org, n1, n2 = unique_org("class-idx-code"), "repo-a", "repo-b"
    await _class_vectors.add("code_chunks", org, n1, ROWS, prefix="n1/")
    await _class_vectors.add("code_chunks", org, n2, ROWS, prefix="n2/")
    index = CLASS_INDEXES["code"]
    await index_state.write_method(index, org, n2, "codes_first", actor="test")
    await _class_vectors.built("code", org, n1)
    assert (await methods.method_for(org, n1, "code", spec=index)).serving == vi.HNSW
    assert (await methods.method_for(org, n2, "code", spec=index)).serving == "codes_first"
    repo = CodeRepo(get_client())

    matched = 0
    for i in QUERIED:
        where, params = _where(org=org, namespace=n1, path=f"n1/f-{i}.py")
        q = await _class_vectors.stored_vector("code_chunks", where, params)
        reads.clear()
        page = [str(r["path"]) for r in await repo.vector_search_chunks(org, n1, MODEL, q, pool=10)]
        assert [read[:4] for read in reads] == [("code", "code_chunks", n1, "")]
        assert all(key.startswith(hex_key("n1/")) for key in reads[0][4]), reads[0][4]
        assert page[0] == f"n1/f-{i}.py" and all(p.startswith("n1/") for p in page), page
        matched += len(set(page) & set(await _exact_paths(org, n1, q)))

        reads.clear()
        twins = [
            str(r["path"]) for r in await repo.vector_search_chunks(org, n2, MODEL, q, pool=10)
        ]
        assert reads == []  # N2's scan reads no graph
        assert twins[0] == f"n2/f-{i}.py" and all(p.startswith("n2/") for p in twins), twins
    assert matched / (10 * len(QUERIED)) >= vi.RECALL_FLOOR


def _turns_query(org: str, ns: str, agent: str, q: list[float]) -> ConversationVectorQuery:
    """A session search's meaning leg for a caller who reads every session of `ns`."""
    reach = NamespaceReach(
        ns, everyone=True, own=True, recording=False, not_before_s=0, owner_email=""
    )
    return ConversationVectorQuery(
        org=org,
        namespace=ns,
        agent=agent,
        embedding_model=MODEL,
        query_vec=q,
        top_k=10,
        scope=WHOLE_NAMESPACE,
        reach=Reach(me="", mine=(), by_ns={ns: reach}),
    )


async def test_class_index_agent(reads: list[_Read]) -> None:
    """Conversations: agents a and b of one namespace hold twins of each other's turns,
    in threads of their own. A read for one agent ranks through that agent's partition
    alone and returns its own turns, also asked with the other agent's vector; a read
    across agents scans."""
    org, ns = unique_org("class-idx-turns"), "team"
    await _class_vectors.add_turns(org, ns, agent="agent-a", thread="t-a", n=ROWS)
    await _class_vectors.add_turns(org, ns, agent="agent-b", thread="t-b", n=ROWS)
    await _class_vectors.built("conversations", org, ns)

    for i in QUERIED:
        where, params = _where(org=org, agent="agent-b", msg_id=f"m-{i}")
        q = await _class_vectors.stored_vector("conversation_embeddings", where, params)
        for agent, thread in (("agent-a", "t-a"), ("agent-b", "t-b")):
            reads.clear()
            hits = await vector_search(_turns_query(org, ns, agent, q))
            assert [read[:4] for read in reads] == [
                ("conversations", "conversation_embeddings", ns, f"agent:{agent}")
            ]
            assert all(key.startswith(f"{hex_key(thread)}.") for key in reads[0][4])
            assert (hits[0].thread_id, hits[0].msg_id) == (thread, f"m-{i}")
            assert {h.thread_id for h in hits} == {thread}, hits

        reads.clear()
        spanned = await vector_search(_turns_query(org, ns, "*", q))
        assert reads == []  # every agent's turns: the scan
        assert {(h.thread_id, h.msg_id) for h in spanned[:2]} == {
            ("t-a", f"m-{i}"),
            ("t-b", f"m-{i}"),
        }


# A base table of each class whose rows name no person, and the values its rows bind.
_OTHER_BASES: dict[str, dict[str, Any]] = {
    "entity_vectors": {"uid": "u-1", "prefix": "k-"},
    "qa_item_embeddings": {},
    "categories": {},
}


async def _nearest(base: str, org: str, ns: str, q: list[float]) -> list[dict[str, Any]]:
    """The 10 nearest live rows of `base` through `class_index.nearest`: their key
    columns, nearest first."""
    spec = BASES[base]
    params: dict[str, Any] = {"org": org, "ns": ns, "model": MODEL, "q": q}

    async def run(keys: list[Any] | None, limit: int, *, codes: bool) -> list[dict[str, Any]]:
        keyed = f" AND {spec.key_restriction}" if keys is not None else ""
        return await get_client().query_all(
            f"SELECT {spec.key_columns}, cosineDistance({spec.column}, {{q:Array(Float32)}}) "
            f"AS distance FROM loom.{base} FINAL WHERE org = {{org:String}} "
            "AND namespace = {ns:String} AND embedding_model = {model:String} "
            f"AND {spec.live_sql}{keyed} ORDER BY distance ASC LIMIT {{lim:UInt32}}",
            {**params, "lim": limit, **({"ck": keys} if keys is not None else {})},
        )

    return await class_index.nearest(base, org, ns, model=MODEL, vector=q, limit=10, run=run)


@pytest.mark.parametrize("base", sorted(_OTHER_BASES))
async def test_a_class_builds_serves_and_returns_to_its_scan(reads: list[_Read], base: str) -> None:
    """Entities, tracker and other: the namespace's index builds and serves its reads;
    set to `codes_first`, the build's turn drops its partitions and its reads scan."""
    org, ns = unique_org("class-idx-base"), "team"
    spec = BASES[base]
    index, plane = CLASS_INDEXES[spec.cls], class_index_build.PLANES[spec.cls]
    await _class_vectors.add(base, org, ns, ROWS, **_OTHER_BASES[base])
    await _class_vectors.built(spec.cls, org, ns)
    where, params = _where(org=org, namespace=ns)
    q = await _class_vectors.stored_vector(base, where, params)

    served = await _nearest(base, org, ns, q)
    assert [read[:4] for read in reads] == [(spec.cls, base, ns, "")]
    assert len(served) == 10 and float(served[0]["distance"]) < 1e-3

    await index_state.write_method(index, org, ns, "codes_first", actor="test")
    index_state.reset_cache()
    state = await index_state.build_state(index, org, ns)
    assert state.method == vi.CODES_FIRST
    assert await engine.turn_off(plane, state) == vi.OFF
    assert await _class_vectors.graph_rows(spec.cls, org, ns) == []

    reads.clear()
    scanned = await _nearest(base, org, ns, q)
    assert reads == [] and float(scanned[0]["distance"]) < 1e-3
