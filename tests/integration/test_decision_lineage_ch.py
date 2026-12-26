"""One record per mined decision on the real schema: a document that states a decision the
extractor holds adds an edge naming the version it restates; one that changes it writes a
version by said time, current when said after the current one, in the history when said
before it, and a proposal when a person stands behind the current one; sources past the
lineage cap fold in place; another writer's decision is never placed onto.

Documents, mining and reads run in-process with the fleet gates open. Skips without
LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.datetimes import as_aware_utc, naive_utc_now, utc_now
from tests.integration import _lineage as lineage
from tests.integration import _versions as v
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = v.NS


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected, the fake model chosen on
    purpose and every live server past the lineage marks."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    v.open_gates(monkeypatch)
    return unique_org("dversions")


@pytest.fixture
def model(org: str, monkeypatch: pytest.MonkeyPatch) -> v.Model:
    return v.scripted(monkeypatch)


def _days_ago(n: int) -> datetime:
    return utc_now().replace(microsecond=0) - timedelta(days=n)


def _naive(at: datetime) -> datetime:
    return as_aware_utc(at).replace(tzinfo=None)


async def test_three_sources_of_one_decision_keep_one_row(org: str) -> None:
    """Fails when a decision three documents state is held as more than one row or record,
    when a later source writes it again instead of adding an edge that names the version
    it restates, when the first source's edge does not name the version it stated once
    another restates it, or when the edges do not read in the order they were said."""
    key = v.key()
    uris = [f"design/retries-{n}.md" for n in range(3)]
    first = await v.mine(org, NS, uris[0], v.doc(v.THREE), at=_days_ago(3))
    assert v.action(first, key) == "written"
    for n, uri in enumerate(uris[1:], 1):
        report = await v.mine(org, NS, uri, v.doc(v.THREE), at=_days_ago(3 - n))
        assert v.action(report, key) == "restated", report.records

    assert list(await lineage.rows(org, NS)) == [key]
    recs = await v.records_of(org, NS, key)
    rid = v.active(recs)
    assert list(recs) == [rid]
    got = sorted(
        (await v.edges_of(org, NS, key)).values(), key=lambda e: as_aware_utc(e["said_at"])
    )
    assert [e["source_uri"] for e in got] == uris
    assert [e["stance"] for e in got] == ["states", "restates", "restates"]
    assert [list(e["record_ids"]) for e in got] == [[rid], [rid], [rid]]
    assert {e["state"] for e in got} == {"live"}


async def test_a_documents_change_is_placed_by_item_time(org: str) -> None:
    """Fails when a change one document states is placed against another document's
    decision on two clocks, the first version said at its ingest time and the change at
    its item time: a change made after the first document was modified but before it was
    mined would join the history."""
    key = v.key()
    first, second = _days_ago(3), _days_ago(2)
    report = await v.mine(org, NS, "design/a.md", v.doc(v.THREE), at=first)
    assert v.action(report, key) == "written", report.records
    recs = await v.records_of(org, NS, key)
    assert recs[v.active(recs)]["valid_at"] == _naive(first)

    report = await v.mine(org, NS, "design/b.md", v.doc(v.FIVE), at=second)
    assert v.action(report, key) == "version", report.records
    recs = await v.records_of(org, NS, key)
    current = recs[v.active(recs)]
    assert (current["record"]["outcome"], current["valid_at"]) == (v.FIVE, _naive(second))


async def test_a_change_is_a_version_and_a_change_to_a_pinned_decision_waits(org: str) -> None:
    """Fails when a document that changes a decision does not make its change the current
    version (the earlier one superseded, the row stating the change, the ordinal one
    higher, the first source naming the version it stated), or when a change to a
    decision a person pinned replaces it instead of waiting as a pending proposal."""
    from server.memory.store import decision_proposals

    key = v.key()
    await v.mine(org, NS, "design/a.md", v.doc(v.THREE))
    v1 = v.active(await v.records_of(org, NS, key))
    before = await v.ordinal(org, NS, key)
    await asyncio.sleep(1.1)  # said a second later than the version it changes

    report = await v.mine(org, NS, "design/b.md", v.doc(v.FIVE))
    assert v.action(report, key) == "version", report.records
    recs = await v.records_of(org, NS, key)
    v2 = v.active(recs)
    assert v2 != v1 and recs[v1]["state"] == "superseded"
    assert recs[v2]["record"]["outcome"] == v.FIVE
    assert await v.ordinal(org, NS, key) == before + 1
    assert (await v.head(org, NS, key)).value == v.statement(recs[v2])
    edges = await v.edges_of(org, NS, key)
    assert list(edges["design/a.md"]["record_ids"]) == [v1]
    assert list(edges["design/b.md"]["record_ids"]) == [v2]
    assert edges["design/b.md"]["stance"] == "changes"

    await lineage.pin(org, NS, key)
    await asyncio.sleep(1.1)
    report = await v.mine(org, NS, "design/c.md", v.doc(v.SEVEN))
    assert v.action(report, key) == "proposal", report.records
    assert v.active(await v.records_of(org, NS, key)) == v2
    (proposal,) = (await decision_proposals.pending_of(org, NS, [key]))[key]
    assert (proposal.base_record_id, proposal.source_uri) == (v2, "design/c.md")
    assert json.loads(proposal.record_json)["outcome"] == v.SEVEN
    edge = (await v.edges_of(org, NS, key))["design/c.md"]
    assert (edge["stance"], list(edge["record_ids"])) == ("changes", [proposal.proposal_id])


async def test_an_earlier_change_mined_late_joins_the_history(org: str) -> None:
    """Fails when a change said before the current version, mined after it, replaces the
    current version, waits as a proposal, moves the memory row, raises the ordinal, or
    is not stored as a closed version from its said time to the current one's."""
    from server.memory.store import decision_proposals

    key = v.key()
    await v.mine(org, NS, "design/a.md", v.doc(v.THREE))
    recs = await v.records_of(org, NS, key)
    v1 = v.active(recs)
    before = (await v.ordinal(org, NS, key), (await v.head(org, NS, key)).version)
    said = _days_ago(1)

    report = await v.mine(org, NS, "design/old.md", v.doc(v.FIVE), at=said)
    assert v.action(report, key) == "history", report.records
    recs = await v.records_of(org, NS, key)
    assert v.active(recs) == v1 and recs[v1]["record"]["outcome"] == v.THREE
    (old,) = [rid for rid in recs if rid != v1]
    assert recs[old]["state"] == "superseded" and recs[old]["record"]["outcome"] == v.FIVE
    assert recs[old]["valid_at"] == _naive(said)
    assert recs[old]["valid_to"] == (recs[v1]["valid_at"] or recs[v1]["created_at"])
    assert (await v.ordinal(org, NS, key), (await v.head(org, NS, key)).version) == before
    assert await decision_proposals.pending_of(org, NS, [key]) == {}


