# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""Golden-parameter probes of an approved live source's operations, against real ClickHouse
users on the test's own server, through the check worker's pass in this process: a table
renamed under the approved spec turns every operation that reads it failing on the
source's list, its catalogue card and its search hit, counts the failure on each
operation's row and tells the owners once; a later failing probe counts again and tells
nothing; the restored table turns them ok; an open breaker writes nothing; and a column
whose type changed fails the one operation that reads it."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any

import pytest

from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    head,
    live_targets,
    post,
    served,
    store,
    token,
)
from tests.integration.test_live_checklist import _reminded
from tests.integration.test_live_registration_ready import _OPS, _approved, _registered, _spec

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

NS = "analytics"
NAME = "events"


async def _drained() -> None:
    from server.core import background

    assert await background.drain_task_sets(timeout_s=30)


async def _ready(served: Any, mint: Any, targets: LiveTargets) -> tuple[str, str, str]:
    """A source whose spec is approved, its cards and catalogue built: (org, admin token,
    the spec's digest)."""
    org, admin, _ = await _registered(served, mint, targets, "readonly_one")
    digest, approved = await _approved(served, admin, org, _spec(targets))
    assert approved.status_code == 200, approved.text[:800]
    await _drained()
    return org, admin, str(digest)


def _probe_only(monkeypatch: pytest.MonkeyPatch, org: str) -> list[int]:
    """The pass probes this org's operations alone and checks no registration again; the
    probe spacing is a minute. The failing counts the pass sets, in order."""
    from server.live.store import sources, specs
    from server.observability import metrics_gauges
    from server.settings import settings

    due = specs.probes_due

    async def this_org(*args: Any, **kw: Any) -> list[Any]:
        return [op for op in await due(*args, **kw) if op.org == org]

    async def nothing(*_: Any, **__: Any) -> list[Any]:
        return []

    gauge: list[int] = []
    monkeypatch.setattr(specs, "probes_due", this_org)
    monkeypatch.setattr(sources, "due_for_check", nothing)
    monkeypatch.setattr(settings, "source_probe_interval_seconds", 60)
    monkeypatch.setattr(
        metrics_gauges,
        "set_live_probe_failing_operations",
        lambda n, *, fresh_for: gauge.append(n),
    )
    return gauge


async def _pass() -> dict[str, int]:
    from server.core.ch import own_write_reads
    from server.live.workers import checks

    with own_write_reads():
        return await checks.run_pass()


async def _aged(org: str, digest: str) -> None:
    """Each operation's row written again one version on, its last probe an interval
    and more ago, so the next pass probes it."""
    from server.core.ch import own_write_reads
    from server.live.app import cards
    from server.live.store import sources, specs

    with own_write_reads():
        rows = [await specs.op_row(org, NS, NAME, digest, op) for op in _OPS]
    await sources.insert_specs(
        [
            r | {"version": int(r["version"]) + 1, "probed_at": r["probed_at"] - timedelta(hours=1)}
            for r in rows
            if r is not None
        ]
    )
    cards._OPS.clear()


async def _ops(served: Any, admin: str, org: str) -> dict[str, tuple[str, str]]:
    listed = await post(served, admin, "live.source.list", {"org": org, "namespace": NS})
    assert listed.status_code == 200, listed.text[:800]
    [row] = listed.json()["sources"]
    return {o["id"]: (o["probe_state"], o["probe_reason"]) for o in row["operations"]}


async def _failures(org: str, digest: str) -> dict[str, int]:
    from server.core.ch import own_write_reads
    from server.live.store import specs

    with own_write_reads():
        rows = {op: await specs.op_row(org, NS, NAME, digest, op) for op in _OPS}
    return {op: int(r["consecutive_failures"]) for op, r in rows.items() if r is not None}


async def _audit(
    ch_client: Any, org: str, event: str, at_least: int, *, wait_s: float = 10.0
) -> list[dict[str, Any]]:
    """The audit rows of `event`, once at least `at_least` are written, or after `wait_s`."""
    rows: list[Any] = []
    for _ in range(int(wait_s * 10)):
        rows = ch_client.query(
            "SELECT subject FROM loom.audit_log WHERE org = {org:String} "
            "AND namespace = {ns:String} AND event_type = {event:String}",
            parameters={"org": org, "ns": NS, "event": event},
        ).result_rows
        if len(rows) >= at_least:
            break
        await asyncio.sleep(0.1)
    return [json.loads(s) for (s,) in rows]


