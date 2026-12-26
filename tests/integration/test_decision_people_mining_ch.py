"""Who decided a mined decision, who carries it out and by when, on the real schema: a
meeting decision whose quotes say who decided and who committed to a date is stored with
that decision maker, owner and due date, each `stated`, each person with the person keys
of the meeting's participant the quote names and the decision's people tags; a decision
whose outcome its speaker only announced stores no decision maker and reads `""`, never
`self`, the speaker kept as its quote's and the sync worker as the row's actor; an issue
thread composed as a tracker's sync composes one, whose head names one assignee, gives
that person as owner with basis `field`, a lead a person has yet to confirm, keyed as the
thread's participant of that name when they wrote in it and by name alone when they did
not; and a namespace that stores its own decision categories has its conversations'
decisions take one of them.

The model proposes: each test's model is the fake model with the people the test gives
added to every decision it reads from a conversation (`_Proposing`), and the server checks
each quote, so a proposal its quote does not state is dropped. Every participant's email
is verified, so the conversation's writer keys each one (`discussion_writes.stamp`).

A defect these fail on: a quoted person dropped, stored with another basis, or without
the keys and tags of the participant the quote names; a due date read on another day; an
announcement stored as a decision; the mining agent stored or read as the decision maker;
an assignee lead stored as stated, unkeyed when the assignee wrote in the thread, or keyed
when they did not; a namespace's categories read from anywhere but its registry row.

Documents and mining run in-process; the categories are set over HTTP. Runs under both
authorities (the `integration-postgres` job names the file). Skips without LOOM_BASE_URL
and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date, timedelta
from typing import Any

import httpx
import pytest

from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.llm.client import LLMResult
from server.llm.fake import FakeLLMClient
from server.memory.api.models_decision import DecisionRow
from server.memory.domain.decision_extract import DISCUSSION_SYSTEM
from server.memory.domain.decision_people import People, PersonRef, read_people
from server.memory.domain.decision_schema import MAKER_TAG, OWNER_TAG
from server.memory.domain.lineage import EXTRACTOR_AGENT, quotes_from_json
from tests.integration import _lineage as lineage
from tests.integration import _speakers
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

# Said on a Tuesday: "Friday" is that week's.
FRIDAY = date(2026, 11, 6)
OWNER_QUOTE = "I will write the release notes by Friday"
DECIDED = (
    ("Ben", "I decided we ship the export on Friday."),
    ("Ana Ruiz", f"{OWNER_QUOTE}."),
)
# Dana says what ships and names no one who decided it.
ANNOUNCED = (
    ("Dana", "We ship the export on Friday."),
    ("Ana Ruiz", "The customer demo is on Monday."),
)
# Each person's verified email, by the name a meeting or a tracker shows.
EMAILS = {
    "Ben": "ben@example.com",
    "Ana Ruiz": "ana@example.com",
    "Dana Smith": "dana@example.com",
}
ISSUE_OUTCOME = "We retry the export three times with backoff."
ISSUE_BODY = f"{ISSUE_OUTCOME} A fourth failure pages the on-call."


class _Proposing:
    """The fake model, with `fields` set on each decision it reads from a conversation:
    what a model proposes, which the server checks."""

    provider = "fake"
    usage_reporter = ""

    def __init__(self, fields: dict[str, Any]) -> None:
        self.fake, self.fields = FakeLLMClient(), fields
        self.model = self.fake.model

    async def complete(self, system: str, user: str, **kw: Any) -> LLMResult:
        res = await self.fake.complete(system, user, **kw)
        if not system.startswith(DISCUSSION_SYSTEM[:60]):
            return res
        reply = json.loads(res.text)
        for decision in reply["decisions"]:
            decision.update(self.fields)
        return replace(res, text=json.dumps(reply))


@pytest.fixture
async def org(ch_client: Any, control_plane_url: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected and the fake model chosen on
    purpose (the extractor refuses one it fell back to). A running server is needed: its
    heartbeat says every live process keeps a decision's people
    (`decision_gates.people_ready`)."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("decision-people")


def _propose(monkeypatch: pytest.MonkeyPatch, **fields: Any) -> None:
    from server.llm import client

    model = _Proposing(fields)
    monkeypatch.setattr(client, "get_llm_client", lambda: model)


async def _decision(org: str, ns: str, key: str) -> DecisionRow:
    """The decision at `key` as a read serves it, its people fields as stored."""
    from server.memory.app.decision import decisions_at_keys

    await lineage.projected(org, ns)
    return (await decisions_at_keys(org, ns, [key]))[key].row


async def _head(org: str, ns: str, key: str) -> dict[str, Any]:
    """The actor and tags of the extractor's row at `key`, as ClickHouse holds them."""
    from server.core.ch import get_client

    await lineage.projected(org, ns)
    row = await get_client().query_one(
        """SELECT actor, tags FROM loom.memory FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND agent = {agent:String}
          AND user_id = '-' AND session_id = '-' AND memory_key = {key:String}
        LIMIT 1
        SETTINGS select_sequential_consistency = 1""",
        {"org": org, "ns": ns, "agent": EXTRACTOR_AGENT, "key": key},
    )
    assert row is not None, key
    return dict(row)