async def test_versions_mined_out_of_order_tile_by_said_time(org: str) -> None:
    """Fails when a version said between two held ones, mined last, is not stored between
    them (its interval from its said time to the next one's, the earlier one closed at
    its said time), when the reader does not list the three by said time, or when
    `memory.record.query` about a time inside it does not answer it, about now does not
    answer the latest, or as recorded before it was mined does not serve the first with
    its earlier interval."""
    from server.memory.app.decision_versions_read import versions

    key = v.key()
    t1, t2, t3 = _days_ago(3), _days_ago(2), _days_ago(1)
    citation = f"knowledge:{NS}/design/first.md#{v.SECTION}"
    seeded = await lineage.record_as_extractor(org, NS, citation, v.SECTION, v.THREE, valid_at=t1)
    assert seeded == key
    await lineage.record_mined(org, NS, key, NS, "design/first.md", v.SECTION, v.THREE)
    v1 = v.active(await v.records_of(org, NS, key))

    assert v.action(await v.mine(org, NS, "design/third.md", v.doc(v.SEVEN), at=t3), key) == (
        "version"
    )
    v3 = v.active(await v.records_of(org, NS, key))
    recorded = naive_utc_now()
    await asyncio.sleep(1.1)
    assert v.action(await v.mine(org, NS, "design/second.md", v.doc(v.FIVE), at=t2), key) == (
        "history"
    )

    recs = await v.records_of(org, NS, key)
    assert v.active(recs) == v3
    (v2,) = [rid for rid in recs if rid not in (v1, v3)]
    assert (recs[v2]["valid_at"], recs[v2]["valid_to"]) == (_naive(t2), _naive(t3))
    assert recs[v1]["valid_to"] == _naive(t2)
    assert [x.version_id for x in (await versions(org, NS, [key]))[key]] == [v1, v2, v3]
    inside = t2 + timedelta(hours=12)
    assert (await v.as_of(org, NS, key, inside)).record_id == v2
    assert (await v.as_of(org, NS, key, None)).record_id == v3
    then = await v.as_of(org, NS, key, inside, recorded)
    assert then.record_id == v1
    assert as_aware_utc(then.valid_to) == as_aware_utc(t3)


