"""The erasure of the class graphs: which namespaces a user erasure drops the
conversation graph of, the request it reads them by, a session erasure's drop, and which
base tables a graph may copy.

A defect these fail on: a user erasure that keeps the partition of a namespace whose only
copy of a turn of the user is the copy of a turn written unowned and saved by the user
(a save writes no index row, so the copy names no user, and the turn that named the
namespace is deleted before the drop step reads it); one that resets and waits on every
namespace where the user saved a message, conversation index or not; a drop step that
ignores what the mark step asked to drop; a drop that keeps the namespace's `build` row,
whose cursor and recall sample are keys of the erased rows; a session erasure that leaves
the copies of the session's turns in the graph until a rebuild, or that drops the graph
of a namespace that holds none of them; a session predicate that takes the turns of a
session whose id the erased one's is a prefix of; and a graph of a base table whose
namespace erasure deletes rows of other namespaces too, whose copies would stay in those
namespaces' partitions.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import BASES, CLASS_INDEXES, UNINDEXED, key_text
from server.core.vectors.index.domain import DROP_DONE, DROP_PENDING
from server.erasure.app import saga_steps
from server.erasure.store import census, steps_ledgers, steps_pg
from server.erasure.store import steps_index_vectors as steps
from server.erasure.store.predicates import NS_EQ
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

CONVERSATIONS = CLASS_INDEXES["conversations"]
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


def _order(saga: tuple[tuple[str, object], ...]) -> list[str]:
    return [name for name, _ in saga]


def test_the_user_marks_before_the_tombstone_and_drops_after_it() -> None:
    order = _order(saga_steps.USER_STEPS)
    mark, drop = (
        order.index("class_vectors.mark_conversations"),
        order.index("class_vectors.drop_conversations"),
    )
    assert mark < order.index("conversations.tombstone") < drop
    assert order.index("summaries.tombstone") < drop


def test_the_session_drops_after_the_tombstone() -> None:
    order = _order(saga_steps.SESSION_STEPS)
    assert order.index("conversations.tombstone") < order.index("class_vectors.drop_conversations")


@pytest.mark.parametrize("base", sorted(BASES))
def test_a_namespace_erasure_of_a_graph_s_base_table_reaches_its_own_namespace_alone(
    base: str,
) -> None:
    """A copy sits in the partition of its base row's namespace, and a namespace erasure
    drops that namespace's partitions alone."""
    assert census.scope_predicate(f"loom.{base}", "namespace") in (None, NS_EQ)


def test_the_answer_cache_has_no_graph() -> None:
    """Erasing a namespace deletes the answers that quoted its memories in whatever code
    namespace they were asked: a copy in the graph of that namespace would stay."""
    assert census.scope_predicate("loom.code_answers", "namespace") not in (None, NS_EQ)
    assert ("code_answers", "question_embedding") in UNINDEXED
    assert "code_answers" not in BASES


def _graph_row(namespace: str, base: str, key: str, user: str, agent: str = "a") -> str:
    return (
        f"('o', '{namespace}', 'm', '{base}', 'agent:{agent}', '{key}', 1, '{agent}', "
        f"'{user}', '-', arrayWithConstant(3072, 0.5))"
    )


_GRAPH_COLUMNS = (
    "(org, namespace, embedding_model, base, scope, item_key, version, agent, user_id, "
    "session_id, embedding)"
)


@needs_clickhouse
def test_the_user_read_finds_the_namespace_of_a_turn_the_user_saved(tmp_path: Path) -> None:
    """In `saved`, the user u wrote no turn: a turn written unowned was saved by u, which
    names u in its row of `loom.conversation_embeddings` alone; its copy still names '-'."""
    turn = key_text("conversation_embeddings", ["t1", "m1"])
    rows = [
        f"INSERT INTO loom.conversations_hnsw {_GRAPH_COLUMNS} VALUES "
        + ", ".join(
            [
                _graph_row("own", "conversation_embeddings", turn, "u"),
                _graph_row("saved", "conversation_embeddings", turn, "-"),
                _graph_row("unrelated", "conversation_embeddings", turn, "-"),
            ]
        ),
        "INSERT INTO loom.conversation_embeddings (org, namespace, agent, user_id, thread_id, "
        "msg_id, role, embedding_model, embedding) VALUES "
        "('o', 'saved', 'a', 'u', 't1', 'm1', 'user', 'm', arrayWithConstant(3072, 0.5)), "
        "('o', 'unrelated', 'a', 'other', 't1', 'm1', 'user', 'm', arrayWithConstant(3072, 0.5)), "
        "('p', 'elsewhere', 'a', 'u', 't1', 'm1', 'user', 'm', arrayWithConstant(3072, 0.5))",
    ]
    setup = [
        "SET enable_quantized_codec = 1",
        ddl("conversations_hnsw"),
        ddl("conversation_embeddings"),
        *rows,
    ]
    params = {"org": "o", "uid": "u"}
    found = run(setup, steps.CONVERSATIONS_USER_NAMESPACES, params, path=tmp_path)
    assert [r["namespace"] for r in found] == ["own", "saved"]


