"""In-process steps of the decision version tests: the fleet gates opened, a design
document of one section whose outcome each test words, written with an item time, the
key's decision records and memory row as ClickHouse holds them, and a model that finds
chosen stored decisions no longer stated.

The fake model mines one decision from the section, named by its heading path
(`Storage > Retries`), and the placement call reads a recorded decision `same` when its
statement reads as the mined one and `changes` when only the section does
(`server/llm/fake.py`). A document says when its decision was made through its item time
(`source_modified_at`); one without says it now."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime
from typing import Any

import pytest

from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration import _lineage as lineage

NS = "decisions"
SECTION = "Storage > Retries"  # the section the fake model names the decision by
REASON = "A fourth failure is returned to the caller so it can decide."
THREE = "Writes retry three times with backoff."
FIVE = "Writes retry five times with backoff."
SEVEN = "Writes retry seven times with backoff."
# A document holding only this section no longer states the retries decision.
BACKUPS = "# Storage\n\n## Backups\n\nBackups run every hour. A daily backup would lose a day of writes.\n"


def doc(outcome: str) -> str:
    """The design document stating `outcome` for its retries, with the same reason."""
    return f"# Storage\n\n## Retries\n\n{outcome} {REASON}\n"


def key() -> str:
    """The key the extractor writes the retries decision under."""
    from server.memory.app import decisions as svc

    return svc.decision_key("design:fake", SECTION)


def open_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every live server keeps the lineage and people fields and one record per mined
    decision: the extractor writes them and places each candidate among the decisions it
    holds."""
    from server.memory.app import decision_gates

    async def ready() -> bool:
        return True

    monkeypatch.setattr(decision_gates, "lineage_ready", ready)
    monkeypatch.setattr(decision_gates, "people_ready", ready)
    monkeypatch.setattr(decision_gates, "versions_ready", ready)


async def add(
    org: str, namespace: str, uri: str, content: str, *, at: datetime | None = None
) -> int:
    """Write the document, its item time `at` when given; its revision."""
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    out = await handle_knowledge_upsert(
        KnowledgeUpsertInput(
            org=org,
            namespace=namespace,
            source_uri=uri,
            content=content,
            source_modified_at=at.isoformat() if at else None,
        )
    )
    assert out.written, out
    return int(out.revision)


async def mine(
    org: str,
    namespace: str,
    uri: str,
    content: str,
    *,
    at: datetime | None = None,
    settle: bool = True,
) -> Any:
    """Write the document and mine it as the source sync worker does; the run's report,
    once the edge deletes the run left running have landed (`edges_settled`) unless
    `settle` is False, for a test that the run's next reader finds its drops applied."""
    await add(org, namespace, uri, content, at=at)
    report = await lineage.extract(org, namespace, uri)
    if settle:
        await edges_settled(org)
    return report


async def edges_settled(org: str) -> None:
    """Return once ClickHouse applied every delete of the org's edges: a run that deletes
    a decision drops its edge without waiting for the delete (`decision_sources.drop_edges`),
    so a read right after it could still find the edge."""
    from server.core.ch import get_client

    for _ in range(200):
        (row,) = await get_client().query_all(
            "SELECT count() AS n FROM system.mutations WHERE database = 'loom'"
            " AND table = 'decision_sources' AND NOT is_done"
            " AND position(command, {org:String}) > 0",
            {"org": org},
        )
        if not int(row["n"]):
            return
        await asyncio.sleep(0.05)
    pytest.fail(f"the edge deletes of {org} did not land")


def action(report: Any, memory_key: str) -> str:
    """What the run did with the candidate under `memory_key`."""
    (rec,) = [r for r in report.records if r.memory_key == memory_key]
    return str(rec.action)


