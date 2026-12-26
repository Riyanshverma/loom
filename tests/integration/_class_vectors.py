"""Rows of the vector classes' base tables written straight into ClickHouse for an
integration test, and the build of a class's index for one namespace, run in the
test's process against the test's ClickHouse. Each is called inside
`tests.integration._in_process.stores`.

A row's vector is a member of one of 20 clusters, a centre with noise of its own: a
row's nearest rows are those of its cluster, far from every other, so the exact scan's
page is one a graph's candidates hold. Rows written with the same numbers in two
namespaces or two agents hold the same vectors.
"""

from __future__ import annotations

import json
from typing import Any

from server.core.ch import get_client
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import BASES, CLASS_INDEXES, VectorClass
from server.memory.app import class_index_build
from tests.integration import _vector_index

MODEL = "class-idx-model"

_VECTOR = (
    "arrayMap(i -> toFloat32((cityHash64('centre', number % 20, i) % 2000) / 1000 - 1 "
    "+ ((cityHash64('noise', number, i) % 2000) / 1000 - 1) * 0.3), range({dim:UInt16}))"
)
_TURNS = (
    "INSERT INTO loom.conversation_embeddings (org, namespace, agent, thread_id, msg_id, "
    "role, content_excerpt, embedding_model, embedding_dim, embedding, user_id, ts, writer) "
    "SELECT {org:String}, {ns:String}, {agent:String}, {thread:String}, "
    "concat('m-', toString(number)), if(number % 2 = 0, 'user', 'assistant'), '', "
    f"{{model:String}}, {{dim:UInt16}}, {_VECTOR}, {{uid:String}}, "
    "now64(3) - toIntervalMillisecond(number), 'writer' "
    "FROM numbers({first:UInt32}, {n:UInt32})"
)
_INSERTS: dict[str, str] = {
    "code_chunks": (
        "INSERT INTO loom.code_chunks (org, namespace, embedding_model, path, chunk_id, "
        "content, embedding, embedding_dim) SELECT {org:String}, {ns:String}, "
        "{model:String}, concat({prefix:String}, 'f-', toString(number), '.py'), "
        f"generateUUIDv4(number), concat('chunk ', toString(number)), {_VECTOR}, "
        "{dim:UInt16} FROM numbers({first:UInt32}, {n:UInt32})"
    ),
    "entity_vectors": (
        "INSERT INTO loom.entity_vectors (org, namespace, agent, user_id, entity_text, "
        "entity_embedding, embedding_model, embedding_dim, memory_key) SELECT {org:String}, "
        f"{{ns:String}}, 'agent-a', {{uid:String}}, concat('entity-', toString(number)), "
        f"{_VECTOR}, {{model:String}}, {{dim:UInt16}}, concat({{prefix:String}}, "
        "toString(number)) FROM numbers({first:UInt32}, {n:UInt32})"
    ),
    "qa_item_embeddings": (
        "INSERT INTO loom.qa_item_embeddings (org, namespace, kind, number, embedding, "
        "embedding_dim, embedding_model) SELECT {org:String}, {ns:String}, 'issue', number, "
        f"{_VECTOR}, {{dim:UInt16}}, {{model:String}} FROM numbers({{first:UInt32}}, {{n:UInt32}})"
    ),
    "categories": (
        "INSERT INTO loom.categories (org, namespace, category_id, name, description, "
        "summary, embedding, embedding_model, embedding_dim) SELECT {org:String}, "
        "{ns:String}, toString(number), concat('category-', toString(number)), '', '', "
        f"{_VECTOR}, {{model:String}}, {{dim:UInt16}} FROM numbers({{first:UInt32}}, {{n:UInt32}})"
    ),
}
_HOURS_AGO = "SELECT toString(now64(3, 'UTC') - toIntervalHour({h:UInt32})) AS t"


async def width(cls: VectorClass) -> int:
    """The width the class's graph table declares: every row is written at it."""
    declared = await index_state.declared_width(CLASS_INDEXES[cls])
    assert declared, f"the {cls} graph table declares no vector index"
    return declared


async def add(table: str, org: str, ns: str, n: int, *, first: int = 0, **extra: Any) -> None:
    """`n` rows of `table` numbered from `first`; `extra` binds the statement's other
    values (`prefix`, `uid`)."""
    dim = await width(BASES[table].cls)
    params = {"org": org, "ns": ns, "model": MODEL, "dim": dim, "first": first, "n": n}
    await get_client().execute(_INSERTS[table], {**params, **extra})


async def add_turns(
    org: str, ns: str, *, agent: str, thread: str, uid: str = "-", n: int, first: int = 0
) -> None:
    """`n` turns of one thread (a session) of `agent`, written by `uid`."""
    dim = await width("conversations")
    await get_client().execute(
        _TURNS,
        {
            "org": org,
            "ns": ns,
            "agent": agent,
            "thread": thread,
            "uid": uid,
            "model": MODEL,
            "dim": dim,
            "first": first,
            "n": n,
        },
    )


async def stored_vector(table: str, where: str, params: dict[str, Any]) -> list[float]:
    """The vector of the one row of `table` that `where` names."""
    spec = BASES[table]
    rows = await get_client().query_all(
        f"SELECT CAST({spec.column} AS Array(Float32)) AS v FROM loom.{table} FINAL "
        f"WHERE {where} LIMIT 1",
        params,
    )
    assert rows, f"no row of {table} where {where}"
    return [float(x) for x in rows[0]["v"]]


async def built(cls: VectorClass, org: str, ns: str) -> vi.IndexState:
    """The namespace's index of the class set to `hnsw` and built to `ready`, with no
    fill statement of the build left to commit, as two hours on."""
    spec = CLASS_INDEXES[cls]
    await index_state.write_method(spec, org, ns, vi.HNSW, actor="test")
    state = await rebuilt(cls, org, ns)
    assert state.detail["checked_recall"] >= vi.RECALL_FLOOR, state.detail
    return state


async def rebuilt(cls: VectorClass, org: str, ns: str) -> vi.IndexState:
    """The build's turns until the namespace's index of the class is `ready` again,
    its fill start then moved two hours back: no fill statement can still commit."""
    spec = CLASS_INDEXES[cls]
    state = await _vector_index.build_until_ready(
        org, ns, model=MODEL, plane=class_index_build.PLANES[cls]
    )
    old = (await get_client().query_all(_HOURS_AGO, {"h": 2}))[0]["t"]
    await index_state.write_build(
        spec,
        org,
        ns,
        vi.READY,
        detail=json.dumps({**state.detail, vi.FILL_STARTED_AT: old}),
        actor="test",
    )
    index_state.reset_cache()
    return await index_state.build_state(spec, org, ns)


async def graph_rows(cls: VectorClass, org: str, ns: str) -> list[dict[str, Any]]:
    """The rows the namespace's partitions of the class's graph table and its staging
    table hold: their base, scope, item key and user."""
    spec = CLASS_INDEXES[cls]
    out: list[dict[str, Any]] = []
    for table in (spec.index_table, spec.staging_table):
        out += await get_client().query_all(
            f"SELECT base, scope, item_key, user_id FROM {table} "
            "WHERE org = {org:String} AND namespace = {ns:String} ORDER BY base, scope, item_key",
            {"org": org, "ns": ns},
        )
    return out


def hex_key(*parts: str) -> str:
    """An item key of string key columns, as `BaseSpec.item_key_sql` writes it."""
    return ".".join(p.encode().hex().upper() for p in parts)
