"""Repository for `loom.stored_advice`: context.pack's advice, one row per (org, namespace,
kind, agent, window) that every process reads. The newest `computed_at` of a key is its
row."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core.ch import get_client


@dataclass(frozen=True)
class AdviceKey:
    org: str
    namespace: str
    kind: str
    agent: str
    window_seconds: int


COLUMNS = ("org", "namespace", "kind", "agent", "window_seconds", "computed_at", "body")


def row(key: AdviceKey, computed_at: datetime, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "org": key.org,
        "namespace": key.namespace,
        "kind": key.kind,
        "agent": key.agent,
        "window_seconds": key.window_seconds,
        "computed_at": computed_at,
        "body": json.dumps(body, sort_keys=True),
    }


async def write(key: AdviceKey, computed_at: datetime, body: dict[str, Any]) -> None:
    await get_client().insert("loom.stored_advice", [row(key, computed_at, body)])


# The table's whole sort key: one row.
_READ_SQL = """
    SELECT computed_at, body FROM loom.stored_advice FINAL
    WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}
      AND agent = {agent:String} AND window_seconds = {win:UInt32}
    LIMIT 1
"""


async def read(key: AdviceKey) -> tuple[datetime, dict[str, Any]] | None:
    """The key's newest row: when it was computed and its body; None when there is none."""
    found = await get_client().query_one(
        _READ_SQL,
        params={
            "org": key.org,
            "ns": key.namespace,
            "kind": key.kind,
            "agent": key.agent,
            "win": key.window_seconds,
        },
    )
    if not found:
        return None
    return found["computed_at"], json.loads(found["body"])