async def records_of(org: str, namespace: str, memory_key: str) -> dict[str, dict[str, Any]]:
    """record id -> the key's decision record as ClickHouse holds it, any status, its
    JSON parsed under `record`."""
    from server.core.ch import get_client
    from server.memory.domain.decision_schema import SCHEMA_NAME

    await lineage.projected(org, namespace)
    rows = await get_client().query_all(
        "SELECT toString(record_id) AS rid, toString(status) AS state, record_json, valid_at,"
        " valid_to, created_at, version FROM loom.memory_records FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND schema_name = {schema:String}"
        " AND memory_key = {key:String}",
        {"org": org, "ns": namespace, "schema": SCHEMA_NAME, "key": memory_key},
    )
    return {str(r["rid"]): {**r, "record": json.loads(str(r["record_json"]))} for r in rows}


def active(recs: dict[str, dict[str, Any]]) -> str:
    """The one active record's id."""
    (rid,) = [rid for rid, r in recs.items() if r["state"] == "active"]
    return rid


def statement(rec: dict[str, Any]) -> str:
    """What the key's memory row states while the record `rec` (a `records_of` value) is
    its current version: the record's fields as one statement, a part's closing full stop
    left out (`memory_value`)."""
    from server.memory.domain.decision_statement import memory_value

    return memory_value(rec["record"])


async def head(org: str, namespace: str, memory_key: str) -> Any:
    """The extractor's memory row of the key."""
    from server.memory.store import memory_rows_by_identity_keys

    ident = (org, namespace, EXTRACTOR_AGENT, "-", "-", memory_key)
    return (await memory_rows_by_identity_keys([ident], sequential=True))[ident]


async def ordinal(org: str, namespace: str, memory_key: str) -> int:
    """The key's revision as its record history counts it."""
    from server.memory.store import records

    return (await records.decision_record_history(org, namespace, [memory_key]))[memory_key].ordinal


async def edges_of(org: str, namespace: str, memory_key: str) -> dict[str, dict[str, Any]]:
    """source uri -> the decision's edge from it, a deleted one left out."""
    got = await lineage.edges(org, namespace=namespace, memory_key=memory_key)
    return {str(e["source_uri"]): e for e in got if e["state"] != "deleted"}


async def as_of(
    org: str, namespace: str, memory_key: str, at: datetime | None, known: datetime | None = None
) -> Any:
    """The key's record `memory.record.query` answers about the world time `at` (now when
    None), as recorded by `known` (now when None)."""
    from server.memory.api.models_records import MemoryRecordQueryInput
    from server.memory.app import records as record_app
    from server.memory.domain.decision_schema import SCHEMA_NAME

    query = MemoryRecordQueryInput(
        org=org, namespace=namespace, schema_name=SCHEMA_NAME, as_of=at, known_as_of=known
    )
    rows = (await record_app.handle_memory_record_query(query)).rows
    (row,) = [r for r in rows if r.memory_key == memory_key]
    return row


class Model:
    """The fake model, except that the support check finds each stored decision whose key
    is in `gone` no longer stated; it counts the placement calls."""

    def __init__(self, fake: Any) -> None:
        self.fake = fake
        self.gone: set[str] = set()
        self.placements = 0

    async def complete(self, system: str, user: str, **kw: Any) -> Any:
        from server.memory.domain import decision_extract as dx

        if system.startswith(dx.LINEAGE_SYSTEM):
            self.placements += 1
        out = await self.fake.complete(system, user, **kw)
        try:
            verdicts = json.loads(out.text)
        except ValueError:
            return out
        stored = verdicts.get("stored") if isinstance(verdicts, dict) else None
        if not self.gone or not isinstance(stored, list):
            return out
        for v in stored:
            if v.get("id") in self.gone:
                v["still_stated"] = False
        return replace(out, text=json.dumps(verdicts))


def scripted(monkeypatch: pytest.MonkeyPatch) -> Model:
    """The scripted model in place of the configured one."""
    from server.llm import client as llm_client

    model = Model(llm_client.get_llm_client())
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: model)
    return model
