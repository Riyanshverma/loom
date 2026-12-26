"""Retiring one source of a mined decision on the real schema: a document that no longer
states a decision other documents still state drops only its own edge; a version no
remaining source supports is retired and the version said latest among the rest becomes
current, the intervals tiling again, and a document resting on the retired version reads
`revised`; a version a person stands behind stays, tagged `source-changed`; a decision
only the document stated goes as it always did; a privacy keep empties an edge's
speaker.

Documents, mining and reads run in-process with the fleet gates open; the support check
finds the decisions a test names no longer stated. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import os
from collections import OrderedDict
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.datetimes import as_aware_utc, utc_now
from server.memory.domain.decision_schema import SOURCE_CHANGED_TAG
from tests.integration import _lineage as lineage
from tests.integration import _versions as v
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = v.NS
RESTING = "kb/uploads.md"  # a document resting on the retries decision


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
    return unique_org("dretire")


@pytest.fixture
def model(org: str, monkeypatch: pytest.MonkeyPatch) -> v.Model:
    return v.scripted(monkeypatch)


def _days_ago(n: int) -> datetime:
    return utc_now().replace(microsecond=0) - timedelta(days=n)


async def _drop(org: str, model: v.Model, uri: str, namespace: str = NS) -> Any:
    """Rewrite the document without the retries section and mine it, the support check
    finding the retries decision no longer stated; the run's report. The test reads on
    at once: a source's edge drop has applied when its run returns, so the next run on
    the decision counts only the sources left."""
    model.gone = {v.key()}
    report = await v.mine(org, namespace, uri, v.BACKUPS, settle=False)
    model.gone = set()
    return report


def _links_open(monkeypatch: pytest.MonkeyPatch, org: str) -> None:
    """Every live server writes and checks a document's `decisions:` links, and the
    decision-link pass reads this org alone, from fresh state."""
    from server.core import org_registry
    from server.knowledge.app import anchor_reconcile, decision_gate, decision_link_pass
    from server.settings import settings

    async def links_open() -> bool:
        return True

    async def this_org(*_refused: Any) -> list[str]:
        return [org]  # a pass checks no other test's org

    async def none_refused() -> list[str]:
        return []

    monkeypatch.setattr(decision_gate, "links_open", links_open)
    monkeypatch.setattr(decision_link_pass, "_orgs", this_org)
    monkeypatch.setattr(anchor_reconcile, "_orgs", this_org)
    for name, fresh in (
        ("_SEEN", OrderedDict()),
        ("_THROUGH", {}),
        ("_FAILS", {}),
        ("_FAILED_NOW", set()),
        ("_LAST_CURSOR", None),
    ):
        monkeypatch.setattr(decision_link_pass, name, fresh)
    monkeypatch.setattr(org_registry, "work_refused", none_refused)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(settings, "code_doc_anchors_enabled", True)


async def _link_state(org: str) -> str:
    """The state of RESTING's `rests_on` edge once a decision-link pass ran."""
    from server.core.ch import get_client
    from server.knowledge.app import decision_link_pass

    out = await decision_link_pass.run()
    assert "idle" not in out, out
    (row,) = await get_client().query_all(
        "SELECT toString(state) AS state FROM loom.document_links FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
        " AND kind = 'rests_on' AND tombstoned_at IS NULL",
        {"org": org, "ns": NS, "uri": RESTING},
    )
    return str(row["state"])


async def _changed(org: str) -> tuple[str, str]:
    """The retries decision stated by design/a.md, then changed by design/b.md a second
    later: v1 and the current v2, each with its one source."""
    key = v.key()
    await v.mine(org, NS, "design/a.md", v.doc(v.THREE))
    v1 = v.active(await v.records_of(org, NS, key))
    await asyncio.sleep(1.1)
    report = await v.mine(org, NS, "design/b.md", v.doc(v.FIVE))
    assert v.action(report, key) == "version", report.records
    return v1, v.active(await v.records_of(org, NS, key))


async def test_a_source_that_drops_a_restated_decision_drops_only_its_edge(
    org: str, model: v.Model
) -> None:
    """Fails when a document that no longer states a decision another document restates
    deletes the decision or its version, or leaves its own edge."""
    key = v.key()
    await v.mine(org, NS, "design/m.md", v.doc(v.THREE))
    report = await v.mine(org, NS, "design/t.md", v.doc(v.THREE))
    assert v.action(report, key) == "restated", report.records
    recs = await v.records_of(org, NS, key)

    report = await _drop(org, model, "design/m.md")
    assert report.retired_sources == [key] and key not in report.retired
    assert list(await v.edges_of(org, NS, key)) == ["design/t.md"]
    assert (await lineage.rows(org, NS))[key]["tombstoned_at"] is None
    assert await v.records_of(org, NS, key) == recs


