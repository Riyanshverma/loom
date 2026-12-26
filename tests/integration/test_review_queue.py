"""decision.review_queue on the real schema: the meeting and Slack decisions of a namespace
that wait for a person, newest meeting first, counted, paged, filtered by participant,
evidence request, item, key and window; and with `marked_wrong` the decisions whose mark
stands, newest mark first.

A defect these fail on: a confirmed decision still listed, a decision listed twice or
skipped across pages, a decision mined from two meetings counted twice, a count that
differs from what the pages hold, a decision older than the window listed without
`window_days: 0` or not counted in `older_total` (by its meeting's time, or by its own
when its edge has none), a participant's item not counted as theirs, a steward's
evidence request not filtered, a decision a person attested before review records still
listed, a decision pending a privacy purge offered for review, a mark made through
decision.review missing from the marked list or still listed once withdrawn, or another
meeting's text in a row.

The meetings are written and mined in-process; the queue reads and the reviews go to the
server. Runs under both authorities (the `integration-postgres` job names the file), with
one case of the Postgres authority's own. Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any

import httpx
import pytest

from server.core.datetimes import utc_now
from server.knowledge.domain.discussion import Participant
from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration import _lineage as lineage
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ANA = "ana@acme.com"
CY = "cy@acme.com"
LEAD = "lead@acme.com"
QUEUE = "decision.review_queue"
SECTION = "(untitled)"


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected and the fake model chosen on
    purpose (the extractor refuses one it fell back to)."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("review-queue")


class _People:
    """Calls over HTTP as a person with `as_role` on the namespace."""

    def __init__(self, url: str, org: str, ns: str, mint: Callable[..., str]) -> None:
        self.url, self.org, self.ns, self.mint = url, org, ns, mint

    async def post(
        self, who: str, op: str, *, as_role: str = "viewer", **body: Any
    ) -> httpx.Response:
        token = self.mint(
            org=self.org,
            namespaces=[self.ns],
            roles=[as_role],
            subject=who,
            is_service_account=False,
        )
        async with httpx.AsyncClient(
            base_url=self.url, headers={"Authorization": f"Bearer {token}"}, timeout=120
        ) as client:
            return await client.post(
                f"/v1/{op}", json={"org": self.org, "namespace": self.ns, **body}
            )

    async def call(self, who: str, op: str, **body: Any) -> dict[str, Any]:
        r = await self.post(who, op, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
        out: dict[str, Any] = r.json()
        return out

    async def review(self, who: str, memory_id: str, action: str, **body: Any) -> None:
        """decision.review as a writer of the namespace."""
        await self.call(
            who, "decision.review", as_role="writer", memory_id=memory_id, action=action, **body
        )

    async def waiting_sha(self, memory_id: str) -> str:
        """The content hash the waiting list serves for the decision, which a review names."""
        rows = (await self.call(CY, QUEUE, window_days=0))["rows"]
        return str(next(r["content_sha256"] for r in rows if r["memory_id"] == memory_id))


async def _meeting(
    org: str,
    ns: str,
    title: str,
    days_ago: float,
    *participants: Participant,
    mined: bool = False,
    uploader: str = "",
    timed_edge: bool = True,
) -> tuple[str, str, str]:
    """A meeting held `days_ago` and its decision: its uri, the decision's key and memory
    id. `mined`: by the extractor; else recorded with its edge as a mining pass writes
    them, a scenario of its own per meeting, the edge naming `uploader` as the
    document's. Without `timed_edge` the decision takes effect when the meeting was held
    and its edge holds no item time, as the edge backfill wrote edges before item times
    were kept."""
    uri = await _held(org, ns, title, days_ago, *participants)
    if mined:
        (record,) = (await lineage.extract(org, ns, uri)).records
        key = record.memory_key
    else:
        start = None if timed_edge else utc_now() - timedelta(days=days_ago)
        key = await lineage.record_as_extractor(
            org,
            ns,
            f"knowledge:{ns}/{uri}#{SECTION}",
            f"export ship date in {title}",
            lineage.MEETING_OUTCOME,
            valid_at=start,
        )
        await _edge_from(org, ns, key, uri, uploader=uploader, timed=timed_edge)
    return uri, key, str((await lineage.rows(org, ns))[key]["memory_id"])


async def _held(org: str, ns: str, title: str, days_ago: float, *people: Participant) -> str:
    """The transcript of a meeting held `days_ago`; its uri."""
    start = utc_now().replace(microsecond=0) - timedelta(days=days_ago)
    return await lineage.add_meeting(org, ns, people, start=start, title=title)


async def _edge_from(
    org: str, ns: str, key: str, uri: str, *, uploader: str = "", timed: bool = True
) -> None:
    """The live edge of the extractor's row of `key` mined from the meeting `uri`, the
    outcome quote located in Ben's turn; without `timed`, holding no item time."""
    from server.knowledge.domain.sources import json_object
    from server.knowledge.store import documents

    (doc,) = await documents.get_many_by_uris(org, ns, [uri])
    at = doc.content.index(lineage.MEETING_OUTCOME)
    quote = replace(
        lineage.MEETING_QUOTE, char_start=at, char_end=at + len(lineage.MEETING_OUTCOME)
    )
    stored = doc.metadata if isinstance(doc.metadata, dict) else json_object(doc.metadata or "")
    metadata = {**stored, "_tags": doc.tags or [], "_user_id": uploader}
    if not timed:
        metadata.pop("source_created_at", None)
        metadata.pop("source_modified_at", None)
    await lineage.record_mined(org, ns, key, ns, uri, SECTION, quote, metadata)


