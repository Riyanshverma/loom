"""The decision maker backfill on ClickHouse (`server.memory.app.decision_backfill`).
Decisions an older build mined store the extractor as their maker, and every read serves
it as no one: the decision reads with no basis, and `memory.record.query` with an empty
maker. Once the backfill's turns have passed over the org, no record or field row read with
FINAL names the extractor and the turns queued no mutation. The record-time history keeps
the stored value, and `memory.record.query` at a record time before the backfill, like
`memory.record.history`, serves it as an empty maker. A decision an agent wrote keeps its
maker and reads `self`. A decision record names no memory row: while a review holds the
lease of the decision's live row, the turn leaves its key and keeps its cursor.

Handlers run in-process; skips without LOOM_CH_HOST. The turns run on this test's org
alone: the pass's org walk and its fleet gate are unit tests
(tests/unit/test_decision_backfill.py)."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

import pytest

from server.core.ch import get_client
from server.core.datetimes import utc_now
from server.memory.api.models_records import (
    MemoryRecordHistoryInput,
    MemoryRecordQueryInput,
    MemoryRecordQueryOutput,
)
from server.memory.app import decision_backfill as backfill
from server.memory.app import decision_review
from server.memory.app import records as record_app
from server.memory.domain.decision_people import MINING_PROCESS
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.lineage import EXTRACTOR_AGENT, EXTRACTOR_WRITER
from server.memory.store import memory_rows_by_identity_keys
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "decisions"
AGENT = "planner"


@pytest.fixture
async def org() -> str:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    return unique_org("dmaker")


async def _recorded(org: str, agent: str, scenario: str) -> str:
    """A decision `agent` recorded with no maker sent; its key."""
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app.decision import handle_decision_record

    out = await handle_decision_record(
        DecisionRecordInput(
            org=org,
            namespace=NS,
            agent=agent,
            category="deploy",
            scenario=scenario,
            reasoning="A smaller change rolls back faster.",
            outcome="Weekly releases",
        )
    )
    return out.memory_key


async def _records(org: str) -> dict[str, dict[str, Any]]:
    """Each decision key's record as it stands (FINAL): its id, version, JSON and memory id
    ('' for none)."""
    rows = await get_client().query_all(
        "SELECT memory_key, toString(record_id) AS rid, version, record_json,"
        " ifNull(toString(memory_id), '') AS mid FROM loom.memory_records FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND schema_name = {schema:String}",
        {"org": org, "ns": NS, "schema": SCHEMA_NAME},
    )
    return {
        str(r["memory_key"]): {
            "rid": str(r["rid"]),
            "version": int(r["version"]),
            "record": json.loads(r["record_json"]),
            "mid": str(r["mid"]),
        }
        for r in rows
    }


async def _mined(org: str, scenario: str) -> str:
    """A decision recorded under the extractor's name, which stores no maker, then
    rewritten to name the extractor as its maker, as an older build stored every decision it
    mined; its key."""
    key = await _recorded(org, EXTRACTOR_AGENT, scenario)
    held = (await _records(org))[key]
    assert not held["record"].get("decision_maker")
    named = held["record"] | {"decision_maker": MINING_PROCESS}
    change = record_app.RecordChange(named, read_version=held["version"])
    assert await record_app.restamp_records(org, NS, SCHEMA_NAME, key, {held["rid"]: change}) == 1
    return key


def _served_makers(out: MemoryRecordQueryOutput) -> dict[str, Any]:
    """Each served record's key and decision maker."""
    return {r.memory_key: r.record.get("decision_maker") for r in out.rows}


async def _makers(org: str) -> list[str]:
    """The values of the org's decision maker field rows as they stand (FINAL)."""
    rows = await get_client().query_all(
        "SELECT value_string FROM loom.memory_record_fields FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND schema_name = {schema:String}"
        " AND field_name = 'decision_maker'",
        {"org": org, "ns": NS, "schema": SCHEMA_NAME},
    )
    return [str(r["value_string"]) for r in rows]


async def _mutations(org: str) -> int:
    """The mutations naming the org on the three record tables."""
    row = await get_client().query_one(
        "SELECT count() AS n FROM system.mutations WHERE database = 'loom'"
        " AND table IN ('memory_records', 'memory_record_fields', 'memory_record_versions')"
        " AND position(command, {org:String}) > 0",
        {"org": org},
    )
    return int((row or {}).get("n") or 0)


async def _backfilled(org: str) -> int:
    """The org's turns, two records a page, until a page comes back short; the records
    rewritten."""
    cursor, rewritten = backfill.START, 0
    while True:
        turn = await backfill.maker_backfill_turn(org, cursor, limit=2)
        assert not turn.left
        rewritten += turn.rewritten
        if turn.after is None:
            return rewritten
        cursor = turn.after