async def test_a_failing_probe_shows_in_the_catalogue_and_notifies_the_owner(
    served: Any,
    live_targets: LiveTargets,
    mint_test_token: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.ch import get_client
    from server.live.app import cards
    from server.tasks.app import inbox_notices

    org, admin, digest = await _ready(served, mint_test_token, live_targets)
    inbox = await _reminded(served, mint_test_token, org, NS)
    gauge = _probe_only(monkeypatch, org)
    sent: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    deliver = inbox_notices.deliver

    async def delivered(notice: Any) -> bool:
        wrote = await deliver(notice)
        if not sent.done():
            sent.set_result(wrote)
        return wrote

    monkeypatch.setattr(inbox_notices, "deliver", delivered)
    db = live_targets.database
    # Every operation reads the table, and the two columns they all read are its sorting
    # key, which ClickHouse renames no column of: the table is renamed.
    live_targets.ch.command(f"RENAME TABLE {db}.errors TO {db}.errors_moved")

    out = await _pass()
    assert (out["probed"], out["probe_failing"], out["probes_left"]) == (4, 4, 0)
    states = await _ops(served, admin, org)
    assert {s for s, _ in states.values()} == {"failing"}
    assert states["errors_by_service"] == ("failing", "upstream_error:unknown_identifier")
    assert await _failures(org, digest) == dict.fromkeys(_OPS, 1)
    assert gauge and gauge[-1] >= 4

    # The catalogue card and the operation's search hit show it.
    cards._OPS.clear()
    viewer = token(mint_test_token, org, NS, "viewer")
    card = await post(
        served,
        viewer,
        "knowledge.get",
        {"org": org, "namespace": NS, "source_uri": f"catalog://{NS}/registration/{NAME}"},
    )
    assert card.status_code == 200, card.text[:800]
    assert "(upstream_error:unknown_identifier)" in str(card.json()["content"])
    found = await post(
        served,
        viewer,
        "search.query",
        {"org": org, "namespace": NS, "query": "error count by service"},
    )
    assert found.status_code == 200, found.text[:800]
    hits = (found.json().get("catalog") or {}).get("results") or []
    [hit] = [h for h in hits if h["name"] == f"{NS}/{NAME}/errors_by_service"]
    assert hit["probe_state"] == "failing"

    # The owners are told once, naming every operation.
    assert await asyncio.wait_for(sent, timeout=30)
    [notice] = await _audit(ch_client, org, "live.source.notice", 1)
    assert notice["state"] == "probe_failing"
    assert sorted(o["operation"] for o in notice["operations"]) == _OPS
    events = await get_client().query_all(
        "SELECT actor, patch FROM loom.task_events WHERE org = {org:String} "
        "AND inbox = {inbox:String} AND event = 'live.operation.probe_failing'",
        params={"org": org, "inbox": inbox},
    )
    [event] = events
    assert event["actor"] == "process:live_check"
    assert json.loads(event["patch"])["source"] == NAME
    probed = await _audit(ch_client, org, "live.probe", 4)
    assert sorted(p["operation"] for p in probed) == _OPS
    assert {p["state"] for p in probed} == {"failing"}

    # An interval later, still failing: counted again, nobody told, nothing audited.
    await _aged(org, digest)
    out = await _pass()
    assert out["probe_failing"] == 4
    assert await _failures(org, digest) == dict.fromkeys(_OPS, 2)
    assert len(await _audit(ch_client, org, "live.source.notice", 2, wait_s=2)) == 1
    assert len(await _audit(ch_client, org, "live.probe", 5, wait_s=2)) == 4

    # The table restored, the next probe reads ok and the count resets.
    live_targets.ch.command(f"RENAME TABLE {db}.errors_moved TO {db}.errors")
    await _aged(org, digest)
    out = await _pass()
    assert (out["probed"], out["probe_failing"]) == (4, 0)
    assert {s for s, _ in (await _ops(served, admin, org)).values()} == {"ok"}
    assert await _failures(org, digest) == dict.fromkeys(_OPS, 0)


async def test_a_transient_probe_failure_writes_nothing(
    served: Any, live_targets: LiveTargets, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.ch import own_write_reads
    from server.live.app import broker
    from server.live.domain.model import SourceRow
    from server.live.store import specs
    from server.settings import settings

    org, _, digest = await _ready(served, mint_test_token, live_targets)
    _probe_only(monkeypatch, org)
    row = await head(org, NS, NAME)
    assert row is not None
    breaker = broker._breaker(SourceRow.of(row).registration())
    for _ in range(settings.live_breaker_failures):
        breaker.record(False)
    with own_write_reads():
        before = [await specs.op_row(org, NS, NAME, digest, op) for op in _OPS]
    out = await _pass()
    assert (out["probed"], out["probe_failing"]) == (0, 0)
    with own_write_reads():
        after = [await specs.op_row(org, NS, NAME, digest, op) for op in _OPS]
    assert after == before


async def test_a_drifted_column_type_reads_failing(
    served: Any, live_targets: LiveTargets, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, admin, _ = await _ready(served, mint_test_token, live_targets)
    _probe_only(monkeypatch, org)
    db = live_targets.database
    # The spec declares `level` a String: only the operation that reads it fails.
    live_targets.ch.command(f"ALTER TABLE {db}.errors MODIFY COLUMN level LowCardinality(String)")
    out = await _pass()
    assert (out["probed"], out["probe_failing"]) == (4, 1)
    states = await _ops(served, admin, org)
    assert states["event"] == ("failing", "upstream_error:columns_mismatch")
    assert {op: s for op, (s, _) in states.items() if op != "event"} == dict.fromkeys(
        ["errors_by_service", "recent", "search_events"], "ok"
    )
