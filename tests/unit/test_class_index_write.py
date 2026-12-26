"""`class_index.write_rows`, the write hook of the class graphs: the index rows a writer of
a base table sends before its batch.

A defect this fails on: a failed index insert that lets the writer's batch in, so a graph
its build calls complete misses the row; one insert spanning more partitions than
ClickHouse takes; an index row sent while the index is turned off; or an org's rows
indexed by another org's targets.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.core.ch_writes import MAX_PARTITIONS_PER_INSERT
from server.core.vectors.index import class_index
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import CLASS_INDEXES
from server.core.vectors.index.domain import INDEX_INSERT_SETTINGS
from server.knowledge.store import conversations

_OTHER = CLASS_INDEXES["other"].index_table
_PARTITION = ("org", "namespace", "embedding_model", "base", "scope")


class _Inserts:
    """A client that records each insert with its settings, and raises on one into
    `refuses`."""

    def __init__(self, refuses: str = "") -> None:
        self.sent: list[tuple[str, list[dict[str, Any]], dict[str, Any] | None]] = []
        self.refuses = refuses

    async def insert(
        self,
        table: str,
        rows: list[dict[str, Any]],
        settings: dict[str, Any] | None = None,
        **_: Any,
    ) -> None:
        if table == self.refuses:
            raise RuntimeError("insert refused")
        self.sent.append((table, list(rows), settings))


@pytest.fixture
def targets(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Each org's targets as `index_targets` answers them, by org in `by_org`; an org it
    does not name has none, as one whose state cannot be read. `read` lists the orgs read."""
    seen: dict[str, Any] = {"by_org": {}, "read": []}

    async def index_targets(spec: Any, org: str) -> dict[str, tuple[str, int]]:
        seen["read"].append(org)
        return dict(seen["by_org"].get(org, {}))

    monkeypatch.setattr(index_state, "index_targets", index_targets)
    monkeypatch.setattr(class_index, "switched_off", lambda: False)
    return seen


def _category(org: str = "o", namespace: str = "n") -> dict[str, Any]:
    return {
        "org": org,
        "namespace": namespace,
        "name": f"billing-{namespace}",
        "embedding_model": "m",
        "embedding": [0.1, 0.2],
        "embedding_dim": 2,
        "version": 7,
        "updated_at": datetime(2026, 5, 1),
    }


def _turn() -> conversations.ConversationEmbeddingRow:
    return conversations.ConversationEmbeddingRow(
        org="o",
        namespace="n",
        agent="agent-a",
        thread_id="t-1",
        msg_id="m-1",
        role="user",
        content_excerpt="the deploy failed",
        embedding_model="m",
        embedding_dim=2,
        embedding=[0.1, 0.2],
        user_id="u-1",
        run_id="",
        embed_attempts=1,
        embed_last_error="",
        embed_failed_at=None,
        is_saved=False,
        saved_at=None,
        ts=datetime(2026, 5, 1, 12),
        writer="agent-a",
    )


async def test_a_failed_index_insert_raises_and_the_turn_is_not_written(
    targets: dict[str, Any],
) -> None:
    targets["by_org"]["o"] = {"n": ("m", 2)}
    client: Any = _Inserts(refuses=CLASS_INDEXES["conversations"].index_table)
    with pytest.raises(RuntimeError, match="insert refused"):
        await conversations.insert_embedding(_turn(), ch=client)
    assert client.sent == []


async def test_rows_of_more_partitions_than_one_insert_takes_go_in_blocks(
    targets: dict[str, Any],
) -> None:
    names = [f"ns-{i:03}" for i in range(MAX_PARTITIONS_PER_INSERT + 50)]
    targets["by_org"]["o"] = {ns: ("m", 2) for ns in names}
    client: Any = _Inserts()
    await class_index.write_rows("categories", [_category(namespace=ns) for ns in names], ch=client)
    assert len(client.sent) == 2
    for table, rows, settings in client.sent:
        assert table == _OTHER and settings == INDEX_INSERT_SETTINGS
        assert len({tuple(r[c] for c in _PARTITION) for r in rows}) <= MAX_PARTITIONS_PER_INSERT
    assert sorted(r["namespace"] for _, rows, _ in client.sent for r in rows) == names


async def test_nothing_is_sent_while_the_index_is_turned_off(
    targets: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(class_index, "switched_off", lambda: True)
    targets["by_org"]["o"] = {"n": ("m", 2)}
    client: Any = _Inserts()
    await class_index.write_rows("categories", [_category()], ch=client)
    assert client.sent == [] and targets["read"] == []


async def test_each_org_is_indexed_by_its_own_targets(targets: dict[str, Any]) -> None:
    """Org `a` indexes namespace `n`; org `b`, whose state cannot be read, nothing."""
    targets["by_org"]["a"] = {"n": ("m", 2)}
    client: Any = _Inserts()
    rows = [_category(org="b"), _category(org="a"), _category(org="b", namespace="x")]
    await class_index.write_rows("categories", rows, ch=client)
    assert sorted(targets["read"]) == ["a", "b"]
    ((table, sent, _),) = client.sent
    assert table == _OTHER and [(r["org"], r["namespace"]) for r in sent] == [("a", "n")]