async def test_the_backfill_empties_the_extractor_as_maker_and_nothing_else(org: str) -> None:
    """Fails when a record the extractor mined still names it as its maker under FINAL
    after the backfill, in its JSON or its field row, when a mined decision reads as
    decided by someone before it, now or at a record time before the backfill, when the
    backfill queues a mutation or drops the record-time history, or when it changes a
    decision another writer recorded."""
    from server.memory.app.decision_versions_read import versions

    mined = [await _mined(org, f"Release train {n}") for n in range(3)]
    own = await _recorded(org, AGENT, "Who signs off a release")
    before = await _records(org)
    query = MemoryRecordQueryInput(org=org, namespace=NS, schema_name=SCHEMA_NAME)
    served = dict.fromkeys(mined, "") | {own: AGENT}
    for key in mined:
        assert before[key]["record"]["decision_maker"] == MINING_PROCESS
        (version,) = (await versions(org, NS, [key]))[key]
        assert version.people.decision_maker is None
        assert version.people.decision_maker_basis is None
    assert _served_makers(await record_app.handle_memory_record_query(query)) == served
    await asyncio.sleep(0.05)
    then = utc_now()
    await asyncio.sleep(0.05)
    queued = await _mutations(org)

    assert await _backfilled(org) == len(mined)

    after = await _records(org)
    for key in mined:
        assert after[key]["rid"] == before[key]["rid"]
        assert after[key]["version"] > before[key]["version"]
        record = after[key]["record"]
        assert record["decision_maker"] == ""
        assert not record.get("decision_maker_basis") and not record.get("decision_maker_ref")
        assert {k: v for k, v in record.items() if not k.startswith("decision_maker")} == {
            k: v for k, v in before[key]["record"].items() if not k.startswith("decision_maker")
        }
    assert MINING_PROCESS not in await _makers(org)
    assert await _mutations(org) == queued
    assert await backfill.maker_backfill_turn(org) == backfill.Turn(None, 0, False)

    # The record-time history keeps what was stored; a read from before the backfill
    # serves those rows, and every history row, with the maker empty.
    key = mined[0]
    held = await get_client().query_one(
        "SELECT record_json FROM loom.memory_record_versions WHERE org = {org:String}"
        " AND namespace = {ns:String} AND schema_name = {schema:String}"
        " AND memory_key = {key:String} AND version = {v:UInt64} LIMIT 1",
        {"org": org, "ns": NS, "schema": SCHEMA_NAME, "key": key, "v": before[key]["version"]},
    )
    assert held is not None
    assert json.loads(held["record_json"])["decision_maker"] == MINING_PROCESS
    earlier = await record_app.handle_memory_record_query(
        query.model_copy(update={"known_as_of": then})
    )
    assert {r.memory_key: r.version for r in earlier.rows} == {
        k: str(before[k]["version"]) for k in before
    }
    assert _served_makers(earlier) == served
    for row in earlier.rows:
        if row.memory_key in mined:
            assert not row.record.get("decision_maker_basis")
            assert not row.record.get("decision_maker_ref")
    history = await record_app.handle_memory_record_history(
        MemoryRecordHistoryInput(org=org, namespace=NS, record_id=before[key]["rid"])
    )
    versions_served = {r.version for r in history.rows}
    assert {str(before[key]["version"]), str(after[key]["version"])} <= versions_served
    assert not any(r.record.get("decision_maker") for r in history.rows)

    assert after[own] == before[own]
    (version,) = (await versions(org, NS, [own]))[own]
    assert version.people.decision_maker is not None
    assert version.people.decision_maker.name == AGENT
    assert version.people.decision_maker_basis == "self"


async def test_a_review_holding_the_decision_leaves_its_key_to_the_next_turn(org: str) -> None:
    """Fails when the turn rewrites a decision's records while a review holds the lease of
    the decision's live row: a decision record names no memory row, so the turn finds the
    row by the extractor's identity and the key."""
    key = await _mined(org, "Release train")
    held = (await _records(org))[key]
    assert held["mid"] == ""
    ident = (org, NS, *EXTRACTOR_WRITER, key)
    head = (await memory_rows_by_identity_keys([ident], sequential=True))[ident]

    async with decision_review.review_lease(org, str(head.memory_id)):
        turn = await backfill.maker_backfill_turn(org)
    assert turn == backfill.Turn(backfill.START, 0, True)
    assert (await _records(org))[key] == held

    assert await backfill.maker_backfill_turn(org) == backfill.Turn(None, 1, False)
    assert (await _records(org))[key]["record"]["decision_maker"] == ""