async def test_a_source_that_drops_the_version_it_stated_alone_retires_it(
    org: str, model: v.Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a document that no longer states the current version, which it alone
    stated, keeps the version, deletes the decision, or leaves the earlier version
    behind: that version must be active again with the next ordinal, stated by the row
    and answered about now, its own source kept; or when a document written against the
    retired version does not read `revised`."""
    key = v.key()
    v1, v2 = await _changed(org)
    before = await v.ordinal(org, NS, key)
    _links_open(monkeypatch, org)
    await v.add(org, NS, RESTING, f"---\ndecisions:\n  - {key}\n---\n# Uploads\n\nWrites retry.\n")
    assert await _link_state(org) == "live"
    # A second source of the change, which still states it, keeps it.
    report = await v.mine(org, NS, "design/b2.md", v.doc(v.FIVE))
    assert v.action(report, key) == "restated", report.records
    report = await _drop(org, model, "design/b2.md")
    assert report.retired_sources == [key]
    assert v.active(await v.records_of(org, NS, key)) == v2

    report = await _drop(org, model, "design/b.md")
    assert report.retired_sources == [key] and key not in report.retired
    recs = await v.records_of(org, NS, key)
    assert recs[v2]["state"] == "tombstoned"
    assert v.active(recs) == v1
    assert await v.ordinal(org, NS, key) == before + 1
    assert (await v.head(org, NS, key)).value == v.statement(recs[v1])
    assert (await v.as_of(org, NS, key, None)).record_id == v1
    assert list(await v.edges_of(org, NS, key)) == ["design/a.md"]
    assert await _link_state(org) == "revised"


async def test_a_source_that_states_a_decision_otherwise_names_its_change_alone(
    org: str, model: v.Model
) -> None:
    """Fails when the edge of a document that is one of a decision's sources keeps naming
    the version it stated once it states the decision otherwise: the retire step would
    then retire the change it placed, and its next mining would place it again."""
    key = v.key()
    await v.mine(org, NS, "design/a.md", v.doc(v.THREE))
    v1 = v.active(await v.records_of(org, NS, key))
    report = await v.mine(org, NS, "design/b.md", v.doc(v.THREE))
    assert v.action(report, key) == "restated", report.records

    model.gone = {key}
    await asyncio.sleep(1.1)
    report = await v.mine(org, NS, "design/b.md", v.doc(v.FIVE))
    assert v.action(report, key) == "version", report.records
    recs = await v.records_of(org, NS, key)
    v2 = v.active(recs)
    assert recs[v1]["state"] == "superseded"
    edge = (await v.edges_of(org, NS, key))["design/b.md"]
    assert (list(edge["record_ids"]), edge["stance"]) == ([v2], "changes")

    await asyncio.sleep(1.1)
    report = await v.mine(org, NS, "design/b.md", v.doc(v.SEVEN))
    assert v.action(report, key) == "version", report.records
    recs = await v.records_of(org, NS, key)
    v3 = v.active(recs)
    assert (recs[v1]["state"], recs[v2]["state"]) == ("superseded", "tombstoned")
    edges = await v.edges_of(org, NS, key)
    assert (list(edges["design/b.md"]["record_ids"]), edges["design/b.md"]["stance"]) == (
        [v3],
        "changes",
    )
    assert list(edges["design/a.md"]["record_ids"]) == [v1]

    # Mined again, still stating its change: the change is what it stated, so nothing moves.
    model.gone = set()
    again = v.doc(v.SEVEN) + "Each retry waits twice as long as the one before.\n"
    report = await v.mine(org, NS, "design/b.md", again)
    assert v.action(report, key) == "restated", report.records
    assert await v.records_of(org, NS, key) == recs
    edge = (await v.edges_of(org, NS, key))["design/b.md"]
    assert (list(edge["record_ids"]), edge["stance"]) == ([v3], "changes")


async def test_a_version_with_no_said_time_stores_the_one_its_author_edge_holds(
    org: str,
) -> None:
    """Fails when the said time given a version mined before versions were kept is not
    stored on its record, where every reader orders it, or lands before the start of the
    version it superseded."""
    from server.memory.app import decision_current

    key = v.key()
    citation = f"knowledge:{NS}/design/first.md#{v.SECTION}"
    await lineage.record_as_extractor(org, NS, citation, v.SECTION, v.THREE)
    await asyncio.sleep(1.1)
    await lineage.record_as_extractor(org, NS, citation, v.SECTION, v.FIVE)
    recs = await v.records_of(org, NS, key)
    active = v.active(recs)
    (older,) = [rid for rid in recs if rid != active]
    # Written with no said time, as the extractor wrote a decision before versions were kept.
    assert {r["valid_at"] for r in recs.values()} == {None}

    said = await decision_current.stamp_said(org, NS, key, active, _days_ago(30))
    start = as_aware_utc(recs[older]["created_at"])
    assert said == start
    stamped = await v.records_of(org, NS, key)
    assert as_aware_utc(stamped[active]["valid_at"]) == start
    assert as_aware_utc(stamped[older]["valid_to"]) == start
    assert v.active(stamped) == active
    # Stored once: a second stamp finds a said time and writes nothing.
    assert await decision_current.stamp_said(org, NS, key, active, _days_ago(30)) is None


async def test_a_retired_version_between_two_leaves_no_gap(org: str, model: v.Model) -> None:
    """Fails when retiring a version held between two others leaves the earlier one
    closed at the retired one's start, or `memory.record.query` about a time inside the
    retired interval answers no record or the latest one."""
    key = v.key()
    t1, t2, t3 = _days_ago(3), _days_ago(2), _days_ago(1)
    citation = f"knowledge:{NS}/design/first.md#{v.SECTION}"
    seeded = await lineage.record_as_extractor(org, NS, citation, v.SECTION, v.THREE, valid_at=t1)
    assert seeded == key
    await lineage.record_mined(org, NS, key, NS, "design/first.md", v.SECTION, v.THREE)
    v1 = v.active(await v.records_of(org, NS, key))
    await v.mine(org, NS, "design/third.md", v.doc(v.SEVEN), at=t3)
    v3 = v.active(await v.records_of(org, NS, key))
    report = await v.mine(org, NS, "design/second.md", v.doc(v.FIVE), at=t2)
    assert v.action(report, key) == "history", report.records
    (v2,) = [rid for rid in await v.records_of(org, NS, key) if rid not in (v1, v3)]

    await _drop(org, model, "design/second.md")
    recs = await v.records_of(org, NS, key)
    assert recs[v2]["state"] == "tombstoned" and v.active(recs) == v3
    assert as_aware_utc(recs[v1]["valid_to"]) == as_aware_utc(t3)
    assert (await v.as_of(org, NS, key, t2 + timedelta(hours=12))).record_id == v1


async def test_a_pinned_version_its_source_dropped_stays_flagged(org: str, model: v.Model) -> None:
    """Fails when the current version a person pinned is retired once the document that
    alone stated it no longer does, or when the row is not tagged `source-changed`."""
    key = v.key()
    _v1, v2 = await _changed(org)
    await lineage.pin(org, NS, key)
    report = await _drop(org, model, "design/b.md")
    assert report.retired_sources == [key]
    assert v.active(await v.records_of(org, NS, key)) == v2
    assert SOURCE_CHANGED_TAG in (await v.head(org, NS, key)).tags
    assert list(await v.edges_of(org, NS, key)) == ["design/a.md"]


async def test_a_decision_only_its_source_states_goes_as_before(org: str, model: v.Model) -> None:
    """Fails when a decision one document alone stated is not deleted once it no longer
    states it, or when a pinned one is deleted rather than tagged `source-changed`."""
    key = v.key()
    await v.mine(org, NS, "design/m.md", v.doc(v.THREE))
    report = await _drop(org, model, "design/m.md")
    assert report.retired == [key] and report.retired_sources == []
    assert (await lineage.rows(org, NS))[key]["tombstoned_at"] is not None

    pinned = "pinned"
    await v.mine(org, pinned, "design/m.md", v.doc(v.THREE))
    await lineage.pin(org, pinned, key)
    report = await _drop(org, model, "design/m.md", pinned)
    assert report.retired == [] and key in report.flagged
    assert SOURCE_CHANGED_TAG in (await v.head(org, pinned, key)).tags


async def test_a_privacy_keep_empties_the_speaker(org: str) -> None:
    """Fails when a meeting decision's edge does not hold its speaker and said time, or
    when a keep under a privacy cause leaves the speaker on the edge."""
    from server.memory.domain.lineage import EXTRACTOR_AGENT
    from server.memory.store import decision_sources

    ns = "meetings"
    uri = await lineage.add_meeting(org, ns)
    (key,) = await lineage.mine(org, ns, uri)
    (edge,) = await lineage.edges(org, namespace=ns, memory_key=key)
    assert (edge["speaker"], edge["stance"]) == ("Ben", "states")
    assert as_aware_utc(edge["said_at"]) == lineage.MEETING_SAID_AT

    mkey = (ns, EXTRACTOR_AGENT, "-", "-", key)
    stored = (await decision_sources.edges_of_decisions(org, [mkey]))[mkey]
    assert await decision_sources.set_edge_state(
        stored, state="kept", cause="retention", scrub_text=True
    )
    (edge,) = await lineage.edges(org, namespace=ns, memory_key=key)
    assert (edge["state"], edge["speaker"], list(edge["speaker_keys"])) == ("kept", "", [])
    assert edge["quotes"] == "[]"
