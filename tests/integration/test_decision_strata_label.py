"""knowledge.suites.decision_label on the real schema: two writers of a namespace claim the
sampled meetings of its open task and label them, agree on one and disagree on the other,
which a third writer then adjudicates, and the task's progress counts it; three claims
racing for the last seat seat two; a writer labels only what they claimed and reaches no
suite operation an admin holds; a mirrored copy is claimed only by a writer its access
list names, and lost with the claim on its set once the list drops them; two writers
holding a linked set point its items at each other in any order and agree, with three
same-decision item pairs; a document that changes is pinned again by another writer's
read, refuses a label read at its old revision, then drifts once labelled; a sampled
decision seats one reviewer and reads reviewed once a person confirms it; a label
carrying words, a service account and a call with no open task are refused, and a writer
who never names a task finds the one an admin draws until it closes; a writer of another
namespace is refused as for a namespace that holds nothing; and a privacy removal of a
labelled document takes its claim and label rows with it.

Documents, decisions, the removal and the items a draw takes from a mirror, a link or
the miner run in-process; the op goes to the server. Skips without LOOM_BASE_URL and
LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration import _lineage as lineage
from tests.integration.test_decision_strata_draw import RULE, _namespace, _person
from tests.integration.test_decision_strata_draw import client as client  # the fixture
from tests.integration.test_decision_strata_draw import org as org  # the fixture

pytestmark = pytest.mark.asyncio

OP = "/v1/knowledge.suites.decision_label"
SAMPLE = "/v1/knowledge.suites.decision_sample"
MEETINGS = {**RULE, "origins": ["meeting"]}  # every meeting of the namespace, one set each
# A meeting's first turn is Ben's outcome, its second Ana's reply.
OUTCOME = [{"ref": "d1", "support": [{"turn": 1}], "owner": {"turn": 1}}]
SAME_OUTCOME = [
    {"ref": "ship", "support": [{"turn": 1, "start": 5, "end": 12}], "owner": {"turn": 1}}
]
REPLY = [{"ref": "d1", "support": [{"turn": 2}]}]
SHA = "0" * 64
# Every other suite operation, with a body its input takes: each holds the admin role.
ADMIN_SUITE_OPS: dict[str, dict[str, Any]] = {
    "knowledge.suites.publish": {
        "suite": "labels",
        "expected_revision": 0,
        "memory_keys": ["policy"],
        "memory_key_prefixes": [],
        "cases": [],
    },
    "knowledge.suites.get": {"suite": "labels"},
    "knowledge.suites.list": {},
    "knowledge.suites.dismiss_drafts": {"suite": "labels", "case_ids": ["draft-0123456789ab"]},
    "knowledge.suites.submit_results": {
        "suite": "labels",
        "revision": 1,
        "memory_key": "policy",
        "content_sha256": SHA,
        "outcomes": [{"case_id": "c1", "candidate": "pass"}],
        "config": {"model": "scripted"},
    },
    "knowledge.suites.results": {"memory_key": "policy", "content_sha256": SHA},
    "knowledge.suites.decision_sample": {"action": "get"},
}


async def _post(
    client: httpx.AsyncClient, op: str, token: str, org: str, namespace: str, **body: Any
) -> httpx.Response:
    return await client.post(
        op,
        json={"org": org, "namespace": namespace, **body},
        headers={"Authorization": f"Bearer {token}"},
    )


async def _ok(
    client: httpx.AsyncClient, token: str, org: str, namespace: str, **body: Any
) -> dict[str, Any]:
    r = await _post(client, OP, token, org, namespace, **body)
    assert r.status_code == 200, r.text[:600]
    out: dict[str, Any] = r.json()
    return out


async def _drawn(
    client: httpx.AsyncClient, mint: Callable[..., str], org: str, meetings: int
) -> tuple[str, str]:
    """A namespace of `meetings` meetings with an open task holding each; its name and
    its admin's token."""
    ns, _ = await _namespace(org, meetings=meetings, threads=0)
    admin = _person(mint, org, ns)
    r = await _post(client, SAMPLE, admin, org, ns, action="draw", rule=MEETINGS)
    assert r.status_code == 200, r.text[:600]
    return ns, admin


