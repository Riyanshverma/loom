"""The copies of a person's rows in the conversation and entity graph tables, through a
user erasure and a session erasure on a real ClickHouse: the steps run in the saga's
order, drop every partition of each namespace that may hold such a copy and leave the
other namespaces' partitions, the census counts none left, and the build fills the
dropped namespaces again from their live rows alone.

A defect these fail on: a namespace left holding the copy of a turn the user saved but
did not write, or of an entity row of another user that names the user's memory; a
session's turns left in the graph after a session erasure; a census that does not see
the copies; a drop that reaches a namespace with no copy of the user; and a rebuild
that brings an erased row back.

The rows are written straight into the base tables and the build's turns run in the
test's process (`tests.integration._class_vectors`).
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator

import pytest

from server.core.ch import get_client
from server.core.vectors.index import build as engine
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import CLASS_INDEXES, VectorClass
from server.erasure.app import saga_steps
from server.erasure.store import census, steps_graph, steps_ledgers
from server.knowledge.store import conversations
from tests.integration import _class_vectors, _in_process
from tests.integration._class_vectors import hex_key
from tests.integration._resources import unique_org

if not os.environ.get("LOOM_CH_HOST"):
    pytest.skip("needs LOOM_CH_HOST", allow_module_level=True)

USER = "u-1"
OTHER = "u-2"
_GRAPH_TABLES = tuple(
    table
    for cls in ("conversations", "entities")
    for table in (CLASS_INDEXES[cls].index_table, CLASS_INDEXES[cls].staging_table)
)
_MEMORY = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
    "memory_type, value, version) VALUES ({org:String}, {ns:String}, 'agent-a', "
    "{uid:String}, '-', {key:String}, 'semantic', 'a fact', 1)"
)


@pytest.fixture(autouse=True)
async def _stores_connected(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """The test is the namespaces' only writer and no search holds an older state, so the
    build waits for neither, and it takes the staging table's parts as they are once
    their count stops falling."""
    monkeypatch.setattr(engine, "whole_after_ms", lambda: 0)
    monkeypatch.setattr(engine, "unread_after_ms", lambda: 0)
    monkeypatch.setattr(vi, "MERGE_SETTLE_SECONDS", 0)
    index_state.reset_cache()
    async with _in_process.stores():
        yield
    index_state.reset_cache()


async def _no_sleep(_seconds: float) -> None:
    return None


def _users(rows: list[dict[str, object]]) -> set[object]:
    return {r["user_id"] for r in rows}


async def test_class_copies_of_a_user_leave_with_the_user() -> None:
    """Namespace `own` holds turns and entity rows of the user and of another user;
    `saved`, an unowned turn the user saved; `memo`, an entity row of the other user
    that names a memory of the user; `other`, the other user's rows alone. The user
    erasure drops the conversation index of `own` and `saved` and the entity index of
    `own` and `memo`, keeps `other`'s, and the build fills them again without the user."""
    org = unique_org("class-copies-user")
    await _class_vectors.add_turns(org, "own", agent="agent-a", thread="s-1", uid=USER, n=40)
    await _class_vectors.add_turns(
        org, "own", agent="agent-a", thread="s-2", uid=OTHER, n=40, first=40
    )
    await _class_vectors.add_turns(org, "saved", agent="agent-a", thread="s-3", n=40)
    await _class_vectors.add_turns(org, "other", agent="agent-a", thread="s-4", uid=OTHER, n=40)
    await _class_vectors.add("entity_vectors", org, "own", 40, uid=USER, prefix="k-")
    await _class_vectors.add("entity_vectors", org, "own", 40, first=40, uid=OTHER, prefix="j-")
    await _class_vectors.add("entity_vectors", org, "memo", 40, uid=OTHER, prefix="k-")
    await get_client().execute(_MEMORY, {"org": org, "ns": "memo", "uid": USER, "key": "k-7"})
    await _class_vectors.add("entity_vectors", org, "other", 40, uid=OTHER, prefix="j-")
    for ns in ("own", "saved", "other"):
        await _class_vectors.built("conversations", org, ns)
    for ns in ("own", "memo", "other"):
        await _class_vectors.built("entities", org, ns)
    # The save claims the turn's own row; its copy still names no user.
    await conversations.mark_message_saved(
        "loom.conversation_embeddings", org, "saved", "agent-a", "s-3", "m-5", user_id=USER
    )
    saved_copy = hex_key("s-3", "m-5")
    assert saved_copy in {
        r["item_key"] for r in await _class_vectors.graph_rows("conversations", org, "saved")
    }
    kept = {
        cls: await _class_vectors.graph_rows(cls, org, "other")
        for cls in ("conversations", "entities")
    }

    # The steps in the saga's order (`USER_STEPS`).
    await saga_steps._step_mark_conversation_class_vectors_by_user(org, USER)
    await steps_ledgers.delete_conversations_by_user(org, USER)
    await steps_graph.delete_entity_vectors_by_user(org, USER)
    await saga_steps._step_drop_entity_class_vectors_by_user(org, USER, sleep=_no_sleep)
    await saga_steps._step_drop_conversation_class_vectors_by_user(org, USER, sleep=_no_sleep)

    dropped: tuple[tuple[VectorClass, tuple[str, ...]], ...] = (
        ("conversations", ("own", "saved")),
        ("entities", ("own", "memo")),
    )
    for cls, namespaces in dropped:
        for ns in namespaces:
            assert await _class_vectors.graph_rows(cls, org, ns) == [], (cls, ns)
        assert await _class_vectors.graph_rows(cls, org, "other") == kept[cls]
    left = await census.table_residue(org, "user_id", USER, spellings=[USER])
    assert {table: left[table] for table in _GRAPH_TABLES} == dict.fromkeys(_GRAPH_TABLES, 0)

    await _class_vectors.rebuilt("conversations", org, "own")
    await _class_vectors.rebuilt("conversations", org, "saved")
    await _class_vectors.rebuilt("entities", org, "own")
    own_turns = await _class_vectors.graph_rows("conversations", org, "own")
    assert len(own_turns) == 40 and _users(own_turns) == {OTHER}
    saved = await _class_vectors.graph_rows("conversations", org, "saved")
    assert len(saved) == 39 and saved_copy not in {r["item_key"] for r in saved}
    own_entities = await _class_vectors.graph_rows("entities", org, "own")
    assert len(own_entities) == 40 and _users(own_entities) == {OTHER}


