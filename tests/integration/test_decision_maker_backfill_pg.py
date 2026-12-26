"""The decision maker backfill under the Postgres authority, on a Postgres database of its
own beside the test ClickHouse (`server.memory.app.decision_backfill`). A record an older
build mined, storing the extractor as its maker, is its key's head with a pending
`record.publish` job carrying it, and ClickHouse holds it too. After the backfill neither
the head, its field rows, the job's copy nor ClickHouse's record read with FINAL names the
extractor as the maker."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest

from server.core import ch, jobs, pg
from server.memory.app import decision_backfill as backfill
from server.memory.domain.decision_people import MINING_PROCESS
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store import pg_records, record_schemas
from server.settings import settings
from server.workers import pg_publish_jobs as loop
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "team"
KEY = "deploy:how releases roll out"
NOW = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
RECORD = {
    "category": "deploy",
    "scenario": "How releases roll out",
    "reasoning": "A failed release rolls back in seconds.",
    "outcome": "Blue-green",
    "decision_maker": MINING_PROCESS,
}


@pytest.fixture(autouse=True)
def _needs_clickhouse() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")


@pytest.fixture
async def stores(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as dsn:
        # A pool an earlier test left open still points at its database.
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(loop, "_partitions", {})
        monkeypatch.setattr(loop, "_after", {})
        client = ch.get_client()
        await client.connect()
        try:
            yield dsn
        finally:
            await client.disconnect()
            await pg.close_pool()


async def _seeded(org: str) -> str:
    """The mined record at version 2 in ClickHouse with its decision maker and outcome field
    rows, held as the key's head in Postgres and carried by a pending `record.publish` job;
    its id."""
    from server.memory.app.kind_records import ensure_kind_schema
    from server.memory.domain.record_kinds import KINDS

    await ensure_kind_schema(org, NS, KINDS[SCHEMA_NAME])
    schema = await record_schemas.by_name(org, NS, SCHEMA_NAME)
    assert schema is not None
    row = {
        "record_id": str(uuid4()),
        "org": org,
        "namespace": NS,
        "schema_id": str(schema["schema_id"]),
        "schema_name": SCHEMA_NAME,
        "memory_key": KEY,
        "memory_id": None,  # a decision record names no memory row
        "identity_agent": EXTRACTOR_AGENT,
        "user_id": "-",
        "session_id": "-",
        "record_json": json.dumps(RECORD, sort_keys=True),
        "status": "active",
        "valid_at": NOW,
        "valid_to": None,
        "version": 2,
        "created_at": NOW,
        "updated_at": NOW,
        "tombstoned_at": None,
    }
    fields = [
        {
            "org": org,
            "namespace": NS,
            "schema_name": SCHEMA_NAME,
            "record_id": row["record_id"],
            "field_name": name,
            "field_type": "string",
            "value_string": RECORD[name],
            "value_number": 0.0,
            "value_bool": False,
            "value_state": "value",
            "evidence_id": None,
            "version": 2,
            "created_at": NOW,
            "tombstoned_at": None,
        }
        for name in ("decision_maker", "outcome")
    ]
    await ch.get_client().insert("loom.memory_records", [row])
    await ch.get_client().insert("loom.memory_record_fields", fields)
    await pg.execute(
        "INSERT INTO loom.records (org, namespace, schema_name, memory_key, record_id, "
        "schema_id, identity_agent, user_id, session_id, record_json, created_at, updated_at, "
        "version) VALUES ($1, $2, $3, $4, $5::uuid, $6::uuid, $7, '-', '-', $8, now(), "
        "now(), $9)",
        org,
        NS,
        SCHEMA_NAME,
        KEY,
        row["record_id"],
        row["schema_id"],
        EXTRACTOR_AGENT,
        row["record_json"],
        row["version"],
    )
    for field in fields:
        await pg.execute(
            "INSERT INTO loom.record_fields (org, namespace, record_id, field_name, field_type, "
            "value_string) VALUES ($1, $2, $3::uuid, $4, 'string', $5)",
            org,
            NS,
            row["record_id"],
            field["field_name"],
            json.dumps(field["value_string"]),
        )
    await jobs.enqueue(org, pg_records.KIND, pg_records.encode_payload([row], fields), namespace=NS)
    return str(row["record_id"])


def _names_extractor(record_json: str) -> bool:
    return bool(json.loads(record_json).get("decision_maker") == MINING_PROCESS)


async def _postgres(org: str) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    """The heads' JSON, the decision maker field rows' values, and the pending jobs' rows."""
    heads = await pg.fetch("SELECT record_json FROM loom.records WHERE org = $1", org)
    makers = await pg.fetch(
        "SELECT value_string FROM loom.record_fields WHERE org = $1"
        " AND field_name = 'decision_maker'",
        org,
    )
    payloads = await pg.fetch(
        "SELECT payload::text AS payload FROM loom.jobs WHERE org = $1 AND kind = $2",
        org,
        pg_records.KIND,
    )
    pending: list[dict[str, Any]] = []
    for p in payloads:
        records, fields, _conflicts = pg_records.decode_payload(json.loads(p["payload"]))
        pending += records + fields
    return (
        [str(h["record_json"]) for h in heads],
        [str(m["value_string"]) for m in makers],
        pending,
    )


async def test_the_backfill_leaves_no_store_naming_the_extractor_as_maker(stores: str) -> None:
    """Fails when, after the backfill, the key's Postgres head, its decision maker field row,
    the pending job's copy of the record or of that field row, or ClickHouse's record read
    with FINAL still names the extractor as the maker, so a publication or a read would
    serve it again."""
    org = unique_org("dmakerpg")
    rid = await _seeded(org)
    heads, makers, pending = await _postgres(org)
    assert [_names_extractor(h) for h in heads] == [True]
    assert makers and json.loads(makers[0]) == MINING_PROCESS
    assert pending

    assert await backfill.maker_backfill_turn(org) == backfill.Turn(None, 1, False)

    heads, makers, pending = await _postgres(org)
    assert heads and not any(_names_extractor(h) for h in heads)
    assert MINING_PROCESS not in [json.loads(m) for m in makers]
    for row in pending:
        if "record_json" in row:
            assert not _names_extractor(str(row["record_json"])), row
        elif row.get("field_name") == "decision_maker":
            assert row.get("value_string") != MINING_PROCESS, row
    stored = await ch.get_client().query_one(
        "SELECT record_json FROM loom.memory_records FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND record_id = {rid:UUID}",
        {"org": org, "ns": NS, "rid": rid},
    )
    assert stored is not None and not _names_extractor(str(stored["record_json"]))
    record = json.loads(stored["record_json"])
    assert record["decision_maker"] == "" and record["outcome"] == RECORD["outcome"]