async def _rows(org: str, namespace: str) -> list[dict[str, Any]]:
    from server.core.ch import get_client

    got = await get_client().query_all(
        """SELECT row_kind, item_id, labeller, state, body, source_uri, revision, set_id,
            expires_at
        FROM loom.decision_strata FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND row_kind != 'task'
        ORDER BY row_kind, item_id, labeller""",
        {"org": org, "ns": namespace},
    )
    return [dict(r) for r in got]


def _states(out: dict[str, Any]) -> dict[str, str]:
    return {i["item_id"]: i["state"] for i in out["items"]}


def _read_at(out: dict[str, Any], *items: str) -> dict[str, int]:
    """The revision each of `items` was read at, as an answer listed it: what a label
    sends in `revisions`."""
    revision = {i["item_id"]: i["revision"] for i in out["items"]}
    return {item: revision[item] for item in items}


def _reason(r: httpx.Response) -> tuple[int, str]:
    return r.status_code, str(r.json()["detail"].get("reason") or "")


def _writer(mint: Callable[..., str], org: str, namespace: str, subject: str) -> str:
    return mint(
        org=org,
        namespaces=[namespace],
        roles=["writer"],
        subject=subject,
        is_service_account=False,
    )


async def _add_item(
    org: str,
    namespace: str,
    task_id: str,
    *,
    item_namespace: str,
    source_uri: str,
    key: str = "",
    **columns: Any,
) -> str:
    """An item of the task as its draw writes one, at the live revision of its address:
    the task's first item row with the address and `columns`; its id."""
    from server.knowledge.app.decision_strata import live_heads
    from server.knowledge.domain.decision_strata import sampled_id
    from server.knowledge.store import decision_strata as store

    (template,) = await store.items_page(org, namespace, task_id, after="", limit=1)
    heads = await live_heads(org, [(item_namespace, source_uri)])
    kind = str(columns.get("item_kind", template["item_kind"]))
    item_id = sampled_id(task_id, kind, item_namespace, key or source_uri)
    row = template | {
        "org": org,
        "namespace": namespace,
        "item_id": item_id,
        "set_id": item_id,
        "item_namespace": item_namespace,
        "source_uri": source_uri,
        "revision": heads[(item_namespace, source_uri)].revision,
        **columns,
    }
    await store.insert_rows([row])
    return item_id