async def test_sources_past_the_cap_fold_in_place(
    org: str, model: v.Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when restating sources past the lineage cap are not folded earliest first,
    the first and the latest kept, each folded edge live with no quote or speaker; when
    the row's folded count does not follow; or when mining a folded document again
    changes its edges or makes a placement call."""
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_decision_lineage_max_sources", 5)
    key = v.key()
    start = _days_ago(30)
    uris = [f"design/retries-{n:02d}.md" for n in range(9)]
    for n, uri in enumerate(uris[:8]):
        await v.mine(org, NS, uri, v.doc(v.THREE), at=start + timedelta(days=n))

    edges = await v.edges_of(org, NS, key)
    assert sorted(u for u, e in edges.items() if e["stance"] == "folded") == uris[1:4]
    assert (edges[uris[0]]["stance"], edges[uris[7]]["stance"]) == ("states", "restates")
    for uri in uris[1:4]:
        e = edges[uri]
        assert (e["state"], json.loads(e["quotes"]), e["speaker"], list(e["speaker_keys"])) == (
            "live",
            [],
            "",
            [],
        )
    assert await _folded(org, key) == 3

    await v.mine(org, NS, uris[8], v.doc(v.THREE), at=start + timedelta(days=8))
    edges = await v.edges_of(org, NS, key)
    assert sorted(u for u, e in edges.items() if e["stance"] == "folded") == uris[1:5]
    assert sum(1 for e in edges.values() if e["stance"] != "folded") == 5
    assert await _folded(org, key) == 4

    held = {u: (e["stance"], e["version"]) for u, e in edges.items()}
    calls = model.placements
    for _ in range(2):
        await lineage.extract(org, NS, uris[2])
    edges = await v.edges_of(org, NS, key)
    assert {u: (e["stance"], e["version"]) for u, e in edges.items()} == held
    assert await _folded(org, key) == 4
    assert model.placements == calls


async def _folded(org: str, key: str) -> int:
    """The row's count of folded sources, as a decision read serves it."""
    from server.memory.app.decision_trust import trust_fields

    row = await v.head(org, NS, key)
    want = frozenset({"origin", "lineage_folded"})
    return (await trust_fields(org, [row], want=want))[str(row.memory_id)].lineage_folded


async def test_another_writers_decision_is_never_placed_onto(org: str, model: v.Model) -> None:
    """Fails when the extractor places a mined decision onto a decision an agent recorded
    under the same key: an edge on it, a version of it or a placement call."""
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app.decision import handle_decision_record

    out = await handle_decision_record(
        DecisionRecordInput(
            org=org,
            namespace=NS,
            agent="planner",
            category="design:fake",
            scenario=v.SECTION,
            reasoning=v.REASON,
            outcome=v.THREE,
            confidence=0.9,
        )
    )
    assert out.memory_key == v.key()
    report = await v.mine(org, NS, "design/a.md", v.doc(v.THREE))
    assert v.action(report, out.memory_key) == "not_ours", report.records
    assert await lineage.edges(org, namespace=NS) == []
    assert len(await v.records_of(org, NS, out.memory_key)) == 1
    assert model.placements == 0