async def _attest_as_an_older_build(org: str, ns: str, key: str, actor: str) -> None:
    """The extractor's row of `key` attested by `actor` at its content with no review
    record, as memory.verify left a row before review records were kept."""
    from server.core.ch import get_client

    await get_client().execute(
        """INSERT INTO loom.memory
        SELECT * REPLACE (version + 1 AS version, {actor:String} AS verified_by,
                          toString(content_sha256) AS verified_sha256, now() AS verified_at)
        FROM loom.memory FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND agent = {agent:String}
          AND user_id = '-' AND session_id = '-' AND memory_key = {key:String}""",
        {"org": org, "ns": ns, "agent": EXTRACTOR_AGENT, "key": key, "actor": actor},
    )


async def test_waiting_decisions_list_newest_first_with_counts_pages_and_actions(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when the rows are not newest meeting first, when the counts or the
    participant count are off, when `participant_mine` keeps another item, when paging
    one row a page skips or repeats one, when a participant is not offered confirm, or
    when a confirmed decision is still listed."""
    ns = "planning"
    ana = Participant("Ana Ruiz", ANA, "zoom-user-1")
    _, older_key, older_id = await _meeting(org, ns, "Weekly planning", 3, ana)
    newer_uri, newer_key, newer_id = await _meeting(org, ns, "Design sync", 1, mined=True)
    people = _People(control_plane_url, org, ns, mint_test_token)

    page = await people.call(ANA, QUEUE)
    assert [r["memory_key"] for r in page["rows"]] == [newer_key, older_key], page
    assert (page["total"], page["participant_items"], page["older_total"]) == (2, 1, 0)
    assert page["next_cursor"] == ""
    newer, older = page["rows"]
    assert (newer["origin"], newer["item"]["source_uri"]) == ("meeting", newer_uri)
    assert newer["item"]["title"] == "Design sync" and newer["item"]["link"]
    assert newer["confirmation"]["state"] == "unconfirmed"
    assert newer["quote"]["speaker"] == "Ben" and newer["quote"]["turn_before"] == ""
    assert newer["quote"]["turn_after"] == "Ana Ruiz: The customer demo is on Monday."
    assert newer["review_refusals"] == {
        "confirm": "no_participant_emails",
        "correct": "writer_required",
        "reject": "writer_required",
    }
    assert (older["review_actions"], older["caller_participant"]) == (["confirm"], True)
    assert ANA not in str(page)  # the attendee list decides, and is never served

    mine = await people.call(ANA, QUEUE, participant_mine=True)
    assert [r["memory_id"] for r in mine["rows"]] == [older_id], mine
    assert (mine["total"], mine["participant_items"]) == (1, 1)

    first = await people.call(ANA, QUEUE, limit=1)
    assert [r["memory_id"] for r in first["rows"]] == [newer_id] and first["next_cursor"]
    second = await people.call(ANA, QUEUE, limit=1, cursor=first["next_cursor"])
    assert [r["memory_id"] for r in second["rows"]] == [older_id], second
    assert second["next_cursor"] == ""
    changed = await people.post(ANA, QUEUE, limit=1, cursor=first["next_cursor"], origin="chat")
    assert changed.status_code == 422, changed.text
    assert changed.json()["detail"]["code"] == "CURSOR_FILTERS_CHANGED"

    await people.call(
        ANA,
        "decision.review",
        memory_id=older_id,
        action="confirm",
        if_match_sha256=older["content_sha256"],
    )
    after = await people.call(ANA, QUEUE)
    assert [r["memory_id"] for r in after["rows"]] == [newer_id], after


async def test_the_window_hides_older_meetings_and_counts_them(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a meeting older than the window is listed by default, when the empty
    page does not count it in `older_total`, or when `window_days: 0`, its key or its
    meeting's uri does not list it."""
    ns = "retro"
    uri, key, memory_id = await _meeting(org, ns, "Quarterly retro", 90)
    people = _People(control_plane_url, org, ns, mint_test_token)

    page = await people.call(CY, QUEUE)
    assert (page["rows"], page["total"], page["older_total"]) == ([], 0, 1), page
    every = await people.call(CY, QUEUE, window_days=0)
    assert [r["memory_id"] for r in every["rows"]] == [memory_id], every
    assert every["older_total"] == 0
    one = await people.call(CY, QUEUE, memory_key=key, window_days=0)
    assert [r["memory_id"] for r in one["rows"]] == [memory_id], one
    by_item = await people.call(CY, QUEUE, source_uri=uri, window_days=0)
    assert [r["memory_id"] for r in by_item["rows"]] == [memory_id], by_item
    other_item = await people.call(CY, QUEUE, source_uri=f"{uri}-other", window_days=0)
    assert other_item["rows"] == [] and other_item["total"] == 0


async def test_a_decision_pending_its_privacy_purge_is_not_offered(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a decision whose live edge the user scrub stamped `erasure` (its purge
    pending) is still listed or counted."""
    from server.erasure.store import steps_lineage

    ns = "privacy"
    uri, _key, kept_id = await _meeting(org, ns, "Hiring sync", 2)
    await _meeting(org, ns, "Vendor call", 1, uploader="u-erased")
    assert await steps_lineage.scrub_user_edges(org, "u-erased") == 1
    people = _People(control_plane_url, org, ns, mint_test_token)

    page = await people.call(CY, QUEUE)
    assert [r["memory_id"] for r in page["rows"]] == [kept_id], page
    assert page["total"] == 1 and uri == page["rows"][0]["item"]["source_uri"]


async def test_two_live_edges_of_one_key_list_it_once(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a decision mined from two meetings is listed or counted twice, when it
    is not dated by its newer meeting, or when paging one row a page repeats or skips a
    row next to it."""
    ns = "standup"
    _, other_key, other_id = await _meeting(org, ns, "Ops review", 2)
    _, key, memory_id = await _meeting(org, ns, "Monday standup", 5)
    newer_uri = await _held(org, ns, "Friday standup", 1)
    await _edge_from(org, ns, key, newer_uri)
    live = [e for e in await lineage.edges(org, memory_key=key) if e["state"] == "live"]
    assert len(live) == 2, live
    people = _People(control_plane_url, org, ns, mint_test_token)

    page = await people.call(CY, QUEUE)
    assert [r["memory_key"] for r in page["rows"]] == [key, other_key], page
    assert page["total"] == 2 and page["rows"][0]["item"]["source_uri"] == newer_uri
    seen: list[str] = []
    cursor = ""
    while True:
        one = await people.call(CY, QUEUE, limit=1, cursor=cursor)
        seen += [r["memory_id"] for r in one["rows"]]
        assert one["total"] == 2 or not one["rows"], one
        if not (cursor := one["next_cursor"]):
            break
    assert seen == [memory_id, other_id]


async def test_an_edge_without_an_item_time_is_dated_by_its_decision(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a decision whose edge the backfill wrote with no item time is listed in
    the default window although it took effect 90 days ago, is not counted in
    `older_total`, or is not listed with `window_days: 0`."""
    ns = "backfilled"
    _, key, memory_id = await _meeting(org, ns, "Budget review", 90, timed_edge=False)
    (edge,) = await lineage.edges(org, memory_key=key)
    assert edge["item_time"] is None, edge
    people = _People(control_plane_url, org, ns, mint_test_token)

    page = await people.call(CY, QUEUE)
    assert (page["rows"], page["total"], page["older_total"]) == ([], 0, 1), page
    every = await people.call(CY, QUEUE, window_days=0)
    assert [r["memory_id"] for r in every["rows"]] == [memory_id], every


async def test_a_stewards_evidence_request_is_filtered(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a decision whose steward asked for evidence through stewardship.review
    is not served with `needs_evidence`, is not the one `needs_evidence: true` keeps, or
    is not the one `needs_evidence: false` leaves out."""
    ns = "stewarded"
    _, asked_key, asked_id = await _meeting(org, ns, "Security review", 2)
    _, _, other_id = await _meeting(org, ns, "Hiring sync", 1)
    people = _People(control_plane_url, org, ns, mint_test_token)
    await people.call(LEAD, "namespace.register", as_role="admin", owner_email=LEAD)
    await people.call(LEAD, "grants.create", as_role="admin", subject=CY, role="writer")
    target = {"target_kind": "memory", "target_key": asked_key, "agent": EXTRACTOR_AGENT}
    await people.call(
        LEAD, "stewardship.assign", as_role="admin", **target, steward=CY, review_every_days=90
    )
    sha = await people.waiting_sha(asked_id)
    await people.call(
        CY,
        "stewardship.review",
        as_role="writer",
        **target,
        result="needs_evidence",
        if_match_sha256=sha,
    )

    page = await people.call(CY, QUEUE)
    flags = {r["memory_id"]: r["confirmation"]["needs_evidence"] for r in page["rows"]}
    assert flags == {asked_id: True, other_id: False}, page
    asked = await people.call(CY, QUEUE, needs_evidence=True)
    assert [r["memory_id"] for r in asked["rows"]] == [asked_id] and asked["total"] == 1
    rest = await people.call(CY, QUEUE, needs_evidence=False)
    assert [r["memory_id"] for r in rest["rows"]] == [other_id], rest


async def test_a_decision_attested_before_review_records_is_not_listed(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a decision a person attested through memory.verify before review records
    were kept, which has none, is listed or counted as waiting."""
    ns = "attested"
    _, key, _ = await _meeting(org, ns, "Roadmap review", 2)
    _, _, waiting_id = await _meeting(org, ns, "Support sync", 1)
    await _attest_as_an_older_build(org, ns, key, f"human:{CY}")
    people = _People(control_plane_url, org, ns, mint_test_token)

    page = await people.call(CY, QUEUE, window_days=0)
    assert [r["memory_id"] for r in page["rows"]] == [waiting_id], page
    assert page["total"] == 1


async def test_marked_wrong_lists_standing_marks_newest_first(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a decision marked through decision.review is in the waiting list, when
    the marked_wrong view is not newest mark first, misses who marked it or a recorded
    decision an admin marked, when a withdrawn mark is still listed or its decision not
    back in the waiting list, or when a waiting-only filter is accepted with it."""
    ns = "marks"
    _, _, first_id = await _meeting(org, ns, "Pricing review", 2)
    _, _, second_id = await _meeting(org, ns, "Launch review", 1)
    people = _People(control_plane_url, org, ns, mint_test_token)
    first_sha, second_sha = [await people.waiting_sha(m) for m in (first_id, second_id)]
    await people.review(CY, first_id, "reject", if_match_sha256=first_sha, reason="never decided")
    await people.review(CY, second_id, "reject", if_match_sha256=second_sha)
    written = await people.call(
        LEAD,
        "decision.record",
        as_role="writer",
        agent="planner",
        category="deploy",
        scenario="which runner image the deploy job uses",
        outcome="float on the latest tag",
        reasoning="Nobody pins images.",
    )
    recorded = await people.call(
        LEAD, "memory.get", agent="planner", memory_key=written["memory_key"]
    )
    # The writer of a recorded decision stands behind it: marking it wrong takes an admin.
    await people.call(
        LEAD,
        "decision.review",
        as_role="admin",
        memory_id=recorded["memory_id"],
        action="reject",
        if_match_sha256=recorded["content_sha256"],
    )
    await lineage.projected(org, ns)  # S-Q1 reads ClickHouse's copy of the statuses

    waiting = await people.call(ANA, QUEUE)
    assert waiting["rows"] == [] and waiting["total"] == 0, waiting
    marked = await people.call(ANA, QUEUE, marked_wrong=True)
    order = [recorded["memory_id"], second_id, first_id]
    assert [r["memory_id"] for r in marked["rows"]] == order, marked
    assert marked["total"] == 3
    newest, second, _ = marked["rows"]
    assert (newest["origin"], newest["item"]["source_uri"], newest["quote"]) == (
        "recorded",
        "",
        None,
    )
    assert newest["confirmation"]["marked_wrong"]["actor"] == f"human:{LEAD}"
    assert second["confirmation"]["marked_wrong"]["actor"] == f"human:{CY}"
    assert second["origin"] == "meeting"
    assert "never decided" not in str(marked)  # a reject's reason is served by show only
    chats = await people.call(ANA, QUEUE, marked_wrong=True, origin="chat")
    assert chats["rows"] == []

    await people.review(CY, first_id, "withdraw")
    await lineage.projected(org, ns)
    after = await people.call(ANA, QUEUE, marked_wrong=True)
    assert [r["memory_id"] for r in after["rows"]] == order[:2], after
    reopened = await people.call(ANA, QUEUE)
    assert [r["memory_id"] for r in reopened["rows"]] == [first_id], reopened

    refused = await people.post(ANA, QUEUE, marked_wrong=True, participant_mine=True)
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("VALIDATION_FAILED", "filters"), detail


async def test_postgres_heads_decide_both_views_over_a_stale_mirror(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Under the Postgres authority: fails when the waiting list serves a decision whose
    Postgres head a person marked wrong while ClickHouse still holds it active with a live
    edge, or when the marked_wrong view leaves it out."""
    from server.core import pg

    if not pg.enabled():
        pytest.skip("the Postgres authority's heads")
    ns = "pg-heads"
    _, key, memory_id = await _meeting(org, ns, "Pricing review", 1)
    people = _People(control_plane_url, org, ns, mint_test_token)
    sha = await people.waiting_sha(memory_id)
    await people.review(CY, memory_id, "reject", if_match_sha256=sha)
    await lineage.projected(org, ns)
    await _as_a_stale_mirror(org, ns, key)

    waiting = await people.call(CY, QUEUE)
    assert waiting["rows"] == [], waiting
    marked = await people.call(CY, QUEUE, marked_wrong=True)
    assert [r["memory_id"] for r in marked["rows"]] == [memory_id], marked


async def _as_a_stale_mirror(org: str, ns: str, key: str) -> None:
    """ClickHouse's copy of the extractor's row of `key` active again and its edge live,
    as a mirror behind the Postgres head holds them."""
    from server.core.ch import get_client

    where = """WHERE org = {org:String} AND namespace = {ns:String} AND agent = {agent:String}
          AND user_id = '-' AND session_id = '-' AND memory_key = {key:String}"""
    params = {"org": org, "ns": ns, "agent": EXTRACTOR_AGENT, "key": key}
    await get_client().execute(
        f"""INSERT INTO loom.memory
        SELECT * REPLACE (version + 1 AS version, 'active' AS status)
        FROM loom.memory FINAL {where}""",
        params,
    )
    await get_client().execute(
        f"""INSERT INTO loom.decision_sources
        SELECT * REPLACE (version + 1 AS version, 'live' AS state, '' AS cause)
        FROM loom.decision_sources FINAL {where}""",
        params,
    )