@needs_clickhouse
def test_a_session_predicate_takes_the_session_s_turns_alone(tmp_path: Path) -> None:
    rows = ", ".join(
        [
            _graph_row(
                "team",
                "conversation_embeddings",
                key_text("conversation_embeddings", ["s1", "m1"]),
                "u",
            ),
            _graph_row(
                "team",
                "conversation_embeddings",
                key_text("conversation_embeddings", ["s10", "m1"]),
                "u",
            ),
            _graph_row(
                "team", "session_summaries", key_text("session_summaries", ["a", "u", "s1"]), "u"
            ),
        ]
    )
    setup = [
        ddl("conversations_hnsw"),
        f"INSERT INTO loom.conversations_hnsw {_GRAPH_COLUMNS} VALUES {rows}",
    ]
    params = {"org": "o", "ns": "team"}
    held = run(setup, steps.SESSION_TURNS, {**params, "sid": "s1"}, path=tmp_path)
    assert held == [{"1": 1}]
    assert run([], steps.SESSION_TURNS, {**params, "sid": "s"}, path=tmp_path) == []
    assert run([], steps.SESSION_TURNS, {**params, "sid": "a"}, path=tmp_path) == []


class _State:
    """The class index's reset requests, as `index_state` keeps them: each namespace's
    newest, the partitions dropped, and the steps in order (`trace`)."""

    def __init__(self) -> None:
        self.newest: dict[str, str] = {}
        self.requests: list[tuple[tuple[str, ...], str]] = []
        self.dropped: list[tuple[str, ...]] = []
        self.trace: list[str] = []
        # The state's newest row of each slot; None when it cannot be read.
        self.rows: list[dict[str, Any]] | None = []

    async def request_reset(
        self, spec: Any, org: str, namespaces: Sequence[str], reason: str, **kw: Any
    ) -> None:
        assert spec is CONVERSATIONS
        self.requests.append((tuple(namespaces), kw["drop"]))
        self.newest |= dict.fromkeys(namespaces, kw["drop"])
        self.trace.append(f"reset {kw['drop']}")

    async def pending_drops(self, spec: Any, org: str) -> list[str]:
        return sorted(ns for ns, drop in self.newest.items() if drop == DROP_PENDING)

    async def state_rows(
        self, spec: Any, org: str, *, fresh: bool = False
    ) -> list[dict[str, Any]] | None:
        assert spec is CONVERSATIONS and fresh
        return self.rows

    async def drop_index_by_namespace(
        self, org: str, namespaces: Sequence[str], *, table: str
    ) -> int:
        assert table == CONVERSATIONS.index_table
        self.dropped.append(tuple(namespaces))
        self.trace.append(f"drop {','.join(namespaces)}")
        return len(namespaces)

    async def delete_index_build_row(
        self, org: str, namespaces: Sequence[str], *, table: str
    ) -> None:
        assert table == CONVERSATIONS.state_table
        self.trace.append(f"build row {','.join(namespaces)}")


@pytest.fixture
def state(monkeypatch: pytest.MonkeyPatch) -> _State:
    held = _State()

    async def no_wait(*_: Any) -> float:
        return 0.0

    monkeypatch.setattr(index_state, "request_reset", held.request_reset)
    monkeypatch.setattr(index_state, "pending_drops", held.pending_drops)
    monkeypatch.setattr(index_state, "state_rows", held.state_rows)
    monkeypatch.setattr(index_state, "fill_wait_seconds", no_wait)
    monkeypatch.setattr(steps, "drop_index_by_namespace", held.drop_index_by_namespace)
    monkeypatch.setattr(steps_ledgers, "delete_index_build_row", held.delete_index_build_row)
    return held


async def _no_sleep(_seconds: float) -> None:
    return None


