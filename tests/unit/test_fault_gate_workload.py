"""The fault gate's client (scripts/gates/testsupport/fault_gate/workload.py): the token
each request carries, what an answer says when none came, how long its search check waits
for a write, and which writes an erasure stops."""

from __future__ import annotations

import asyncio
import json
import math
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from scripts.gates.testsupport.fault_gate import workload
from scripts.gates.testsupport.fault_gate.oracle import Erasure, Write
from scripts.gates.testsupport.fault_gate.schedule import WRITE_OPS, Op
from scripts.gates.testsupport.fault_gate.workload import Answer, Client, Tokens, Workload
from tests.unit.clock_fake import ManualClock, idle_time


def test_the_first_request_gets_a_token_on_a_host_booted_minutes_ago(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The monotonic clock counts from boot: on a fresh runner it is below the renewal
    age, and a key with no token yet is still minted, not answered empty."""
    monkeypatch.setattr(time, "monotonic", lambda: 30.0)
    tokens = Tokens()
    token = tokens.get("fg-a", admin=True)
    assert token.count(".") == 2
    assert tokens.get("fg-a", admin=True) == token
    assert tokens.get("fg-a") not in ("", token)


async def test_an_answer_that_never_came_names_the_client_exception() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    client = Client(Tokens())
    client.http = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    answer = await client.call("http://cell", "memory.set", {}, org="fg-a")
    await client.close()
    assert answer.unknown
    assert str(answer) == "0 CONNECTION (ConnectError: refused)"
    assert str(Answer(503, None, "BACKEND_UNAVAILABLE")) == "503 BACKEND_UNAVAILABLE"


async def test_the_search_check_gives_a_pending_write_the_orphan_scans_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A fault can lose the step that stores a pending write's search document, which the
    orphan scan then finds: such a write has 180 s, one answered with its verdict 60 s. The
    many that wait for the scan leave the others their turns."""
    clock = ManualClock()
    monkeypatch.setattr(workload, "time", SimpleNamespace(monotonic=clock.monotonic))
    # The verdict each write answered and the second a search first finds it.
    writes = [("pending", 110.0)] * 40 + [("clear", 10.0)] * 40
    writes += [("pending", math.inf), ("clear", 110.0)]
    load = Workload(7, {"A": "http://a"}, tmp_path)
    found_at: dict[str, float] = {}
    for n, (verdict, at) in enumerate(writes):
        w = Write(n, "memory.set", "fg-a", "ns-1", f"k-{n}", f"fg:fg-a:{n}", version=1)
        w.verdict = verdict
        load.ledger.writes.append(w)
        found_at[w.sentinel] = at

    async def search(_url: str, _op: str, body: dict[str, Any], **_: Any) -> Answer:
        await asyncio.sleep(0.01)
        found = clock.t >= found_at[body["query"]]
        return Answer(200, {"results": [{"content_excerpt": body["query"]}] if found else []})

    monkeypatch.setattr(load.client, "call", search)
    with idle_time(asyncio.get_running_loop(), clock):
        missed = await load.visibility([], set())
    await load.client.close()
    assert sorted(missed) == [
        "request 80 (fg-a/ns-1/k-80) not found by search in 180 s",
        "request 81 (fg-a/ns-1/k-81) not found by search in 60 s",
    ]


@pytest.mark.parametrize("name", [name for name, _ in WRITE_OPS])
async def test_a_quiet_erasure_stops_a_write_when_it_holds_what_the_write_stores(
    name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A writer stops for a quiet erasure exactly when the erasure holds the write it would
    store, at the scope the write is stored under rather than the op's."""
    load = Workload(7, {"A": "http://a"}, tmp_path)

    async def answer(*_: Any, **__: Any) -> Answer:
        return Answer(200, {})

    monkeypatch.setattr(load.client, "call", answer)
    op = Op(name, "fg-a", "ns-1", "u-1", "s-1", "k-1")
    await load.write(op)
    await load.client.close()
    stored = list(load.ledger.writes)
    assert stored
    session = json.dumps({"namespace": "ns-1", "session_id": "s-1"})
    for scope, value in [("user_id", "u-1"), ("namespace", "ns-1"), ("session", session)]:
        erasure = Erasure(1, scope, "fg-a", value, math.inf)
        load.ledger.erasures[:] = [erasure]
        assert {erasure.holds(w) for w in stored} == {load.blocked(op)}, scope
