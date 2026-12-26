"""A namespace admin's raised daily cap reaches the assistant's gate on every replica:
at once where it was written, and elsewhere once that replica's budget entry is older
than `budget_spend_cache_seconds`, with no restart."""

from __future__ import annotations

from typing import Any

import pytest

from server.assistant.app import runtime
from server.core.errors import RateLimitedError
from server.identity.app.collection_budgets import handle_collection_budget_set
from server.llm import customer
from server.observability import budget
from server.settings import settings
from tests.unit.budget_fake import age_entry, spend_rows
from tests.unit.test_collection_budgets import Store, request
from tests.unit.test_collection_budgets import store as store  # the fixture

PAIR = ("o", "col-a")


@pytest.fixture
def gate(store: Store, monkeypatch: pytest.MonkeyPatch) -> Store:
    """The assistant's spend gate over `store`'s namespace row: a cap of 1.0, of which the
    assistant spent 0.8 today and may spend half."""

    async def spent(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert params["pairs"] == [PAIR]
        return spend_rows(PAIR, params, policy=store.row, ops={runtime.ASSISTANT_OP: 0.8})

    async def on(_org: str) -> bool:
        return False

    assert store.row is not None
    store.row["daily_cost_cap_usd"] = 1.0
    monkeypatch.setattr(store, "query_all", spent)
    monkeypatch.setattr(customer, "switched_off", on)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _: True)
    for name, value in {
        "assistant_enabled": True,
        "assistant_provider": "fake",
        "assistant_model": "",
        "assistant_price_model": "",
        "assistant_budget_share": 0.5,
        "default_daily_cost_cap_usd": 0.0,
        "budget_spend_stale_seconds": 600.0,
    }.items():
        monkeypatch.setattr(settings, name, value)
    return store


async def _refused() -> bool:
    try:
        await runtime._afford(*PAIR)
    except RateLimitedError as e:
        assert e.extra["reason"] == "daily_cap"
        return True
    return False


@pytest.mark.parametrize("ttl_s", [60.0, 5.0])
async def test_a_raised_cap_admits_the_assistant_on_every_replica_within_the_ttl(
    gate: Store, monkeypatch: pytest.MonkeyPatch, ttl_s: float
) -> None:
    monkeypatch.setattr(settings, "budget_spend_cache_seconds", ttl_s)
    # Both replicas read the spent share and keep it.
    assert await _refused()
    replica_b = budget._entries.get(PAIR)
    assert replica_b is not None

    # Replica A raises the cap: its own entry is forgotten, so its next check reads it.
    out = await handle_collection_budget_set(request(daily_cost_cap_usd=2.0))
    assert out.changed and gate.row is not None and gate.row["daily_cost_cap_usd"] == 2.0
    assert not await _refused()

    # Replica B still holds its entry from before the write: it refuses until the entry is
    # older than the TTL, then reads the new cap in line, with no forget of its own.
    budget._entries.put(PAIR, replica_b, started=replica_b.read_at)
    assert await _refused()
    age_entry(PAIR, ttl_s + 1)
    assert not await _refused()
