"""context.pack's advice, stored once for the deployment (`server.memory.app.stored_advice`)."""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import leases
from server.core.datetimes import naive_utc_now_ms
from server.memory.app import stored_advice
from server.memory.store import stored_advice as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.clock_fake import ManualClock
from tests.unit.stored_advice_fake import StoredAdvice

KEY = stored_advice.AdviceKey("o", "ns", "namespace_health", "", 7 * 86400)
TTL = 3600
RETRY = 300
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_stored_row_reads_back_whole_and_the_newest_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _no_stored_advice: Any
) -> None:
    monkeypatch.setattr(store, "read", _no_stored_advice[0])
    monkeypatch.setattr(store, "write", _no_stored_advice[1])
    ch = KeptCH(tmp_path, ddl("stored_advice"))
    monkeypatch.setattr(store, "get_client", lambda: ch)
    first = naive_utc_now_ms() - timedelta(minutes=10)
    await store.write(KEY, first, {"criticals": 1, "codes": ["exact_key_store"]})
    await store.write(KEY, first + timedelta(minutes=5), {"criticals": 0, "codes": []})
    other = dataclasses.replace(KEY, kind="mentor_read", agent="bot")
    await store.write(other, first, {"usage": {"memory.get": 3}})

    assert await store.read(KEY) == (first + timedelta(minutes=5), {"criticals": 0, "codes": []})
    assert await store.read(other) == (first, {"usage": {"memory.get": 3}})
    assert await store.read(dataclasses.replace(KEY, window_seconds=86400)) is None


class _Deployment(StoredAdvice):
    """The table and the leases every process shares. Each compute answers the next number."""

    def __init__(self) -> None:
        super().__init__(ManualClock(t=1000.0))
        self.computed = 0
        self.whole = True  # every part of a compute was read

    async def compute(self) -> stored_advice.Computed:
        self.computed += 1
        return {"n": self.computed}, self.whole

    async def get(
        self,
        key: stored_advice.AdviceKey = KEY,
        compute: Callable[[], Awaitable[stored_advice.Computed]] | None = None,
        parse: Callable[[dict[str, Any], datetime], int] = lambda body, at: body["n"],
    ) -> stored_advice.Advice[int]:
        return await stored_advice.get(
            key, compute or self.compute, parse, ttl_s=TTL, retry_s=RETRY
        )


@pytest.fixture
def deployment(monkeypatch: pytest.MonkeyPatch) -> _Deployment:
    d = _Deployment()
    d.install(monkeypatch)
    return d


@pytest.mark.asyncio
async def test_a_stored_advice_younger_than_the_ttl_serves_with_no_compute(
    deployment: _Deployment,
) -> None:
    deployment.put(KEY, 600, {"n": 7})
    assert await deployment.get() == stored_advice.Advice(7, 600.0, TTL - 600.0)
    assert deployment.computed == 0 and deployment.taken == []


@pytest.mark.asyncio
async def test_one_process_computes_an_advice_past_the_ttl_under_its_lease_and_stores_it(
    deployment: _Deployment,
) -> None:
    deployment.put(KEY, TTL + 1, {"n": 7})
    assert await deployment.get() == stored_advice.Advice(1, 0.0, TTL)
    assert deployment.rows[KEY] == (deployment.at(0), {"n": 1})
    assert deployment.taken == deployment.released and len(deployment.taken) == 1
    # Each key has a lease of its own.
    other = dataclasses.replace(KEY, agent="bot")
    deployment.rows[other] = deployment.rows[KEY]
    deployment.clock.advance(TTL + 1)
    await deployment.get(other)
    assert len(set(deployment.taken)) == 2


@pytest.mark.asyncio
async def test_while_another_process_computes_it_a_stored_advice_serves_and_is_read_again(
    deployment: _Deployment,
) -> None:
    deployment.held = True
    deployment.put(KEY, TTL + 400, {"n": 7})
    advice = await deployment.get()
    assert advice == stored_advice.Advice(7, TTL + 400.0, stored_advice.RECHECK_S)
    deployment.put(KEY, 2 * TTL - 10, {"n": 7})
    assert (await deployment.get()).keep_s == 10.0
    assert deployment.computed == 0


@pytest.mark.asyncio
async def test_while_the_lease_store_is_down_a_stored_advice_serves_until_twice_the_ttl(
    deployment: _Deployment,
) -> None:
    """Asked again only then: no process can compute it meanwhile."""
    deployment.lease_store_down = True
    deployment.put(KEY, TTL + 400, {"n": 7})
    assert await deployment.get() == stored_advice.Advice(7, TTL + 400.0, TTL - 400.0)
    assert deployment.computed == 0