async def test_two_writers_agree_and_a_third_adjudicates_their_disagreement(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a set seats a third without a disagreement or none with one, when two
    labels of the same decision do not agree or two of different ones do, when a
    labeller sees the other's label, when a stale version overwrites a label, when a
    labeller rewrites theirs once the other's is in, when the task's progress misses a
    label, or when a label row holds an item's words."""
    ns, admin = await _drawn(client, mint_test_token, org, meetings=2)
    ana, bo, cy = (_person(mint_test_token, org, ns, role="writer") for _ in range(3))

    claimed = await _ok(client, ana, org, ns, action="claim")
    assert len(claimed["items"]) == 2 and not claimed["none_left"]
    assert {(i["state"], i["turns"], i["access"]) for i in claimed["items"]} == {
        ("claimed", 2, "namespace")
    }
    first, second = sorted(_states(claimed))
    assert set(_states(await _ok(client, bo, org, ns, action="claim"))) == {first, second}
    nothing = await _ok(client, cy, org, ns, action="claim")
    assert (nothing["items"], nothing["none_left"]) == ([], True)

    async def label(token: str, item: str, decisions: Any, **body: Any) -> dict[str, Any]:
        read = _read_at(claimed, item)
        return await _ok(
            client, token, org, ns, item_id=item, decisions=decisions, revisions=read, **body
        )

    out = await label(ana, first, OUTCOME, action="label")
    (item,) = out["items"]
    assert (item["state"], item["label_version"], item["other_labels"]) == ("labelled", 1, [])
    stale = await _post(
        client,
        OP,
        ana,
        org,
        ns,
        action="label",
        item_id=first,
        decisions=REPLY,
        revisions=_read_at(claimed, first),
    )
    assert stale.status_code == 409, stale.text[:400]
    assert (stale.json()["detail"]["reason"], stale.json()["detail"]["label_version"]) == (
        "stale",
        1,
    )
    out = await label(bo, first, SAME_OUTCOME, action="label")
    assert (out["items"][0]["state"], out["items"][0]["label"][0]["ref"]) == ("agreed", "ship")
    await label(ana, second, OUTCOME, action="label")
    await label(bo, second, REPLY, action="label")
    listed = await _ok(client, ana, org, ns, action="list")
    assert _states(listed) == {first: "agreed", second: "needs_adjudication"}
    rewrite = await _post(
        client,
        OP,
        ana,
        org,
        ns,
        action="label",
        item_id=second,
        decisions=REPLY,
        revisions=_read_at(claimed, second),
        if_version=1,
    )
    assert _reason(rewrite) == (409, "both_labelled"), rewrite.text[:400]

    third = await _ok(client, cy, org, ns, action="claim")
    assert _states(third) == {second: "needs_adjudication"}
    (seen,) = (await _ok(client, cy, org, ns, action="get", item_id=second))["items"]
    assert [labels[0]["support"] for labels in seen["other_labels"]] == [
        [{"turn": 1, "start": -1, "end": -1}],
        [{"turn": 2, "start": -1, "end": -1}],
    ]
    done = await label(cy, second, REPLY, action="adjudicate")
    assert (done["items"][0]["state"], done["items"][0]["label_version"]) == ("adjudicated", 1)

    progress = await _post(client, SAMPLE, admin, org, ns, action="get")
    meeting = progress.json()["origins"]["meeting"]
    assert (meeting["claimed"], meeting["labelled_twice"], meeting["adjudicated"]) == (2, 2, 1)
    rows = await _rows(org, ns)
    labels = [r for r in rows if r["row_kind"] in ("label", "adjudication")]
    assert len(labels) == 5
    for r in labels:
        assert set(json.loads(r["body"])) == {"version", "decisions"}
        assert "export" not in r["body"] and "Friday" not in r["body"]


async def test_three_claims_for_the_last_seat_seat_two(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a claim does not read the set's claims again after writing its own, so
    that three writers racing for a two-seat set all hold it."""
    ns, _ = await _drawn(client, mint_test_token, org, meetings=1)
    tokens = [_person(mint_test_token, org, ns, role="writer") for _ in range(3)]
    outs = await asyncio.gather(*(_ok(client, t, org, ns, action="claim") for t in tokens))
    assert sorted(len(o["items"]) for o in outs) == [0, 1, 1]
    held = [r for r in await _rows(org, ns) if r["row_kind"] == "claim" and r["state"] == "held"]
    assert len({r["labeller"] for r in held}) == 2


async def test_a_writer_labels_what_they_claimed_and_reaches_no_admin_suite_operation(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a writer labels an item they hold no claim on, or reaches a suite
    operation that holds the admin role."""
    ns, admin = await _drawn(client, mint_test_token, org, meetings=2)
    drawn = await _post(client, SAMPLE, admin, org, ns, action="get", include_items=True)
    items = {i["item_id"] for i in drawn.json()["items"]}
    writer = _person(mint_test_token, org, ns, role="writer")
    (claimed,) = (await _ok(client, writer, org, ns, action="claim", count=1))["items"]
    (other,) = items - {claimed["item_id"]}
    out = await _ok(
        client,
        writer,
        org,
        ns,
        action="label",
        item_id=claimed["item_id"],
        decisions=OUTCOME,
        revisions={claimed["item_id"]: claimed["revision"]},
    )
    assert out["items"][0]["state"] == "labelled"
    r = await _post(client, OP, writer, org, ns, action="label", item_id=other, decisions=OUTCOME)
    assert _reason(r) == (403, "not_assigned"), r.text[:400]
    for op, body in ADMIN_SUITE_OPS.items():
        r = await _post(client, f"/v1/{op}", writer, org, ns, **body)
        assert r.status_code == 403, (op, r.text[:400])


async def test_a_mirrored_copy_is_claimed_only_by_a_writer_its_list_names(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """Fails when a writer whose own read lacks a mirrored copy claims it, reads it, labels
    it or is told it exists other than as an item they hold no claim on; when an admin off
    its list is shown it; or when a writer the list drops keeps the claim on its set."""
    from server.knowledge.domain.access_list import AccessList
    from tests.integration import _mirrored_copy
    from tests.integration._resources import seed_namespaces

    ns, admin = await _drawn(client, mint_test_token, org, meetings=1)
    listed, unlisted = (f"labeller-{uuid.uuid4().hex[:6]}@example.com" for _ in range(2))
    # The verified addresses an access list's addresses are matched on.
    seed_namespaces(
        ch_client,
        [
            {
                "org": org,
                "namespace": f"home-{uuid.uuid4().hex[:6]}",
                "owner_email": who,
                "contact_email": who,
                "active": 1,
            }
            for who in (listed, unlisted)
        ],
    )
    copy = await _mirrored_copy.install(
        org, ns, "Ana: we ship the export on Friday.", AccessList(emails=(listed,))
    )
    w1, w2 = (_writer(mint_test_token, org, ns, who) for who in (listed, unlisted))
    task_id = (await _ok(client, w1, org, ns, action="list"))["task_id"]
    per_item = await _add_item(
        org,
        ns,
        task_id,
        item_namespace=copy.mirror,
        source_uri=copy.uri,
        origin="document",
        source_name="mirrored",
        per_item=1,
    )

    theirs = await _ok(client, w2, org, ns, action="claim")
    assert len(theirs["items"]) == 1 and per_item not in _states(theirs), theirs
    span = [{"ref": "d1", "support": [{"start": 0, "end": 3}]}]
    for body in ({"action": "get"}, {"action": "label", "decisions": span}):
        r = await _post(client, OP, w2, org, ns, item_id=per_item, **body)
        assert _reason(r) == (403, "not_assigned"), r.text[:400]
        assert copy.public_uri not in r.text
    seen = await _post(client, SAMPLE, admin, org, ns, action="get", include_items=True)
    assert seen.json()["hidden_items"] == 1, seen.text[:600]
    assert per_item not in {i["item_id"] for i in seen.json()["items"]}

    mine = await _ok(client, w1, org, ns, action="claim")
    (item,) = [i for i in mine["items"] if i["item_id"] == per_item]
    assert (item["namespace"], item["access"], item["source_uri"], item["turns"]) == (
        ns,
        "per_item",
        copy.public_uri,
        0,
    )
    out = await _ok(
        client,
        w1,
        org,
        ns,
        action="label",
        item_id=per_item,
        decisions=span,
        revisions=_read_at(mine, per_item),
    )
    assert out["items"][0]["state"] == "labelled"

    await _mirrored_copy.set_access(copy, AccessList(emails=("nobody@example.com",)))
    assert per_item not in _states(await _ok(client, w1, org, ns, action="list"))
    claims = [r for r in await _rows(org, ns) if r["row_kind"] == "claim"]
    assert [r["state"] for r in claims if r["item_id"] == per_item] == ["released"]
    r = await _post(client, OP, w1, org, ns, action="get", item_id=per_item)
    assert _reason(r) == (403, "not_assigned"), r.text[:400]
    progress = await _post(client, SAMPLE, admin, org, ns, action="get")
    assert progress.json()["origins"]["document"]["claimed"] == 0, progress.text[:600]
    for row in await _rows(org, ns):
        if row["row_kind"] == "label":
            assert set(json.loads(row["body"])) == {"version", "decisions"}
            assert "ship" not in row["body"]


async def test_two_writers_holding_a_linked_set_point_its_items_at_each_other(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a claim takes part of a set, when a pointer to an item of the set not
    labelled yet is refused, when two labels of the same decisions and pointers do not
    agree, when the settled gold misses a same-decision item pair, or when a release
    leaves an item of the set held. The set is a meeting, a chat thread and an issue."""
    from server.knowledge.domain import decision_strata as ds

    ns, _ = await _drawn(client, mint_test_token, org, meetings=1)
    w1, w2 = (_person(mint_test_token, org, ns, role="writer") for _ in range(2))
    task_id = (await _ok(client, w1, org, ns, action="list"))["task_id"]
    (meeting,) = [r["item_id"] for r in await _rows(org, ns) if r["row_kind"] == "item"]
    thread = await lineage.add_thread(org, ns)
    await lineage.add(org, ns, "issues/export-42")
    linked = {"set_id": meeting, "item_kind": "labelling"}
    chat = await _add_item(
        org,
        ns,
        task_id,
        item_namespace=ns,
        source_uri=thread,
        origin="chat",
        source_name="slack",
        **linked,
    )
    issue = await _add_item(
        org,
        ns,
        task_id,
        item_namespace=ns,
        source_uri="issues/export-42",
        origin="issue",
        source_name="tracker",
        **linked,
    )
    spans = {meeting: {"turn": 1}, chat: {"turn": 1}, issue: {"start": 0, "end": 9}}

    def decision(item: str, ref: str) -> list[dict[str, Any]]:
        others = [{"item_id": o, "span": spans[o]} for o in spans if o != item]
        return [{"ref": ref, "support": [spans[item]], "same_as": others}]

    claims = [await _ok(client, who, org, ns, action="claim", count=1) for who in (w1, w2)]
    for claimed in claims:
        assert set(_states(claimed)) == {meeting, chat, issue}, claimed
    read = _read_at(claims[0], meeting, chat, issue)
    for who, order in ((w1, (meeting, chat, issue)), (w2, (chat, issue, meeting))):
        for n, item in enumerate(order):
            labelled = decision(item, f"d{n}-{item[:6]}")
            await _ok(
                client,
                who,
                org,
                ns,
                action="label",
                item_id=item,
                decisions=labelled,
                revisions=read,
            )
    listed = await _ok(client, w1, org, ns, action="list")
    assert _states(listed) == {meeting: "agreed", chat: "agreed", issue: "agreed"}

    gold: dict[str, list[ds.GoldDecision]] = {}
    for row in await _rows(org, ns):
        if row["row_kind"] == "label":
            gold.setdefault(row["labeller"], []).extend(ds.label_from_json(row["body"]).decisions)
    origins: dict[str, ds.Origin] = {meeting: "meeting", chat: "chat", issue: "issue"}
    items = {i: ds.Item(i, o, meeting, ns, (1,), False) for i, o in origins.items()}
    assert len(gold) == 2
    for decisions in gold.values():
        pairs = ds.pairs_by_origin(items, decisions, unchecked=())
        assert pairs == {"meeting": 2, "chat": 2, "issue": 2}

    await _ok(client, w1, org, ns, action="release", item_id=chat)
    claims = [r for r in await _rows(org, ns) if r["row_kind"] == "claim"]
    states = {(r["labeller"], r["item_id"]): r["state"] for r in claims}
    assert sorted(states.values()) == ["held"] * 3 + ["released"] * 3, states
    assert (await _ok(client, w1, org, ns, action="list"))["items"] == []


async def test_a_changed_document_is_pinned_again_until_labelled_then_drifts(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a label is stored against spans read at a revision another writer's
    read moved past, when a labelled item whose document changes is not marked drifted or
    still takes a label, or when the drifted row loses a column of the item row."""
    ns, _ = await _drawn(client, mint_test_token, org, meetings=1)
    writer, other = (_person(mint_test_token, org, ns, role="writer") for _ in range(2))
    (item,) = (await _ok(client, writer, org, ns, action="claim"))["items"]
    await _ok(client, other, org, ns, action="claim")
    item_id, uri = item["item_id"], item["source_uri"]
    meeting = uri.rsplit("/", 2)[-2]  # the recording's address names its meeting

    async def recorded_again(minutes: int, words: str) -> None:
        start = lineage.MEETING_START + timedelta(minutes=minutes)
        said = (("Ben", words), ("Ana Ruiz", "The customer demo is on Monday."))
        await lineage.add_meeting(org, ns, start=start, said=said, meeting=meeting)

    await recorded_again(5, "We ship the export on Monday.")
    # The other writer's read pins the item again before this one sends what it read.
    (pinned,) = (await _ok(client, other, org, ns, action="list"))["items"]
    assert pinned["revision"] > item["revision"], pinned
    r = await _post(
        client,
        OP,
        writer,
        org,
        ns,
        action="label",
        item_id=item_id,
        decisions=OUTCOME,
        revisions={item_id: item["revision"]},
    )
    assert _reason(r) == (409, "item_changed"), r.text[:400]
    assert r.json()["detail"]["revisions"] == {item_id: pinned["revision"]}
    (got,) = (await _ok(client, writer, org, ns, action="get", item_id=item_id))["items"]
    assert got["revision"] == pinned["revision"]
    out = await _ok(
        client,
        writer,
        org,
        ns,
        action="label",
        item_id=item_id,
        decisions=OUTCOME,
        revisions={item_id: got["revision"]},
    )
    assert out["items"][0]["state"] == "labelled"
    (before,) = [r for r in await _rows(org, ns) if r["row_kind"] == "item"]

    await recorded_again(10, "We ship the export on Tuesday.")
    listed = await _ok(client, writer, org, ns, action="list")
    assert _states(listed) == {item_id: "drifted"}
    r = await _post(
        client,
        OP,
        writer,
        org,
        ns,
        action="label",
        item_id=item_id,
        decisions=REPLY,
        revisions={item_id: got["revision"]},
        if_version=1,
    )
    assert _reason(r) == (409, "item_changed"), r.text[:400]
    (after,) = [r for r in await _rows(org, ns) if r["row_kind"] == "item"]
    assert after == before | {"state": "drifted"}


async def test_a_sampled_decision_seats_one_reviewer_and_reads_reviewed(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a sampled decision seats a second reviewer, is not read reviewed once
    a person confirms it with `decision.review`, or takes a label."""
    ns, _ = await _drawn(client, mint_test_token, org, meetings=1)
    w1, w2 = (_person(mint_test_token, org, ns, role="writer") for _ in range(2))
    task_id = (await _ok(client, w1, org, ns, action="list"))["task_id"]
    thread = await lineage.add_thread(org, ns)
    memory_id = await lineage.thread_decision(org, ns, thread)
    (key,) = [k for k, r in (await lineage.rows(org, ns)).items() if r["memory_id"] == memory_id]
    sampled = await _add_item(
        org,
        ns,
        task_id,
        item_namespace=ns,
        source_uri=thread,
        key=key,
        item_kind="precision",
        origin="chat",
        source_name="slack",
        memory_id=memory_id,
        memory_key=key,
        body=json.dumps({"maker": False, "owner": False, "due": False}),
    )

    claimed = await _ok(client, w1, org, ns, action="claim", item_kind="precision")
    assert _states(claimed) == {sampled: "claimed"}
    assert claimed["items"][0]["memory_id"] == memory_id
    read = await _post(client, "/v1/memory.get_by_id", w1, org, ns, memory_id=memory_id)
    assert read.status_code == 200, read.text[:400]
    confirmed = await _post(
        client,
        "/v1/decision.review",
        w1,
        org,
        ns,
        memory_id=memory_id,
        action="confirm",
        if_match_sha256=read.json()["content_sha256"],
    )
    assert confirmed.status_code == 200, confirmed.text[:400]
    listed = await _ok(client, w1, org, ns, action="list", item_kind="precision")
    assert _states(listed) == {sampled: "reviewed"}
    nothing = await _ok(client, w2, org, ns, action="claim", item_kind="precision")
    assert (nothing["items"], nothing["none_left"]) == ([], True)
    r = await _post(client, OP, w1, org, ns, action="label", item_id=sampled, decisions=REPLY)
    assert _reason(r) == (422, "review_in_queue"), r.text[:400]


async def test_words_a_service_account_and_the_task_a_writer_never_names(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a label stores text sent beside its references, when a credential with
    no person behind it labels, when a namespace with no open task takes a claim, when a
    writer who names no task misses the one an admin draws, or when a closed task takes
    a label."""
    ns, _ = await _namespace(org, meetings=1, threads=0)
    admin = _person(mint_test_token, org, ns)
    ana = _person(mint_test_token, org, ns, role="writer")
    none = await _ok(client, ana, org, ns, action="list")
    assert (none["task_id"], none["task_state"], none["items"]) == ("", "none", [])
    r = await _post(client, OP, ana, org, ns, action="claim")
    assert _reason(r) == (409, "task_closed"), r.text

    drawn = await _post(client, SAMPLE, admin, org, ns, action="draw", rule=MEETINGS)
    assert drawn.status_code == 200, drawn.text[:600]
    task_id = drawn.json()["task_id"]
    listed = await _ok(client, ana, org, ns, action="list")
    assert (listed["task_id"], listed["task_state"], listed["items"]) == (task_id, "open", [])
    claimed = await _ok(client, ana, org, ns, action="claim")
    (item,) = claimed["items"]
    assert claimed["task_id"] == task_id
    worded = [{**OUTCOME[0], "text": "We ship the export on Friday."}]
    r = await _post(
        client, OP, ana, org, ns, action="label", item_id=item["item_id"], decisions=worded
    )
    assert r.status_code == 422 and "text" in r.text, r.text[:400]

    service = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    r = await _post(client, OP, service, org, ns, action="list")
    assert _reason(r) == (403, "person_required"), r.text

    closed = await _post(client, SAMPLE, admin, org, ns, action="close")
    assert closed.status_code == 200, closed.text[:600]
    r = await _post(
        client,
        OP,
        ana,
        org,
        ns,
        task_id=task_id,
        action="label",
        item_id=item["item_id"],
        decisions=OUTCOME,
        revisions=_read_at(claimed, item["item_id"]),
    )
    assert _reason(r) == (409, "task_closed"), r.text
    after = await _ok(client, ana, org, ns, action="list")
    assert (after["task_id"], after["task_state"], after["items"]) == ("", "none", [])
    assert [r for r in await _rows(org, ns) if r["row_kind"] == "label"] == []


async def test_a_privacy_removal_takes_the_claims_and_labels_of_its_document(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a privacy removal of a labelled document leaves a claim or label row of
    its address, or takes another document's."""
    from server.knowledge.api.models_knowledge import KnowledgeDeleteInput
    from server.knowledge.app.writes import handle_knowledge_delete
    from server.knowledge.store import document_purge
    from server.knowledge.store import documents as documents_repo

    ns, _ = await _drawn(client, mint_test_token, org, meetings=2)
    ana = _person(mint_test_token, org, ns, role="writer")
    for item in (await _ok(client, ana, org, ns, action="claim"))["items"]:
        await _ok(
            client,
            ana,
            org,
            ns,
            action="label",
            item_id=item["item_id"],
            decisions=OUTCOME,
            revisions={item["item_id"]: item["revision"]},
        )
    removed, kept = sorted({r["source_uri"] for r in await _rows(org, ns)})

    head = await documents_repo.get_one(org, ns, removed)
    assert head is not None
    await handle_knowledge_delete(KnowledgeDeleteInput(org=org, namespace=ns, source_uri=removed))
    removal = {
        "removed_doc_ids": {removed: [head.doc_id]},
        "removed_at": {removed: datetime.now(UTC).replace(tzinfo=None)},
    }
    result = await document_purge.purge_documents(org, ns, [removed], vectors="now", **removal)
    assert result.done == [removed]
    left = {(r["row_kind"], r["source_uri"]) for r in await _rows(org, ns)}
    assert left == {("item", kept), ("claim", kept), ("label", kept)}


async def test_knowledge_suites_decision_label_out_of_reach_answers_as_missing(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """A writer of another namespace listing, claiming or reading the sampled items of a
    namespace with an open task is refused as for a namespace that holds nothing, naming
    no task or item, and the namespace's rows stay as they were."""
    ns, _ = await _drawn(client, mint_test_token, org, meetings=1)
    ana = _person(mint_test_token, org, ns, role="writer")
    (item,) = (await _ok(client, ana, org, ns, action="claim"))["items"]
    before = await _rows(org, ns)

    other = f"strata-other-{uuid.uuid4().hex[:6]}"
    theirs_writer = _person(mint_test_token, org, other, role="writer")
    empty = f"strata-empty-{uuid.uuid4().hex[:6]}"

    def refusal(r: httpx.Response, namespace: str) -> tuple[int, str, str]:
        detail = r.json()["detail"]
        return r.status_code, detail["code"], detail["message"].replace(namespace, "<ns>")

    for body in (
        {"action": "list"},
        {"action": "claim"},
        {"action": "get", "item_id": item["item_id"]},
        {"action": "label", "item_id": item["item_id"], "decisions": OUTCOME},
    ):
        theirs = await _post(client, OP, theirs_writer, org, ns, **body)
        absent = await _post(client, OP, theirs_writer, org, empty, **body)
        assert theirs.status_code == 403, theirs.text[:400]
        assert refusal(theirs, ns) == refusal(absent, empty)
        assert item["item_id"] not in theirs.text
    assert await _rows(org, ns) == before
