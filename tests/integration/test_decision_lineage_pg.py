"""Decision versions under the Postgres authority: a version write, a history version, a
per-edge retire and a version retire leave the authority's memory head and record head
and ClickHouse's copies in agreement, and a history version writes no memory revision.

Documents, mining and reads run in-process with the fleet gates open, in the
`integration-postgres` job, whose server and this process share the authority. Skips
under the ClickHouse authority.
"""

from __future__ import annotations

import asyncio
import os
from datetime import timedelta
from typing import Any

import pytest

from server.core import pg
from server.core.datetimes import utc_now
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration import _versions as v
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = v.NS


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org under the Postgres authority, with this process's client connected,
    the fake model chosen on purpose and every live server past the lineage marks."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    pg.enabled() or pytest.skip("needs the Postgres authority")
    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    v.open_gates(monkeypatch)
    return unique_org("dversionspg")


@pytest.fixture
def model(org: str, monkeypatch: pytest.MonkeyPatch) -> v.Model:
    return v.scripted(monkeypatch)


async def _authority(org: str, key: str) -> tuple[int, str, str]:
    """The memory head's version and value and the active record's id, as the authority
    holds them."""
    from server.memory.store import pg_memory

    ident = (org, NS, EXTRACTOR_AGENT, "-", "-", key)
    head = (await pg_memory.heads_by_keys([ident]))[ident]
    rid = await pg.fetchval(
        "SELECT record_id::text FROM loom.records WHERE org = $1 AND namespace = $2"
        " AND schema_name = $3 AND memory_key = $4",
        org,
        NS,
        SCHEMA_NAME,
        key,
    )
    return int(head["version"]), str(head["value"]), str(rid)


async def _agreed(org: str, key: str) -> tuple[int, str, str]:
    """The authority's heads once ClickHouse's copies hold the same memory version and
    value and the same active record."""

    from server.core.ch import get_client

    async def same() -> tuple[int, str, str] | None:
        want = await _authority(org, key)
        row = await get_client().query_one(
            "SELECT version, value FROM loom.memory FINAL WHERE org = {org:String}"
            " AND namespace = {ns:String} AND agent = {agent:String} AND user_id = '-'"
            " AND session_id = '-' AND memory_key = {key:String}",
            {"org": org, "ns": NS, "agent": EXTRACTOR_AGENT, "key": key},
        )
        recs = await v.records_of(org, NS, key)
        active = [rid for rid, r in recs.items() if r["state"] == "active"]
        got = (int(row["version"]), str(row["value"]), active) if row else None
        return want if got == (*want[:2], [want[2]]) else None

    return await eventually(same, max_wait=30, description="ClickHouse to hold the heads")


async def test_version_and_history_writes_agree_with_the_authority(org: str) -> None:
    """Fails when a version write leaves the authority's memory or record head apart from
    ClickHouse's copy, or when a history version writes a memory revision."""
    key = v.key()
    await v.mine(org, NS, "design/a.md", v.doc(v.THREE))
    await asyncio.sleep(1.1)
    report = await v.mine(org, NS, "design/b.md", v.doc(v.FIVE))
    assert v.action(report, key) == "version", report.records
    version, value, rid = await _agreed(org, key)
    current = (await v.records_of(org, NS, key))[rid]
    assert current["record"]["outcome"] == v.FIVE and value == v.statement(current)

    said = utc_now().replace(microsecond=0) - timedelta(days=1)
    report = await v.mine(org, NS, "design/old.md", v.doc(v.SEVEN), at=said)
    assert v.action(report, key) == "history", report.records
    assert await _agreed(org, key) == (version, value, rid)
    assert len(await v.records_of(org, NS, key)) == 3


async def test_retires_agree_with_the_authority(org: str, model: v.Model) -> None:
    """Fails when dropping one source of a decision, then the only source of its current
    version, leaves the authority's memory or record head apart from ClickHouse's copy,
    or the retired version current."""
    key = v.key()
    await v.mine(org, NS, "design/a.md", v.doc(v.THREE))
    v1 = v.active(await v.records_of(org, NS, key))
    await asyncio.sleep(1.1)
    await v.mine(org, NS, "design/b.md", v.doc(v.FIVE))
    report = await v.mine(org, NS, "design/b2.md", v.doc(v.FIVE))
    assert v.action(report, key) == "restated", report.records
    held = await _agreed(org, key)

    model.gone = {key}
    report = await v.mine(org, NS, "design/b2.md", v.BACKUPS)
    assert report.retired_sources == [key]
    assert await _agreed(org, key) == held

    report = await v.mine(org, NS, "design/b.md", v.BACKUPS)
    assert report.retired_sources == [key]
    _version, value, rid = await _agreed(org, key)
    assert rid == v1 and value == v.statement((await v.records_of(org, NS, key))[v1])