@pytest.mark.parametrize("age", [None, 2 * TTL], ids=["none_stored", "stored_too_old"])
@pytest.mark.asyncio
async def test_a_process_with_no_advice_it_may_serve_computes_its_own_without_the_lease(
    deployment: _Deployment, age: int | None
) -> None:
    """Even while another process holds the lease: no caller waits on another process."""
    deployment.held = True
    if age is not None:
        deployment.put(KEY, age, {"n": 7})
    assert await deployment.get() == stored_advice.Advice(1, 0.0, TTL)
    assert deployment.rows[KEY] == (deployment.at(0), {"n": 1})


@pytest.mark.asyncio
async def test_a_stored_body_this_build_cannot_read_is_computed_again(
    deployment: _Deployment,
) -> None:
    deployment.put(KEY, 600, {"renamed": 7})
    assert (await deployment.get()).value == 1
    assert deployment.rows[KEY] == (deployment.at(0), {"n": 1})


@dataclasses.dataclass(frozen=True)
class _Count:
    n: int


@pytest.mark.asyncio
async def test_a_stored_body_with_a_field_this_build_lacks_is_computed_again(
    deployment: _Deployment,
) -> None:
    """As a later build's finding under the same kind would be: `HealthFinding(**f)` raises
    TypeError."""
    deployment.put(KEY, 600, {"n": 7, "added": 1})
    assert (await deployment.get(parse=lambda body, at: _Count(**body).n)).value == 1
    assert deployment.rows[KEY] == (deployment.at(0), {"n": 1})


async def _broken() -> stored_advice.Computed:
    raise RuntimeError("scan failed")


@pytest.mark.asyncio
async def test_a_failed_compute_under_the_lease_serves_the_stored_advice_and_frees_the_key(
    deployment: _Deployment,
) -> None:
    deployment.put(KEY, TTL + 1, {"n": 7})
    stored = deployment.rows[KEY]
    assert await deployment.get(compute=_broken) == stored_advice.Advice(7, TTL + 1.0, RETRY)
    assert deployment.rows[KEY] == stored
    assert deployment.released == deployment.taken and len(deployment.taken) == 1
    deployment.put(KEY, 2 * TTL - 10, {"n": 7})
    assert (await deployment.get(compute=_broken)).keep_s == 10.0


@pytest.mark.parametrize("age", [None, 2 * TTL], ids=["none_stored", "stored_too_old"])
@pytest.mark.asyncio
async def test_a_failed_compute_with_no_stored_advice_to_serve_raises(
    deployment: _Deployment, age: int | None
) -> None:
    if age is not None:
        deployment.put(KEY, age, {"n": 7})
    with pytest.raises(RuntimeError):
        await deployment.get(compute=_broken)


@pytest.mark.asyncio
async def test_an_advice_with_a_part_missing_serves_its_process_alone(
    deployment: _Deployment,
) -> None:
    deployment.whole = False
    assert await deployment.get() == stored_advice.Advice(1, 0.0, TTL)
    assert KEY not in deployment.rows


@pytest.mark.asyncio
async def test_a_whole_stored_advice_serves_over_one_with_a_part_missing(
    deployment: _Deployment,
) -> None:
    """Until it is too old to serve: the process does not read a part that keeps failing
    again before a TTL is out."""
    deployment.whole = False
    deployment.put(KEY, TTL + 1, {"n": 7})
    stored = deployment.rows[KEY]
    assert await deployment.get() == stored_advice.Advice(7, TTL + 1.0, TTL - 1.0)
    assert deployment.rows[KEY] == stored and deployment.computed == 1
    assert deployment.released == deployment.taken and len(deployment.taken) == 1


def test_a_key_of_any_agent_name_has_a_lease_name_the_lease_store_holds() -> None:
    name = stored_advice._lease_name(dataclasses.replace(KEY, agent="bot\0" * 5000))
    leases._storable([name])
    assert len(name) == len("stored_advice:") + 32


@pytest.mark.asyncio
async def test_an_advice_the_table_refused_still_serves_the_process_that_computed_it(
    deployment: _Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(key: Any, computed_at: Any, body: Any) -> None:
        raise RuntimeError("insert failed")

    monkeypatch.setattr(store, "write", refused)
    assert await deployment.get() == stored_advice.Advice(1, 0.0, TTL)


@pytest.mark.asyncio
async def test_a_failed_read_of_the_table_raises_with_no_compute(
    deployment: _Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller answers it as it answers a failed compute."""

    async def unread(key: Any) -> None:
        raise RuntimeError("read failed")

    monkeypatch.setattr(store, "read", unread)
    with pytest.raises(RuntimeError):
        await deployment.get()
    assert deployment.computed == 0