async def test_the_drop_step_drops_each_namespace_the_mark_asked_for(
    state: _State, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mark reads the namespaces while the user's turns name them, and a message the
    user saved under the Postgres authority; after the tombstone the graph names none of
    them, and the drop step still drops each."""
    found = {"before": ["own", "saved"], "after": []}
    phase = "before"

    async def namespaces_of_user(org: str, user_id: str, *, table: str) -> list[str]:
        assert table == CONVERSATIONS.index_table
        return found[phase]

    async def erased_messages(org: str) -> steps_pg.ErasedMessages:
        return steps_pg.ErasedMessages(saved=[("pg-saved", "t", "a", "m")], released=[])

    monkeypatch.setattr(steps, "namespaces_of_user", namespaces_of_user)
    monkeypatch.setattr(steps_pg, "erased_messages", erased_messages)
    state.rows = [{"namespace": "pg-saved", "slot": "method", "value": "hnsw"}]

    assert await saga_steps._step_mark_conversation_class_vectors_by_user("o", "u") == 0
    assert state.requests == [(("own", "pg-saved", "saved"), DROP_PENDING)]
    phase = "after"
    dropped = await saga_steps._step_drop_conversation_class_vectors_by_user(
        "o", "u", sleep=_no_sleep
    )
    assert dropped == 3 and state.dropped == [("own", "pg-saved", "saved")]
    assert state.newest == dict.fromkeys(("own", "pg-saved", "saved"), DROP_DONE)
    # The build row leaves with the partitions, before the request that starts the build.
    assert state.trace[-3:] == [
        "drop own,pg-saved,saved",
        "build row own,pg-saved,saved",
        f"reset {DROP_DONE}",
    ]


async def test_a_mark_with_nothing_to_drop_asks_for_nothing(
    state: _State, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def none_of_user(org: str, user_id: str, *, table: str) -> list[str]:
        return []

    monkeypatch.setattr(steps, "namespaces_of_user", none_of_user)
    assert await saga_steps._step_mark_conversation_class_vectors_by_user("o", "u") == 0
    assert state.requests == []


@pytest.mark.parametrize(
    ("rows", "marked"),
    [
        ([], False),
        ([{"namespace": "team", "slot": "reset", "value": ""}], False),
        ([{"namespace": "other", "slot": "method", "value": "hnsw"}], False),
        ([{"namespace": "team", "slot": "method", "value": "exact"}], True),
        ([{"namespace": "team", "slot": "build", "value": "ready"}], True),
        (None, True),
    ],
)
async def test_a_saved_message_marks_its_namespace_only_where_an_index_may_be(
    state: _State, monkeypatch: pytest.MonkeyPatch, rows: Any, marked: bool
) -> None:
    """No graph is built or kept without a `method` or `build` row, so a saved message in
    a namespace with neither asks for no reset and the drop step waits on nothing; a state
    that cannot be read keeps the namespace."""
    slept: list[float] = []

    async def none_of_user(org: str, user_id: str, *, table: str) -> list[str]:
        return []

    async def erased_messages(org: str) -> steps_pg.ErasedMessages:
        return steps_pg.ErasedMessages(saved=[("team", "t", "a", "m")], released=[])

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(steps, "namespaces_of_user", none_of_user)
    monkeypatch.setattr(steps_pg, "erased_messages", erased_messages)
    state.rows = rows
    assert await saga_steps._step_mark_conversation_class_vectors_by_user("o", "u") == 0
    await saga_steps._step_drop_conversation_class_vectors_by_user("o", "u", sleep=sleep)
    if marked:
        assert state.requests[0] == (("team",), DROP_PENDING) and state.dropped == [("team",)]
    else:
        assert state.requests == [] and state.dropped == [] and slept == []


@pytest.mark.parametrize(
    ("holds", "pending", "dropped"),
    [(True, False, [("team",)]), (False, True, [("team",)]), (False, False, [])],
)
async def test_a_session_drops_its_namespace_s_graph_when_it_holds_a_turn(
    state: _State, monkeypatch: pytest.MonkeyPatch, holds: bool, pending: bool, dropped: Any
) -> None:
    """A drop asked by a run that stopped before its second request is finished too."""

    async def holds_session_turns(org: str, namespace: str, session_id: str) -> bool:
        assert (namespace, session_id) == ("team", "s1")
        return holds

    monkeypatch.setattr(steps, "holds_session_turns", holds_session_turns)
    if pending:
        state.newest["team"] = DROP_PENDING
    n = await saga_steps._step_drop_conversation_class_vectors_by_session(
        "o", "team", "s1", sleep=_no_sleep
    )
    assert state.dropped == dropped and n == len(dropped)
    if dropped:
        assert state.trace == [
            f"reset {DROP_PENDING}",
            "drop team",
            "build row team",
            f"reset {DROP_DONE}",
        ]
    else:
        assert state.trace == []