async def _people(org: str, ns: str, key: str) -> People:
    """The people of the active decision record at `key`, keys included, as stored."""
    from server.core.ch import get_client
    from server.memory.store import active_record

    rec = await active_record(org, ns, "decision", key, ch=get_client())
    assert rec is not None, key
    return read_people(json.loads(rec.record_json), writer_agent=EXTRACTOR_AGENT)


async def _participant_keys(org: str, ns: str, uri: str) -> dict[str, tuple[str, ...]]:
    """name -> the person keys of each participant of the turn map stored with `uri`."""
    from server.knowledge.app import discussion_reads
    from server.knowledge.store import documents

    doc = await documents.get_one(org, ns, uri)
    assert doc is not None, uri
    pair = (uri, doc.revision)
    turn_map = (await discussion_reads.turn_maps(org, ns, [pair]))[pair]
    return {p.name: p.person_keys for p in turn_map.participants}


def _verified(people: Sequence[Participant]) -> tuple[Participant, ...]:
    """`people`, each with their verified email (EMAILS)."""
    return tuple(replace(p, email=EMAILS[p.name], email_verified=True) for p in people)


async def _add_issue(org: str, ns: str, comments: Sequence[tuple[str, str]]) -> str:
    """Write an issue Ben opened and Dana Smith is assigned to, composed as a tracker's
    sync composes one (`compose_issue`, its `Assignee` head line the one a Linear issue
    carries), with `comments` (author, words) after its body; its address."""
    from server.knowledge.app import discussion_writes
    from server.knowledge.domain.discussion import DiscussionItem, ItemMeta
    from server.knowledge.domain.kinds.issues import (
        IgnoreLists,
        IssueComment,
        IssueRecord,
        compose_issue,
    )
    from server.memory.domain.provenance import pipeline_actor

    number = uuid.uuid4().int % 10**6
    uri = f"https://tracker.example.com/acme/export/issues/{number}"
    opened = _speakers.START
    record = IssueRecord(
        number=f"EXP-{number}",
        title="Export retries",
        url=uri,
        container_label="Team",
        container="Export",
        state="open",
        labels=(),
        author="Ben",
        author_id="user-ben",
        author_non_human=False,
        opened_at=opened,
        body=ISSUE_BODY,
        comments=tuple(
            IssueComment(
                author=who,
                author_id=f"user-{n}",
                non_human=False,
                created_at=opened + timedelta(hours=n),
                url=f"{uri}#comment-{n}",
                body=words,
                hidden=False,
            )
            for n, (who, words) in enumerate(comments, 1)
        ),
        extra_head=(("Assignee", "Dana Smith"),),
    )
    composed = compose_issue(record, IgnoreLists(), store_kind="linear")
    assert composed is not None
    turn_map = composed.turn_map(topic=record.title, item_time=opened)
    turn_map = replace(turn_map, participants=_verified(turn_map.participants))
    title = f"{record.number} {record.title}"
    f = {
        "id": f"issue-{number}",
        "name": title,
        "modifiedTime": opened.isoformat().replace("+00:00", "Z"),
    }
    meta = ItemMeta(f["id"], uri, "issue_thread", opened, title)
    item = DiscussionItem(
        meta, title, composed.text, turn_map, {"source_item_type": "issue_thread"}
    )
    src = _speakers.source(org, ns, "tracker", "linear")
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await discussion_writes.write_item(src, f, item, ingested_format="markdown")
    return uri