async def test_class_copies_of_a_session_leave_with_the_session() -> None:
    """A session erasure drops the conversation index of the session's namespace, which
    the census counted the session's turns in, and the build fills it again with the
    other sessions' turns alone, `s-10` among them; a second run finds nothing to drop."""
    org, ns = unique_org("class-copies-session"), "team"
    await _class_vectors.add_turns(org, ns, agent="agent-a", thread="s-1", uid=USER, n=40)
    await _class_vectors.add_turns(org, ns, agent="agent-a", thread="s-10", uid=USER, n=40)
    await _class_vectors.built("conversations", org, ns)
    scope = json.dumps({"namespace": ns, "session_id": "s-1"})
    graph = CLASS_INDEXES["conversations"].index_table
    assert (await census.table_residue(org, "session", scope))[graph] == 40

    await steps_ledgers.delete_conversations_by_session(org, ns, "s-1")
    step = saga_steps._step_drop_conversation_class_vectors_by_session
    assert await step(org, ns, "s-1", sleep=_no_sleep) > 0

    left = await census.table_residue(org, "session", scope)
    assert {table: left[table] for table in _GRAPH_TABLES[:2]} == dict.fromkeys(
        _GRAPH_TABLES[:2], 0
    )
    assert await step(org, ns, "s-1", sleep=_no_sleep) == 0
    await _class_vectors.rebuilt("conversations", org, ns)
    rows = await _class_vectors.graph_rows("conversations", org, ns)
    assert len(rows) == 40 and all(r["item_key"].startswith(f"{hex_key('s-10')}.") for r in rows)
