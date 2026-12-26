# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""An answer's cited ad hoc statements kept on the real stores, in this process, as the
answer's deferred task keeps them: each statement shape is one shared record of the live
source's namespace, at the shared identity, written as the asker with the server's
reserved trace, its value the statement with its literals as typed parameters and the
values they held; a second statement of the same shape in one answer writes none, the
answer's retry finds its records kept, nothing is kept while a replica runs an older
build, and no caller's write may carry the reserved trace. Skips without LOOM_CH_HOST."""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration import _in_process
from tests.integration._live_targets import post, store  # noqa: F401 — fixture reuse
from tests.integration._proven import (  # noqa: F401 — fixture reuse
    NAME,
    Sources,
    held_sources,
    keep,
    key,
    records,
    source,
)
from tests.integration._resources import unique_org

NS = "shop"
ANA = "ana@example.com"
PAID = "SELECT day, count() AS n FROM db.events WHERE kind = 'paid' GROUP BY day"
# The same shape as PAID, another value.
OPEN = "SELECT day, count() AS n FROM db.events WHERE kind = 'open' GROUP BY day"
ITEMS = "SELECT count() AS n FROM db.items WHERE sku = 'acme-1'"


async def test_a_cited_statement_is_one_shared_record_of_its_shape(
    store: Any, held_sources: Sources
) -> None:
    """Fails when a record is written at a caller's identity, under another writer or
    trace, with a literal in its statement, or once per statement of one shape."""
    from server.live.domain.digests import statement_digest
    from server.live.domain.proven import run_tag

    org = unique_org("proven-keep")
    held_sources[(org, NS, NAME)] = source(org, NS)
    run = await keep(org, ANA, NS, [PAID, OPEN, ITEMS])
    kept = {r["memory_key"]: r for r in await records(store, org)}
    assert set(kept) == {key(PAID, run), key(ITEMS, run)}, kept
    events = kept[key(PAID, run)]
    assert events["memory_key"].startswith(f"proven_query:{NAME}:")
    assert (events["namespace"], events["agent"], events["user_id"], events["session_id"]) == (
        NS,
        "-",
        "-",
        "-",
    )
    assert (events["actor"], events["source_class"]) == (f"human:{ANA}", "derived")
    assert events["source_trace"] == f"live.proven:{run_tag(run)}"
    value = events["value"]
    assert value["statement_digest"] == statement_digest(PAID)
    assert value["example"] == {"p1": "paid"} and "paid" not in value["statement"]
    assert value["tables"] == ["db.events"] and value["as_of"]
    assert kept[key(ITEMS, run)]["value"]["tables"] == ["db.items"]

    # The answer's retry finds both records kept and writes no other.
    await keep(org, ANA, NS, [PAID, ITEMS], run_id=run)
    assert {r["memory_key"] for r in await records(store, org)} == set(kept)


async def test_nothing_is_kept_while_a_replica_runs_an_older_build(
    store: Any, held_sources: Sources, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older replica's user erasure has no step that removes the records."""
    from server.live.app import proven

    async def behind(migration: int) -> bool:
        return False

    monkeypatch.setattr(proven.instances, "fleet_at_cached", behind)
    org = unique_org("proven-fleet")
    held_sources[(org, NS, NAME)] = source(org, NS)
    await keep(org, ANA, NS, [PAID])
    assert await records(store, org) == []


async def test_a_caller_cannot_write_the_reserved_trace(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Any
) -> None:
    """Fails when a caller's write can pass for a record the live plane kept."""
    org = unique_org("proven-trace")
    writer = mint_test_token(
        org=org, namespaces=[NS], roles=["writer"], subject=ANA, is_service_account=False
    )
    body = {
        "org": org,
        "namespace": NS,
        "agent": "planner",
        "memory_key": "note",
        "value": "the paid orders, by day",
        "source_trace": "live.proven:0123456789ab",
    }
    async with _in_process.served(monkeypatch) as client:
        refused = await post(client, writer, "memory.set", body)
    assert refused.status_code == 422, refused.text[:400]
    assert "live.proven:" in refused.text, refused.text[:400]