async def test_a_quoted_decision_maker_owner_and_due_date_are_stated(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when Ben's "I decided" or Ana's "I will ... by Friday" is not stored as
    `stated` with the person keys of the participant who said it and the decision's
    maker and owner tags, or the due date is not the Friday after the day Ana said it."""
    _propose(
        monkeypatch,
        decision_maker={"name": "Ben", "evidence": "I decided we ship the export on Friday"},
        owner={"name": "Ana Ruiz", "evidence": OWNER_QUOTE},
        due={"text": "Friday", "evidence": OWNER_QUOTE},
    )
    ns = "decided"
    listed = _verified(
        [Participant("Ben", "", "zoom-ben"), Participant("Ana Ruiz", "", "zoom-ana")]
    )
    uri = await lineage.add_meeting(org, ns, listed, said=DECIDED)
    (key,) = await lineage.mine(org, ns, uri)
    row = await _decision(org, ns, key)
    people = (row.decision_maker, row.decision_maker_basis, row.owner, row.owner_basis)
    assert people == ("Ben", "stated", "Ana Ruiz", "stated"), row
    assert (row.due, row.due_basis) == (FRIDAY, "stated"), row
    # No list stored: the decision takes the first of the defaults the fake model reads.
    assert row.category == "product", row
    keys = await _participant_keys(org, ns, uri)
    assert keys["Ben"] and keys["Ana Ruiz"], keys
    stored = await _people(org, ns, key)
    assert stored.decision_maker == PersonRef("Ben", keys["Ben"]), stored
    assert stored.owner == PersonRef("Ana Ruiz", keys["Ana Ruiz"]), stored
    tags = set((await _head(org, ns, key))["tags"])
    assert {f"{MAKER_TAG}{k}" for k in keys["Ben"]} <= tags, tags
    assert {f"{OWNER_TAG}{k}" for k in keys["Ana Ruiz"]} <= tags, tags


async def test_an_announced_decision_names_no_maker_and_never_the_miner(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when Dana, who only announced the outcome, is stored as its decision maker,
    or the decision reads the mining agent or `self` as its maker; Dana stays the
    speaker of its quote, and the sync worker its row's actor."""
    _propose(
        monkeypatch,
        decision_maker={"name": "Dana", "evidence": "We ship the export on Friday"},
    )
    ns = "announced"
    uri = await lineage.add_meeting(org, ns, said=ANNOUNCED)
    (key,) = await lineage.mine(org, ns, uri)
    row = await _decision(org, ns, key)
    assert (row.decision_maker, row.decision_maker_basis) == ("", None), row
    (edge,) = await lineage.edges(org, namespace=ns, memory_key=key)
    assert quotes_from_json(edge["quotes"])[0].speaker == "Dana", edge["quotes"]
    head = await _head(org, ns, key)
    assert head["actor"] == SYNC_WORKER_ACTOR
    assert not [t for t in head["tags"] if t.startswith(MAKER_TAG)], head["tags"]


async def test_an_issue_assignee_is_an_owner_lead(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the one assignee an issue thread's head names is not its decision's
    owner, is stored as anything but a `field` lead, or is not keyed, with the decision's
    owner tags, as the thread's participant of that name when the assignee wrote in the
    thread; or is keyed at all when they did not."""
    _propose(
        monkeypatch,
        outcome="retry the export three times with backoff",
        evidence=[ISSUE_OUTCOME],
        reasons=[],
    )
    for ns, commenter in (("issues", "Dana Smith"), ("issues-quiet", "Ana Ruiz")):
        uri = await _add_issue(org, ns, [(commenter, "Three retries is right for now.")])
        (key,) = await lineage.mine(org, ns, uri)
        row = await _decision(org, ns, key)
        assert (row.owner, row.owner_basis) == ("Dana Smith", "field"), row
        assert (row.decision_maker, row.due) == ("", None), row
        keys = (await _participant_keys(org, ns, uri)).get("Dana Smith", ())
        assert bool(keys) is (commenter == "Dana Smith"), keys
        assert (await _people(org, ns, key)).owner == PersonRef("Dana Smith", keys)
        tags = (await _head(org, ns, key))["tags"]
        owned = {t for t in tags if t.startswith(OWNER_TAG)}
        assert owned == {f"{OWNER_TAG}{k}" for k in keys}, tags


async def test_a_namespace_s_categories_are_the_ones_its_decisions_take(
    org: str,
    monkeypatch: pytest.MonkeyPatch,
    control_plane_url: str,
    mint_test_token: Callable[..., str],
) -> None:
    """Fails when a decision mined from a conversation of a namespace that stores its own
    categories takes one of the defaults, or one not on its list."""
    _propose(monkeypatch)
    ns = "billing-team"
    admin = mint_test_token(
        org=org,
        namespaces=[ns],
        roles=["admin"],
        subject="lead@example.com",
        is_service_account=False,
    )
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {admin}"}, timeout=90
    ) as client:
        r = await client.post(
            "/v1/namespace.register",
            json={
                "org": org,
                "namespace": ns,
                "owner_email": "ada@example.com",
                "decision_categories": ["billing", "hiring"],
            },
        )
    assert r.status_code == 200, f"{r.status_code} {r.text[:500]}"
    uri = await lineage.add_meeting(org, ns)
    (key,) = await lineage.mine(org, ns, uri)
    assert (await _decision(org, ns, key)).category == "billing"
