"""`ontology_lease.scope_lease`: one claim per (org, namespace), held with the register's
TTL and wait, settling its inserts, and refused with a retry hint while another write of
the scope holds it; its take is a gate's wait, its block is not."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.core import leases, request_work
from server.core.errors import OverloadedError
from server.identity.app import ontology_lease
from tests.unit.claims_fake import memory_claims


def test_each_scope_has_its_own_claim_whatever_its_text() -> None:
    assert ontology_lease.lease_name("acme", "eng") == 'namespace-ontology:["acme", "eng"]'
    # JSON keeps a separator inside a name from making two scopes one.
    assert ontology_lease.lease_name("a:b", "c") != ontology_lease.lease_name("a", "b:c")
    assert json.loads(ontology_lease.lease_name("a:b", "c").removeprefix("namespace-ontology:"))


async def test_the_claim_is_held_with_the_registers_ttl_and_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[tuple[str, dict[str, Any]]] = []

    @asynccontextmanager
    async def holding(name: str, **kw: Any) -> AsyncIterator[bool]:
        asked.append((name, kw))
        yield True

    monkeypatch.setattr(leases, "holding", holding)
    async with ontology_lease.scope_lease("acme", "eng"):
        pass
    assert asked == [
        (
            'namespace-ontology:["acme", "eng"]',
            {"ttl_s": 30.0, "wait_s": 5.0, "settle_writes": True},
        )
    ]


async def test_a_held_scope_refuses_with_a_retry_hint_and_another_scope_is_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory_claims(monkeypatch)
    monkeypatch.setattr(ontology_lease, "REGISTER_WAIT_S", 0.05)
    ran: list[str] = []
    async with ontology_lease.scope_lease("acme", "eng"):
        with pytest.raises(OverloadedError) as busy:
            async with ontology_lease.scope_lease("acme", "eng"):
                ran.append("eng")
        async with ontology_lease.scope_lease("acme", "ops"):
            ran.append("ops")
    assert ran == ["ops"]
    assert busy.value.extra["retry_after_s"] == 1
    assert "being saved" in busy.value.message
    # Released at the block's end: the next write takes it.
    async with ontology_lease.scope_lease("acme", "eng"):
        ran.append("eng")
    assert ran == ["ops", "eng"]


async def test_each_wait_for_the_claim_is_recorded_held_or_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory_claims(monkeypatch)
    monkeypatch.setattr(ontology_lease, "REGISTER_WAIT_S", 0.05)
    waits: list[tuple[float, bool]] = []
    monkeypatch.setattr(
        ontology_lease.metrics,
        "record_ontology_lease_wait",
        lambda seconds, *, held: waits.append((seconds, held)),
    )
    async with ontology_lease.scope_lease("acme", "eng"):
        with pytest.raises(OverloadedError):
            async with ontology_lease.scope_lease("acme", "eng"):
                pass
    assert [held for _seconds, held in waits] == [True, False]
    # The refused save waited out the whole wait first.
    assert waits[1][0] >= 0.05


async def test_the_take_of_the_claim_is_a_gate_wait_and_the_block_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a register's wait for another save of the namespace counts against its
    op's budget, which prices the work under the claim alone: the wait depends on the
    namespace, not the op (`request_work.gate_wait`)."""
    claims = memory_claims(monkeypatch)
    monkeypatch.setattr(ontology_lease, "REGISTER_WAIT_S", 0.05)
    request_work.begin()  # in this test's own task, so the bag goes with it
    async with ontology_lease.scope_lease("acme", "eng"):
        await asyncio.sleep(0.1)
    assert request_work.gate_wait_ms() < 100
    claims.held.add(ontology_lease.lease_name("acme", "eng"))
    with pytest.raises(OverloadedError):
        async with ontology_lease.scope_lease("acme", "eng"):
            pass
    assert request_work.gate_wait_ms() >= 50
