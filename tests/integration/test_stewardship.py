"""Stewardship against a running server: an admin names who answers for a shared
memory, every viewer reads who maintains what, a lost grant shows as a problem, a person
records a review of the content they read and an edit outdates it, an overdue item is
served as before, both erasure scopes cover the table, eight assignments or eight
reviews at once leave one steward and one newest review, and a list at the ceiling
answers inside its budget. `curator.status` serves the same counts with the reminder's
inbox and the reminder the weekly pass posted, and stays inside its budget at the
ceiling under eight callers."""

from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.core.datetimes import naive_utc_now
from server.memory.domain import reminders as reminder_rules
from server.memory.domain.stewardship import MAX_ITEMS
from server.settings import settings
from server.settings.catalog import OP_BUDGETS_P99_MS
from server.tasks.domain.reminders import REMINDER_KIND
from tests.integration._resources import from_outside, letters_id, past_rate_limit_sync, unique_org
from tests.integration.test_namespace_reminder import ERIN, Pass, _Api, _reminded
from tests.integration.test_namespace_reminder import api as api  # an org's admin calls
from tests.integration.test_namespace_reminder import own_passes as own_passes  # the pass
from tests.integration.test_namespace_reminder import server_ch as server_ch  # its store
from tests.integration.test_pg_authority import pg_authority as pg_authority

AGENT = "docs"


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=120.0) as c:
        return c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})


def _ok(base: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _post(base, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


class _Team:
    """A registered namespace with an admin, a shared memory per key asked for, and
    people granted by name."""

    def __init__(self, url: str, mint: Any, label: str) -> None:
        self.url, self.mint = url, mint
        self.org, self.ns = unique_org(label), f"team-{uuid.uuid4().hex[:8]}"
        self.base = {"org": self.org, "namespace": self.ns}
        self.admin = mint(org=self.org, namespaces=[self.ns], roles=["admin"], subject="lead")
        self.call("namespace.register", owner_email="lead")

    def call(self, op: str, token: str | None = None, **body: Any) -> dict[str, Any]:
        # The team seeds its notes from test data with a single-namespace token.
        return _ok(self.url, token or self.admin, op, from_outside(op, {**self.base, **body}))

    def refused(self, op: str, token: str | None = None, **body: Any) -> httpx.Response:
        return _post(self.url, token or self.admin, op, {**self.base, **body})

    def remember(self, key: str, **fields: str) -> None:
        """A row whose text no other row shares: a duplicate is not served, so it is no
        target."""
        value = f"{key} is defined by note {uuid.uuid4().hex}."
        # Waiting stores its search document before a search that follows.
        body = {"memory_key": key, "value": value, "wait_for_verdict": True}
        self.call("memory.set", agent=AGENT, **body, **fields)

    def grant(self, subject: str, role: str = "writer") -> None:
        self.call("grants.create", subject=subject, role=role)

    def target(self, key: str) -> dict[str, str]:
        return {"target_kind": "memory", "target_key": key, "agent": AGENT}

    def assign(self, key: str, **fields: Any) -> dict[str, Any]:
        return self.call("stewardship.assign", **self.target(key), **fields)

    def person(self, subject: str, role: str = "writer") -> str:
        """A token of a signed-in person: the fixture's tokens are service accounts,
        which record no review."""
        from server.auth.jwt import mint_token

        return mint_token(
            subject=subject,
            org=self.org,
            namespaces=[self.ns],
            roles=[role],
            ttl_seconds=600,
            is_service_account=False,
        )

    def read(self, key: str) -> dict[str, Any]:
        """The memory as memory.get serves it, with the hash a review binds."""
        return self.call("memory.get", agent=AGENT, memory_key=key)

    def review(self, token: str, key: str, sha: str, result: str = "confirmed") -> httpx.Response:
        return self.refused(
            "stewardship.review", token, **self.target(key), result=result, if_match_sha256=sha
        )

    def item(self, key: str) -> dict[str, Any]:
        (item,) = (i for i in self.call("stewardship.list")["items"] if i["target_key"] == key)
        return dict(item)


def _wording() -> str:
    """About 1 KiB of random letters in words: no two values read as duplicates, and
    none holds a digit run the sensitivity check could take for a card or an id."""
    return " ".join(letters_id() for _ in range(31))


def _rows(ch_client: Any, org: str) -> list[tuple[Any, ...]]:
    return list(
        ch_client.query(
            "SELECT namespace, target_kind, target_key, event, steward, review_every_days, actor "
            "FROM loom.stewardship_events WHERE org = {org:String} "
            "ORDER BY namespace, target_kind, target_key, at",
            parameters={"org": org},
        ).result_rows
    )


def test_assign_then_list_reads_back_every_field(control_plane_url: str, mint_test_token) -> None:
    """An admin assigns, a viewer reads it back through the list and the get, and
    neither a viewer nor a writer can assign."""
    team = _Team(control_plane_url, mint_test_token, "steward")
    team.remember("glossary/sla")
    team.grant("ana@example.com")
    viewer = mint_test_token(org=team.org, namespaces=[team.ns], roles=["viewer"], subject="reader")
    writer = mint_test_token(org=team.org, namespaces=[team.ns], roles=["writer"], subject="agent")

    assert team.call("stewardship.list", viewer) == {
        "items": [],
        "truncated": False,
        "counts": {"total": 0, "by_state": {}, "by_problem": {}, "nobody_to_act": 0},
        "fallback_steward": "",
        "fallback_problem": None,
    }
    assert team.call("stewardship.get", viewer, **team.target("glossary/sla")) == {
        "found": False,
        "item": None,
        "reviews": [],
    }
    for token in (viewer, writer):
        denied = team.refused(
            "stewardship.assign",
            token,
            **team.target("glossary/sla"),
            steward="ana@example.com",
            review_every_days=90,
        )
        assert denied.status_code == 403

    before = datetime.now(UTC)
    out = team.assign("glossary/sla", steward="Ana@Example.com", review_every_days=90)
    assert out["changed"] is True
    item = out["item"]
    assigned_at = datetime.fromisoformat(item.pop("assigned_at"))
    assert abs((assigned_at - before).total_seconds()) < 60
    assert item == {
        "target_kind": "memory",
        "target_key": "glossary/sla",
        "agent": AGENT,
        "steward": "ana@example.com",
        "responsible": "ana@example.com",
        "review_every_days": 90,
        "assigned_by": "process:lead",
        "state": "never_reviewed",
        "problem": None,
        "next_review_at": None,
        "last_review": None,
        # The mark and the counts are a document's: a memory never carries them.
        "rewritten_since_review": False,
        "open_marks": None,
        "open_drafts": None,
    }
    again = team.assign("glossary/sla", steward="ana@example.com")
    assert again["changed"] is False

    # The SDK, the CLI and MCP put the caller's agent on a call that leaves it out: the
    # namespace is one row with it.
    fallback = team.call(
        "stewardship.assign", target_kind="namespace", agent="loom-cli", steward="ana@example.com"
    )
    assert (fallback["item"]["target_kind"], fallback["item"]["state"]) == ("namespace", None)
    assert (fallback["item"]["agent"], fallback["item"]["steward"]) == ("-", "ana@example.com")
    for agent in ({}, {"agent": "claude-desktop"}):
        read = team.call("stewardship.get", viewer, target_kind="namespace", **agent)
        assert read["found"] is True and read["item"] == fallback["item"]
    assert (
        team.call("stewardship.assign", target_kind="namespace", steward="ana@example.com")[
            "changed"
        ]
        is False
    )

    listed = team.call("stewardship.list", viewer)
    assert listed["counts"] == {
        "total": 1,
        "by_state": {"never_reviewed": 1},
        "by_problem": {},
        "nobody_to_act": 0,
    }
    assert (listed["fallback_steward"], listed["fallback_problem"]) == ("ana@example.com", None)
    (row,) = listed["items"]
    assert datetime.fromisoformat(row.pop("assigned_at")) == assigned_at
    assert row == item
    got = team.call("stewardship.get", viewer, **team.target("glossary/sla"))
    assert got["found"] is True and got["reviews"] == []
    assert got["item"]["steward"] == "ana@example.com"
    projected = team.call("stewardship.list", viewer, fields=["steward", "state"], state=["due"])
    assert projected["items"] == [] and projected["counts"]["total"] == 1

    # What is refused, with the answer each case gets.
    team.remember("notes/private", user_id="u-1")
    team.remember("secrets/key", sensitivity="high")
    cases = [
        ("notes/private", {"steward": "ana@example.com", "review_every_days": 90}, 404),
        ("notes/absent", {"steward": "ana@example.com", "review_every_days": 90}, 404),
        ("secrets/key", {"steward": "ana@example.com", "review_every_days": 90}, 422),
        ("glossary/sla", {"steward": "nobody@example.com"}, 422),
        ("glossary/sla", {"steward": "user:u-1"}, 422),
        ("glossary/sla", {"review_every_days": 7}, 422),
        ("glossary/sla", {}, 422),
    ]
    for key, fields, status in cases:
        r = team.refused("stewardship.assign", **team.target(key), **fields)
        assert r.status_code == status, f"{key} {fields}: {r.status_code} {r.text[:200]}"
    assert (
        "grants.create"
        in team.refused(
            "stewardship.assign", **team.target("glossary/sla"), steward="nobody@example.com"
        ).text
    )


def test_a_dry_run_answers_as_the_write_would_and_stores_no_row(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """A dry run of an assignment passes the checks of the write: it answers the write's
    refusal for a steward without a grant and for a missing memory, else the item the
    write then answers, and the table holds no row until the write."""
    team = _Team(control_plane_url, mint_test_token, "steward-dry")
    team.remember("glossary/sla")
    team.grant("ana@example.com")
    target = team.target("glossary/sla")
    assigned = {"steward": "Ana@Example.com", "review_every_days": 90}

    ungranted = team.refused(
        "stewardship.assign",
        **target,
        steward="nobody@example.com",
        review_every_days=90,
        dry_run=True,
    )
    assert ungranted.status_code == 422 and "grants.create" in ungranted.text
    absent = team.refused(
        "stewardship.assign", **team.target("notes/absent"), **assigned, dry_run=True
    )
    assert absent.status_code == 404

    judged = team.assign("glossary/sla", **assigned, dry_run=True)
    assert (judged["changed"], judged["dry_run"]) == (True, True)
    assert _rows(ch_client, team.org) == []
    assert team.call("stewardship.get", **target)["found"] is False
    assert team.call("stewardship.list")["items"] == []

    written = team.assign("glossary/sla", **assigned)
    assert (written["changed"], written["dry_run"]) == (True, False)
    # The two items differ in the time of the row alone.
    for answer in (judged, written):
        answer["item"].pop("assigned_at")
    assert judged["item"] == written["item"]
    assert judged["item"]["steward"] == "ana@example.com"

    same = team.assign("glossary/sla", steward="ana@example.com", dry_run=True)
    assert (same["changed"], same["dry_run"]) == (False, True)
    ended = team.assign("glossary/sla", review_every_days=0, dry_run=True)
    assert (ended["changed"], ended["item"]["review_every_days"]) == (True, 0)
    assert [(r[2], r[4], r[5]) for r in _rows(ch_client, team.org)] == [
        ("glossary/sla", "ana@example.com", 90)
    ]
    assert team.item("glossary/sla")["review_every_days"] == 90


def test_a_revoked_grant_lists_the_steward_as_a_problem(
    control_plane_url: str, mint_test_token
) -> None:
    """A steward whose grant is revoked reads as a problem on the next list, never as
    able to act, and the item counts for the fallback steward; nothing else changes."""
    team = _Team(control_plane_url, mint_test_token, "steward-revoke")
    team.remember("glossary/sla")
    for person in ("ana@example.com", "bo@example.com"):
        team.grant(person)
    team.assign("glossary/sla", steward="ana@example.com", review_every_days=90)
    team.call("stewardship.assign", target_kind="namespace", steward="bo@example.com")
    (before,) = team.call("stewardship.list")["items"]
    assert (before["problem"], before["responsible"]) == (None, "ana@example.com")

    team.call("grants.revoke", subject="ana@example.com")
    listed = team.call("stewardship.list", problems_only=True)
    (after,) = listed["items"]
    assert (after["steward"], after["problem"]) == ("ana@example.com", "steward_no_grant")
    assert after["responsible"] == "bo@example.com"
    assert listed["counts"]["by_problem"] == {"steward_no_grant": 1}
    assert {k: after[k] for k in ("state", "review_every_days", "assigned_at")} == {
        k: before[k] for k in ("state", "review_every_days", "assigned_at")
    }
    # The interval of an item whose steward has a problem can still change.
    assert (
        team.assign("glossary/sla", review_every_days=60)["item"]["problem"] == "steward_no_grant"
    )
    # A viewer grant is not enough either.
    team.grant("ana@example.com", "viewer")
    assert team.call("stewardship.list")["items"][0]["problem"] == "steward_no_grant"


@pytest.mark.slow
def test_namespace_erasure_leaves_no_row(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """A namespace erasure deletes its assignments and its fallback steward, and leaves
    another namespace's."""
    team = _Team(control_plane_url, mint_test_token, "steward-ns-erase")
    kept_ns = f"kept-{uuid.uuid4().hex[:8]}"
    org_admin = mint_test_token(
        org=team.org, namespaces=["*"], roles=["org_admin", "admin", "writer"], subject="ops"
    )
    kept = {"org": team.org, "namespace": kept_ns}
    _ok(control_plane_url, org_admin, "namespace.register", {**kept, "owner_email": "ops"})
    _ok(
        control_plane_url,
        org_admin,
        "memory.set",
        {**kept, "agent": AGENT, "memory_key": "k", "value": "Kept."},
    )
    _ok(
        control_plane_url,
        org_admin,
        "grants.create",
        {**kept, "subject": "ana@example.com", "role": "writer"},
    )
    _ok(
        control_plane_url,
        org_admin,
        "stewardship.assign",
        {**kept, **team.target("k"), "steward": "ana@example.com", "review_every_days": 90},
    )
    team.remember("glossary/sla")
    team.grant("ana@example.com")
    team.assign("glossary/sla", steward="ana@example.com", review_every_days=90)
    team.call("stewardship.assign", target_kind="namespace", steward="ana@example.com")
    assert {r[0] for r in _rows(ch_client, team.org)} == {team.ns, kept_ns}

    result = _ok(
        control_plane_url,
        org_admin,
        "erasure.request",
        {
            "org": team.org,
            "scope_type": "namespace",
            "scope_value": team.ns,
            "requester": "ops@example.com",
        },
    )
    assert result["status"] == "completed", result
    assert {r[0] for r in _rows(ch_client, team.org)} == {kept_ns}


@pytest.mark.slow
def test_user_erasure_leaves_the_item_unassigned(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """A user erasure blanks the user as steward and as the principal that assigned: the
    item stays under stewardship and reads unassigned, and another person's rows keep
    their names."""
    team = _Team(control_plane_url, mint_test_token, "steward-user-erase")
    user = f"ana-{uuid.uuid4().hex[:8]}@example.com"
    as_user = mint_test_token(org=team.org, namespaces=[team.ns], roles=["admin"], subject=user)
    org_admin = mint_test_token(
        org=team.org, namespaces=["*"], roles=["org_admin", "admin", "writer"], subject="ops"
    )
    for key in ("glossary/sla", "glossary/slo", "glossary/kept"):
        team.remember(key)
    team.grant(user, "admin")
    team.grant("bo@example.com")
    team.assign("glossary/sla", steward=user, review_every_days=90)
    team.call(
        "stewardship.assign",
        as_user,
        **team.target("glossary/slo"),
        steward="bo@example.com",
        review_every_days=90,
    )
    team.assign("glossary/kept", steward="bo@example.com", review_every_days=90)

    result = _ok(
        control_plane_url,
        org_admin,
        "erasure.request",
        {
            "org": team.org,
            "scope_type": "user_id",
            "scope_value": user,
            "requester": "ops@example.com",
        },
    )
    assert result["status"] == "completed", result
    assert [(r[2], r[4], r[5], r[6]) for r in _rows(ch_client, team.org)] == [
        ("glossary/kept", "bo@example.com", 90, "process:lead"),
        ("glossary/sla", "", 90, "process:lead"),
        ("glossary/slo", "bo@example.com", 90, "<erased>"),
    ]
    by_key = {i["target_key"]: i for i in team.call("stewardship.list")["items"]}
    assert (by_key["glossary/sla"]["steward"], by_key["glossary/sla"]["problem"]) == (
        "",
        "unassigned",
    )
    assert by_key["glossary/slo"]["assigned_by"] == "<erased>"
    assert by_key["glossary/kept"]["problem"] is None


def test_two_assignments_of_one_item_at_once_leave_one_steward(
    control_plane_url: str, mint_test_token
) -> None:
    """Eight assignments of one item sent together: every call is answered, the list
    shows the item once with one steward, and that steward and interval are a pair one
    of the calls sent, never a mix of two."""
    team = _Team(control_plane_url, mint_test_token, "steward-race")
    team.remember("glossary/sla")
    people = [f"p{n}@example.com" for n in range(8)]
    for person in people:
        team.grant(person)
    sent = {person: 30 + n for n, person in enumerate(people)}

    def assign(person: str) -> int:
        return team.refused(
            "stewardship.assign",
            **team.target("glossary/sla"),
            steward=person,
            review_every_days=sent[person],
        ).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(assign, people))
    assert statuses == [200] * 8
    (item,) = team.call("stewardship.list")["items"]
    assert sent[item["steward"]] == item["review_every_days"]
    got = team.call("stewardship.get", **team.target("glossary/sla"))["item"]
    assert (got["steward"], got["review_every_days"]) == (
        item["steward"],
        item["review_every_days"],
    )


def _at_the_ceiling(team: _Team, ch_client: Any, keys: list[str]) -> None:
    """A shared memory under each of `keys`, and the first MAX_ITEMS of them under one
    steward who can act: the memories in calls of 100, the assignments in one insert."""
    team.grant("ana@example.com")
    # Values of about 1 KiB, each its own text: the head read hashes every listed value.
    for start in range(0, len(keys), 100):
        team.call(
            "memory.bulk_set",
            agent=AGENT,
            entries=[{"memory_key": key, "value": _wording()} for key in keys[start : start + 100]],
        )
    at = datetime.now(UTC).replace(tzinfo=None)
    ch_client.insert(
        "loom.stewardship_events",
        [
            [
                team.org,
                team.ns,
                "memory",
                key,
                AGENT,
                at,
                "assign",
                "ana@example.com",
                90,
                "process:lead",
            ]
            for key in keys[:MAX_ITEMS]
        ],
        column_names=[
            "org",
            "namespace",
            "target_kind",
            "target_key",
            "agent",
            "at",
            "event",
            "steward",
            "review_every_days",
            "actor",
        ],
    )


@pytest.mark.slow
def test_a_list_at_the_ceiling_stays_inside_its_budget(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """A namespace at MAX_ITEMS: the list derives every item and answers inside the
    op's budget, and the next item is refused. The rows are seeded in two inserts; the
    list, the refusal and the read back go through the server."""
    team = _Team(control_plane_url, mint_test_token, "steward-ceiling")
    keys = [f"glossary/term-{n:03d}" for n in range(MAX_ITEMS + 1)]
    _at_the_ceiling(team, ch_client, keys)

    team.call("stewardship.list", limit=MAX_ITEMS)  # warm the grant and alias caches
    timings = []
    for _ in range(5):
        started = time.perf_counter()
        listed = team.call("stewardship.list", limit=MAX_ITEMS)
        timings.append((time.perf_counter() - started) * 1000)
    assert len(listed["items"]) == MAX_ITEMS and listed["truncated"] is False
    assert listed["counts"] == {
        "total": MAX_ITEMS,
        "by_state": {"never_reviewed": MAX_ITEMS},
        "by_problem": {},
        "nobody_to_act": 0,
    }
    budget = OP_BUDGETS_P99_MS["stewardship.list"]
    assert sorted(timings)[len(timings) // 2] < budget, (timings, budget)

    refused = team.refused(
        "stewardship.assign",
        **team.target(keys[MAX_ITEMS]),
        steward="ana@example.com",
        review_every_days=90,
    )
    assert refused.status_code == 422
    assert f"{team.ns} has {MAX_ITEMS} items under stewardship; end one first" in refused.text
    # An item already under stewardship still changes at the ceiling.
    assert team.assign(keys[0], review_every_days=120)["changed"] is True


async def test_curator_status_serves_the_counts_and_the_last_reminder(
    api: _Api, ch_client: Any, mint_test_token: Any, own_passes: Pass
) -> None:
    """Fails when the `stewardship` section of `curator.status` counts other items than
    `stewardship.list`, names another inbox than the namespace's, shows another task
    than the reminder the pass posted, is missing from a call that names no section, or
    is served to a viewer or to a token of another organization."""
    org, ns, key = api.org, "status-main", "glossary/sla"
    inbox = await _reminded(api, ns)
    value = f"The SLA for premium support is four hours, note {uuid.uuid4().hex}."
    await api.post("memory.set", namespace=ns, agent="-", memory_key=key, value=value)
    await api.post("grants.create", namespace=ns, subject=ERIN, role="writer")
    await api.post(
        "stewardship.assign",
        namespace=ns,
        target_kind="memory",
        target_key=key,
        agent="-",
        steward=ERIN,
        review_every_days=30,
    )
    read = await api.post("memory.get", namespace=ns, agent="-", memory_key=key)
    now = naive_utc_now()
    ch_client.insert(
        "loom.stewardship_events",
        [
            [
                org,
                ns,
                "memory",
                key,
                "-",
                now - timedelta(days=40),
                "review",
                "confirmed",
                read["content_sha256"],
                f"human:{ERIN}",
            ]
        ],
        column_names=[
            "org",
            "namespace",
            "target_kind",
            "target_key",
            "agent",
            "at",
            "event",
            "result",
            "sha256",
            "actor",
        ],
    )
    counts = (await api.post("stewardship.list", namespace=ns))["counts"]
    assert (counts["by_state"], counts["nobody_to_act"]) == ({"overdue": 1}, 0)
    computed = {
        "by_state": counts["by_state"],
        "nobody_to_act": counts["nobody_to_act"],
        "reminder_inbox": inbox,
        "inbox_ok": True,
        "unavailable": "",
    }
    asked = await api.post("curator.status", namespace=ns, sections=["stewardship"])
    assert asked["stewardship"] == {**computed, "last_reminder": None}
    assert asked["proposals"] is None

    assert (await own_passes(now))["posted"] == 1
    listed = await api.post("task.list", namespace=ns, inbox=inbox, kinds=[REMINDER_KIND])
    (task,) = listed["tasks"]
    # A call that names no section computes this one with the others.
    answer = await api.post("curator.status", namespace=ns)
    assert answer["proposals"] is not None
    last = answer["stewardship"].pop("last_reminder")
    assert answer["stewardship"] == computed
    assert (last["task_id"], last["week"], last["status"]) == (
        task["task_id"],
        reminder_rules.week_key(now),
        "blocked",
    )

    def instant(text: str) -> datetime:
        at = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return at if at.tzinfo else at.replace(tzinfo=UTC)

    assert abs(instant(last["created_at"]) - instant(task["created_at"])) < timedelta(
        milliseconds=1
    )

    # The op is a namespace admin's, as before: a viewer and another organization's
    # admin are refused, and the refusal names neither the inbox nor the task.
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="reader")
    far = mint_test_token(org=unique_org("status-far"), namespaces=["*"], roles=["admin"])
    for token in (viewer, far):
        refused = await api.send("curator.status", token, namespace=ns, sections=["stewardship"])
        assert refused.status_code == 403, refused.text
        assert inbox not in refused.text and task["task_id"] not in refused.text


def _timed_status(team: _Team) -> float:
    """The milliseconds one `curator.status` with no section named took. A call the
    namespace's rate limit refuses waits the time the refusal names and is sent again;
    only the answered call is timed. Every other answer is a 200 that holds the counts
    and names no read it could not make: each server process computes two calls at
    once, so a call waits its turn and, while no call fails, its statements are not
    refused for a connection."""
    for _ in range(20):
        started = time.perf_counter()
        response = team.refused("curator.status")
        took = (time.perf_counter() - started) * 1000
        if response.status_code != 429:
            assert response.status_code == 200, response.text[:300]
            answer = response.json()
            section = answer["stewardship"]
            assert section["by_state"] == {"never_reviewed": MAX_ITEMS}, section
            assert not answer.get("degraded"), answer["degraded"]
            return took
        time.sleep(float(response.json()["detail"].get("retry_after_s") or 1))
    raise AssertionError("curator.status was refused by the rate limit twenty times")


@pytest.mark.slow
def test_curator_status_with_500_items_stays_inside_its_budget(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """A namespace at MAX_ITEMS, read with no section named. One caller at a time
    answers inside the op's budget, as the list does at the ceiling. 200 calls, eight at
    a time, stay inside the budget the deployment holds the op to, which is the op's
    budget times the deployment's multiplier: eight callers share the server's
    processes, each of which computes two calls at once, so their latency holds the
    wait for a turn and follows the host's free cores, not the op alone.
    Fails when the section makes a call at the ceiling cost more than the op may, or
    when one of the eight is refused or answers without a section it could not read."""
    team = _Team(control_plane_url, mint_test_token, "steward-status")
    _at_the_ceiling(team, ch_client, [f"glossary/term-{n:03d}" for n in range(MAX_ITEMS)])
    _timed_status(team)  # warm the grant and alias caches
    alone = sorted(_timed_status(team) for _ in range(6))
    with ThreadPoolExecutor(max_workers=8) as pool:
        timings = sorted(pool.map(lambda _: _timed_status(team), range(200)))
    median, p99 = alone[len(alone) // 2], timings[len(timings) * 99 // 100 - 1]
    budget = OP_BUDGETS_P99_MS["curator.status"]
    held = budget * settings.latency_budget_multiplier
    print(
        "\ncurator-status-load "
        f"one caller p50={median:.0f}ms; eight callers "
        f"p50={timings[len(timings) // 2]:.0f}ms p99={p99:.0f}ms max={timings[-1]:.0f}ms"
    )
    assert median < budget, (alone, budget)
    assert p99 <= held, (p99, timings[-5:], held)


def _review_rows(ch_client: Any, org: str) -> list[tuple[Any, ...]]:
    return list(
        ch_client.query(
            "SELECT target_key, toString(result), sha256, target_version, actor "
            "FROM loom.stewardship_events "
            "WHERE org = {org:String} AND event = 'review' ORDER BY at",
            parameters={"org": org},
        ).result_rows
    )


async def test_mcp_keeps_a_blank_writer_from_assignment_through_the_first_review(
    control_plane_url: str, mint_test_token
) -> None:
    from tests.integration.test_mcp import _op

    team = _Team(control_plane_url, mint_test_token, "steward-mcp")
    team.grant("ana@example.com")
    key = "policy/returns"
    target = {"target_kind": "memory", "target_key": key, "agent": ""}
    team.call("memory.set", agent="", memory_key=key, value="Return unopened items in 30 days.")
    selected = team.call("memory.get", agent="", memory_key=key)
    session = uuid.uuid4().hex
    person = team.person("lead", "admin")
    async with httpx.AsyncClient(base_url=team.url, timeout=30) as client:

        async def call(op: str, **fields: Any) -> dict[str, Any]:
            return await _op(client, person, session, op, namespace=team.ns, **fields)

        own = await call("memory.set", memory_key=key, value="The store accepts returns by post.")
        assigned = await call(
            "stewardship.assign", **target, steward="ana@example.com", review_every_days=90
        )
        assert assigned["item"]["agent"] == ""
        (listed,) = (await call("stewardship.list"))["items"]
        assert listed["agent"] == ""
        address = {field: listed[field] for field in target}
        assert (await call("stewardship.get", **address))["item"]["agent"] == ""
        read = await call("memory.get", memory_key=key, agent=listed["agent"])
        assert (read["agent"], read["memory_id"]) == ("", selected["memory_id"])
        projected = await call(
            "memory.get",
            memory_key=key,
            agent=listed["agent"],
            fields=["agent", "value", "content_sha256"],
        )
        assert "memory_id" not in projected
        assert (projected["agent"], projected["value"]) == ("", selected["value"])
        reviewed = await call(
            "stewardship.review",
            target_kind=address["target_kind"],
            target_key=address["target_key"],
            agent=projected["agent"],
            result="confirmed",
            if_match_sha256=projected["content_sha256"],
        )
        assert reviewed["item"]["agent"] == ""
        assert reviewed["item"]["state"] == "current"
        default = await call("memory.get", memory_key=key)
        assert default["memory_id"] == own["memory_id"]
        assert default["verification"] == "none"


def test_review_verifies_only_the_selected_writer_when_the_agent_is_blank(
    control_plane_url: str, mint_test_token
) -> None:
    team = _Team(control_plane_url, mint_test_token, "steward-blank")
    key = "policy/returns"
    for agent, days in (("-", 14), ("", 30)):
        team.call(
            "memory.set", agent=agent, memory_key=key, value=f"Returns close after {days} days."
        )
    team.grant("ana@example.com")
    target = {"target_kind": "memory", "target_key": key, "agent": ""}
    team.call("stewardship.assign", **target, steward="ana@example.com", review_every_days=90)
    before = team.call("memory.get", agent="-", memory_key=key)
    selected = team.call("memory.get", agent="", memory_key=key)
    team.call(
        "stewardship.review",
        team.person("ana@example.com"),
        **target,
        result="confirmed",
        if_match_sha256=selected["content_sha256"],
    )
    attested = team.call("memory.get", agent="", memory_key=key)
    untouched = team.call("memory.get", agent="-", memory_key=key)
    assert attested["verified_by"] == "human:ana@example.com"
    review = team.call("stewardship.get", **target)["item"]["last_review"]
    assert review["target_version_text"] == attested["version_text"]
    assert untouched["version_text"] == before["version_text"]
    assert untouched["verification"] == "none"


def test_review_round_trip_and_an_edit_outdates_it(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """A person confirms the content they read: the item reads current with a next
    review date and the memory reads verified by them. A service account and a viewer
    record nothing. An edit outdates the review, the old hash is refused with the live
    one, and a correction request on the new content removes its verification and
    changes no value."""
    team = _Team(control_plane_url, mint_test_token, "steward-review")
    key = "glossary/sla"
    team.remember(key)
    team.grant("ana@example.com")
    team.assign(key, steward="ana@example.com", review_every_days=90)
    ana = team.person("ana@example.com")
    first = team.read(key)
    sha = first["content_sha256"]

    bot = mint_test_token(org=team.org, namespaces=[team.ns], roles=["writer"], subject="agent")
    as_bot = team.review(bot, key, sha)
    assert as_bot.status_code == 403 and "A review needs an authenticated person." in as_bot.text
    assert team.review(team.person("reader@example.com", "viewer"), key, sha).status_code == 403
    unassigned = team.refused(
        "stewardship.review",
        ana,
        **team.target("glossary/other"),
        result="confirmed",
        if_match_sha256=sha,
    )
    assert unassigned.status_code == 422 and "is not under stewardship" in unassigned.text
    assert team.review(ana, key, "not-a-hash").status_code == 422
    assert _review_rows(ch_client, team.org) == []
    assert team.read(key)["verification"] == "none"

    before = datetime.now(UTC)
    confirmed = team.review(ana, key, sha)
    assert confirmed.status_code == 200, confirmed.text
    item = confirmed.json()["item"]
    review = item["last_review"]
    reviewed_at = datetime.fromisoformat(review["reviewed_at"])
    assert abs((reviewed_at - before).total_seconds()) < 60
    assert (item["state"], item["problem"]) == ("current", None)
    assert datetime.fromisoformat(item["next_review_at"]) == reviewed_at + timedelta(days=90)
    assert (review["reviewed_by"], review["result"]) == ("human:ana@example.com", "confirmed")
    attested = team.read(key)
    assert (attested["verification"], attested["verified_by"]) == (
        "human",
        "human:ana@example.com",
    )
    assert review["target_version_text"] == str(review["target_version"])
    assert review["target_version_text"] == attested["version_text"]
    assert team.item(key) == item
    got = team.call("stewardship.get", **team.target(key))
    assert [(r["result"], r["of_current_content"]) for r in got["reviews"]] == [("confirmed", True)]
    assert sha not in confirmed.text and sha not in str(got)
    assert team.call("stewardship.list", state=["current"])["counts"]["by_state"] == {"current": 1}
    assert team.call("stewardship.list", state=["overdue", "due"])["items"] == []

    # An edit outdates the review, and the hash that was read reviews nothing.
    team.call("memory.set", agent=AGENT, memory_key=key, value="An SLA is what we promise.")
    edited = team.read(key)
    assert edited["content_sha256"] != sha and edited["verification"] == "stale"
    outdated = team.item(key)
    assert (outdated["state"], outdated["next_review_at"]) == ("out_of_date", None)
    stale = team.review(ana, key, sha)
    assert stale.status_code == 409, stale.text
    detail = stale.json()["detail"]
    assert detail["code"] == "PRECONDITION_FAILED"
    assert detail["current_sha256"] == edited["content_sha256"]
    assert edited["content_sha256"] not in detail["message"]
    assert len(_review_rows(ch_client, team.org)) == 1
    history = team.call("stewardship.get", **team.target(key))["reviews"]
    assert [(r["result"], r["of_current_content"]) for r in history] == [("confirmed", False)]

    # A confirm of the new content, then a correction request on it.
    assert team.review(ana, key, edited["content_sha256"]).json()["item"]["state"] == "current"
    assert team.read(key)["verification"] == "human"
    asked = team.review(ana, key, edited["content_sha256"], "correction_requested")
    assert asked.status_code == 200, asked.text
    assert asked.json()["item"]["state"] == "correction_requested"
    assert asked.json()["item"]["next_review_at"] is None
    after = team.read(key)
    assert (after["verification"], after["verified_by"]) == ("none", "")
    assert (after["value"], after["content_sha256"]) == (edited["value"], edited["content_sha256"])
    assert [r[1] for r in _review_rows(ch_client, team.org)] == [
        "confirmed",
        "confirmed",
        "correction_requested",
    ]
    assert {r[4] for r in _review_rows(ch_client, team.org)} == {"human:ana@example.com"}
    listed = team.call("stewardship.list", state=["correction_requested"])
    assert [i["target_key"] for i in listed["items"]] == [key]


def test_an_overdue_item_keeps_its_status_pin_expiry_and_rank(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """Overdue is about attention: a pinned memory with an expiry whose review ran out
    100 days ago reads exactly as it did before the review existed, by key and in a
    search beside two other memories."""
    team = _Team(control_plane_url, mint_test_token, "steward-overdue")
    key = "glossary/sla"
    team.call(
        "memory.pin",
        team.person("lead", "admin"),
        agent=AGENT,
        memory_key=key,
        value=f"The SLA for premium support is four hours, note {uuid.uuid4().hex}.",
        ttl_seconds=30 * 86400,
    )
    team.remember("glossary/slo")
    team.remember("glossary/support")
    team.grant("ana@example.com")
    team.assign(key, steward="ana@example.com", review_every_days=90)

    def served() -> tuple[dict[str, Any], list[tuple[str, float]]]:
        row = team.read(key)
        kept = {f: row[f] for f in ("status", "pinned", "expires_at", "version_text", "value")}
        hits = team.call(
            "memory.search", agent=AGENT, query="SLA for premium support", auto_touch=False
        )["results"]
        return kept, [(h["memory_key"], round(h["similarity"], 3)) for h in hits]

    before = served()
    assert before[0]["pinned"] is True and before[0]["expires_at"] is not None
    assert before[1] and before[1][0][0] == key
    ch_client.insert(
        "loom.stewardship_events",
        [
            [
                team.org,
                team.ns,
                "memory",
                key,
                AGENT,
                datetime.now(UTC).replace(tzinfo=None) - timedelta(days=190),
                "review",
                "confirmed",
                team.read(key)["content_sha256"],
                "human:ana@example.com",
            ]
        ],
        column_names=[
            "org",
            "namespace",
            "target_kind",
            "target_key",
            "agent",
            "at",
            "event",
            "result",
            "sha256",
            "actor",
        ],
    )
    item = team.item(key)
    assert item["state"] == "overdue"
    assert datetime.fromisoformat(item["next_review_at"]) < datetime.now(UTC) - timedelta(days=99)
    assert team.call("stewardship.list")["counts"]["by_state"] == {"overdue": 1}
    assert served() == before


def test_two_reviews_of_one_item_at_once_record_one_current_review(
    control_plane_url: str, mint_test_token
) -> None:
    """Eight people review one item together, half confirming and half asking for a
    correction. Each call is answered 200 or a retryable 503 raised before its review
    row: the memory's write fence, or its head read while the others write. Nothing is
    read after the row, so a call answered 503 recorded none. The item's newest review
    is one a call that was answered 200 sent, the history holds one row per such call,
    and a memory that reads verified was confirmed by the person it names: no
    attestation is left without its review."""
    team = _Team(control_plane_url, mint_test_token, "steward-review-race")
    key = "glossary/sla"
    team.remember(key)
    people = [f"p{n}@example.com" for n in range(8)]
    team.grant(people[0])
    team.assign(key, steward=people[0], review_every_days=90)
    sha = team.read(key)["content_sha256"]
    sent = {p: "confirmed" if n % 2 == 0 else "correction_requested" for n, p in enumerate(people)}
    tokens = {p: team.person(p) for p in people}

    def review(person: str) -> int:
        return team.review(tokens[person], key, sha, sent[person]).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = dict(zip(people, pool.map(review, people), strict=True))
    assert set(statuses.values()) <= {200, 503}, statuses
    recorded = {(f"human:{p}", sent[p]) for p, status in statuses.items() if status == 200}
    assert recorded, statuses

    got = team.call("stewardship.get", **team.target(key))
    history = [(r["reviewed_by"], r["result"]) for r in got["reviews"]]
    assert sorted(history) == sorted(recorded)
    assert all(r["of_current_content"] for r in got["reviews"])
    newest = got["item"]["last_review"]
    assert (newest["reviewed_by"], newest["result"]) == history[0]
    item = team.item(key)
    assert item["last_review"] == newest
    assert item["state"] == ("current" if newest["result"] == "confirmed" else newest["result"])
    memory = team.read(key)
    if memory["verification"] == "human":
        assert (memory["verified_by"], "confirmed") in recorded


@pytest.mark.usefixtures("pg_authority")
def test_a_confirm_reads_current_on_the_next_list_under_the_postgres_authority(
    control_plane_url: str, mint_test_token
) -> None:
    """Under the Postgres memory authority the attestation commits in Postgres and
    ClickHouse follows: the list right after a confirm waits for the published head and
    reads the item current, never out of date or unavailable from a head that lags."""
    team = _Team(control_plane_url, mint_test_token, "steward-review-pg")
    key = "glossary/sla"
    team.remember(key)
    team.grant("ana@example.com")
    team.assign(key, steward="ana@example.com", review_every_days=90)
    ana = team.person("ana@example.com")
    for _ in range(3):
        sha = team.read(key)["content_sha256"]
        confirmed = team.review(ana, key, sha)
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["item"]["state"] == "current"
        assert team.item(key)["state"] == "current"
        assert team.read(key)["verification"] == "human"
        team.call("memory.set", agent=AGENT, memory_key=key, value=f"Note {uuid.uuid4().hex}.")
        assert team.item(key)["state"] == "out_of_date"


class _Library:
    """The documents of a team's namespace, and their stewardship targets."""

    def __init__(self, team: _Team) -> None:
        self.team = team

    def write(self, uri: str, title: str, content: str, token: str | None = None) -> dict[str, Any]:
        """Write the document and answer it as knowledge.get serves it."""
        self.team.call("knowledge.add", token, source_uri=uri, title=title, content=content)
        return self.team.call("knowledge.get", source_uri=uri)

    def target(self, uri: str) -> dict[str, str]:
        return {"target_kind": "document", "target_key": uri}

    def assign(self, uri: str, **fields: Any) -> httpx.Response:
        fields = {"steward": "ana@example.com", "review_every_days": 90, **fields}
        return self.team.refused("stewardship.assign", **self.target(uri), **fields)

    def review(self, token: str, uri: str, sha: str, result: str = "confirmed") -> httpx.Response:
        return self.team.refused(
            "stewardship.review", token, **self.target(uri), result=result, if_match_sha256=sha
        )

    def item(self, uri: str) -> dict[str, Any]:
        items = self.team.call("stewardship.list")["items"]
        (item,) = (i for i in items if (i["target_kind"], i["target_key"]) == ("document", uri))
        return _as_answered(item)


# The count only stewardship.list reads; an assign, a review and a get answer it null.
_LIST_COUNTS = ("open_drafts",)


def _as_answered(item: dict[str, Any]) -> dict[str, Any]:
    """A listed document item as an assign or a review answers it: the list's count of
    open drafts, none here, read as null."""
    assert all(item[k] == 0 for k in _LIST_COUNTS), item
    return {**item, **dict.fromkeys(_LIST_COUNTS)}


def test_a_document_takes_a_steward_and_a_review_of_its_stored_hash(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """A document of the namespace is assigned and reviewed by the hash knowledge.get
    serves. A write of the same title and text, and an edit to spacing alone, keep the
    review; a changed word outdates it and the old hash is refused with the live one.
    A review writes one row and leaves the document as it was. knowledge.dedup_list
    answers the same hash for the document, and a deleted one reads missing."""
    team = _Team(control_plane_url, mint_test_token, "steward-document")
    library = _Library(team)
    uri, title = "handbook/refunds.md", "Refunds"
    text = f"A refund is paid within 30 days. Case note {uuid.uuid4().hex}."
    team.grant("ana@example.com")
    ana = team.person("ana@example.com")
    read = library.write(uri, title, text)
    sha = read["content_sha256"]
    assert len(sha) == 64 and set(sha) <= set("0123456789abcdef")

    assigned = library.assign(uri, agent=AGENT)
    assert assigned.status_code == 200, assigned.text
    item = assigned.json()["item"]
    assert (item["target_kind"], item["target_key"], item["agent"]) == ("document", uri, "-")
    assert (item["state"], item["steward"]) == ("never_reviewed", "ana@example.com")
    assert team.refused("stewardship.assign", ana, **library.target(uri)).status_code == 403

    bot = mint_test_token(org=team.org, namespaces=[team.ns], roles=["writer"], subject="agent")
    assert library.review(bot, uri, sha).status_code == 403
    confirmed = library.review(ana, uri, sha)
    assert confirmed.status_code == 200, confirmed.text
    item = confirmed.json()["item"]
    assert (item["state"], item["last_review"]["reviewed_by"]) == (
        "current",
        "human:ana@example.com",
    )
    # The review read the stored text, and nothing stored it again since.
    assert item["rewritten_since_review"] is False
    assert library.item(uri) == item
    # The review wrote no document: the same version is served, whole.
    assert team.call("knowledge.get", source_uri=uri) == read
    got = team.call("stewardship.get", **library.target(uri))
    assert [(r["result"], r["of_current_content"]) for r in got["reviews"]] == [("confirmed", True)]
    assert sha not in confirmed.text and sha not in str(got)

    # The same title and text again, then spacing and line breaks alone: a new version
    # of the document under the hash that was reviewed. The review stays the review of
    # the live content, and the item says the text was stored again since.
    rewritten = {**item, "rewritten_since_review": True}
    again = library.write(uri, title, text)
    assert (again["content_sha256"], again["doc_id"] != read["doc_id"]) == (sha, True)
    assert library.item(uri) == rewritten
    respaced = library.write(uri, f" {title} ", text.replace(" ", "  ") + "\n\n")
    assert respaced["content_sha256"] == sha and respaced["content"] != text
    assert library.item(uri) == rewritten

    # A changed word outdates the review, and the hash that was read reviews nothing.
    edited = library.write(uri, title, text.replace("30 days", "14 days"))
    assert edited["content_sha256"] != sha
    outdated = library.item(uri)
    assert (outdated["state"], outdated["next_review_at"]) == ("out_of_date", None)
    stale = library.review(ana, uri, sha)
    assert stale.status_code == 409, stale.text
    detail = stale.json()["detail"]
    assert detail["code"] == "PRECONDITION_FAILED"
    assert detail["current_sha256"] == edited["content_sha256"]
    asked = library.review(ana, uri, edited["content_sha256"], "needs_evidence")
    assert asked.status_code == 200, asked.text
    assert asked.json()["item"]["state"] == "needs_evidence"
    reviews = _review_rows(ch_client, team.org)
    assert [(r[0], r[1]) for r in reviews] == [(uri, "confirmed"), (uri, "needs_evidence")]
    assert {r[1] for r in _rows(ch_client, team.org)} == {"document"}

    # One document, one value: the duplicate cluster carries the hash the get serves.
    copy = library.write("handbook/refunds-copy.md", title, text.replace("30 days", "14 days"))
    (cluster,) = team.call("knowledge.dedup_list")["doc_clusters"]
    assert cluster["content_sha256"] == copy["content_sha256"] == edited["content_sha256"]
    assert {d["source_uri"] for d in cluster["docs"]} == {uri, "handbook/refunds-copy.md"}

    team.call("knowledge.delete", source_uri=uri)
    assert library.item(uri)["state"] == "missing"
    gone = library.review(ana, uri, edited["content_sha256"])
    assert gone.status_code == 422 and f"{uri} is unavailable for review" in gone.text
    assert len(_review_rows(ch_client, team.org)) == 2


def test_a_dry_run_of_a_document_and_of_the_fallback_steward_stores_no_row(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """A dry run of a document's assignment and of the namespace's fallback steward
    passes the checks of the write: it answers the write's refusal for a document that
    does not exist and for a group named the fallback, else the item the write then
    answers and the reads serve, and the table holds no row until the write."""
    team = _Team(control_plane_url, mint_test_token, "steward-dry-kinds")
    library = _Library(team)
    uri = "handbook/refunds.md"
    library.write(uri, "Refunds", f"A refund is paid within 30 days. Case note {uuid.uuid4().hex}.")
    team.grant("ana@example.com")

    absent = library.assign("handbook/absent.md", dry_run=True)
    assert absent.status_code == 404, absent.text
    judged = library.assign(uri, dry_run=True)
    assert judged.status_code == 200, judged.text
    assert (judged.json()["changed"], judged.json()["dry_run"]) == (True, True)
    assert _rows(ch_client, team.org) == []
    assert team.call("stewardship.get", **library.target(uri))["found"] is False
    written = library.assign(uri)
    assert written.status_code == 200, written.text
    assert (written.json()["changed"], written.json()["dry_run"]) == (True, False)
    item = written.json()["item"]
    assert (item["target_kind"], item["target_key"], item["agent"]) == ("document", uri, "-")
    assert (item["steward"], item["review_every_days"]) == ("ana@example.com", 90)
    # The two items differ in the time of the row alone, and the list serves the write's.
    stamp = {"assigned_at": item["assigned_at"]}
    assert {**judged.json()["item"], **stamp} == item
    assert library.item(uri) == item

    fallback = {"target_kind": "namespace"}
    group = team.refused("stewardship.assign", **fallback, steward="group:platform", dry_run=True)
    assert group.status_code == 422 and "the fallback steward is a person" in group.text
    judged_fallback = team.call(
        "stewardship.assign", **fallback, steward="Ana@Example.com", dry_run=True
    )
    assert (judged_fallback["changed"], judged_fallback["dry_run"]) == (True, True)
    assert team.call("stewardship.get", **fallback)["found"] is False
    assert team.call("stewardship.list")["fallback_steward"] == ""
    named = team.call("stewardship.assign", **fallback, steward="ana@example.com")
    assert (named["changed"], named["dry_run"]) == (True, False)
    assert (named["item"]["target_kind"], named["item"]["steward"]) == (
        "namespace",
        "ana@example.com",
    )
    stamp = {"assigned_at": named["item"]["assigned_at"]}
    assert {**judged_fallback["item"], **stamp} == named["item"]
    assert team.call("stewardship.get", **fallback)["item"] == named["item"]
    assert team.call("stewardship.list")["fallback_steward"] == "ana@example.com"

    # A dry run of each stored assignment writes nothing, and one row a write stands.
    same = library.assign(uri, dry_run=True)
    assert (same.json()["changed"], same.json()["dry_run"]) == (False, True)
    ended = library.assign(uri, steward=None, review_every_days=0, dry_run=True)
    assert (ended.json()["changed"], ended.json()["item"]["review_every_days"]) == (True, 0)
    assert [(r[1], r[2], r[4], r[5]) for r in _rows(ch_client, team.org)] == [
        ("document", uri, "ana@example.com", 90),
        ("namespace", "", "ana@example.com", 0),
    ]


def test_a_users_document_answers_as_a_missing_one(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """A document one user wrote is not the namespace's own: an assignment answers as
    for a document that does not exist, in the same words, and writes nothing. A target
    that a user's write replaces reads missing and takes no review."""
    team = _Team(control_plane_url, mint_test_token, "steward-document-user")
    library = _Library(team)
    team.grant("ana@example.com")
    as_user = mint_test_token(org=team.org, namespaces=[team.ns], read_user_id="u-7")
    mine = library.write("notes/mine.md", "Mine", f"A private note {uuid.uuid4().hex}.", as_user)
    assert mine["found"] and mine["content_sha256"]

    owned, absent = library.assign("notes/mine.md"), library.assign("notes/absent.md")
    assert (owned.status_code, absent.status_code) == (404, 404)
    assert owned.json()["detail"]["code"] == absent.json()["detail"]["code"]
    assert owned.json()["detail"]["message"] == f"no live document notes/mine.md in {team.ns}"
    assert absent.json()["detail"]["message"] == f"no live document notes/absent.md in {team.ns}"
    assert _rows(ch_client, team.org) == []

    shared = library.write("notes/shared.md", "Shared", f"A team note {uuid.uuid4().hex}.")
    assert library.assign("notes/shared.md").status_code == 200
    taken = library.write(
        "notes/shared.md", "Shared", f"A user's note {uuid.uuid4().hex}.", as_user
    )
    assert taken["content_sha256"] != shared["content_sha256"]
    assert library.item("notes/shared.md")["state"] == "missing"
    ana = team.person("ana@example.com")
    refused = library.review(ana, "notes/shared.md", taken["content_sha256"])
    assert refused.status_code == 422 and "is unavailable for review" in refused.text


@pytest.mark.usefixtures("pg_authority")
def test_a_document_review_reads_the_committed_head_under_the_postgres_authority(
    control_plane_url: str, mint_test_token
) -> None:
    """Under the Postgres authority a document's write commits its head in Postgres and
    ClickHouse follows: the review and the list right after a write read the committed
    head, so a fresh hash is never refused as stale and an edit outdates at once."""
    team = _Team(control_plane_url, mint_test_token, "steward-document-pg")
    library = _Library(team)
    uri = "handbook/oncall.md"
    team.grant("ana@example.com")
    ana = team.person("ana@example.com")

    def rewrite() -> str:
        note = f"Page the lead first. Note {uuid.uuid4().hex}."
        return str(library.write(uri, "On call", note)["content_sha256"])

    sha = rewrite()
    assert library.assign(uri).status_code == 200
    for _ in range(3):
        confirmed = library.review(ana, uri, sha)
        assert confirmed.status_code == 200, confirmed.text
        assert library.item(uri)["state"] == "current"
        sha = rewrite()
        assert library.item(uri)["state"] == "out_of_date"


def _reviewed(team: _Team, library: _Library, uri: str, title: str, text: str) -> dict[str, Any]:
    """A document of the namespace, assigned and confirmed by a person: the item the
    review answered."""
    team.grant("ana@example.com")
    read = library.write(uri, title, text)
    assert library.assign(uri).status_code == 200
    confirmed = library.review(team.person("ana@example.com"), uri, read["content_sha256"])
    assert confirmed.status_code == 200, confirmed.text
    item = dict(confirmed.json()["item"])
    assert item["last_review"]["target_revision"] == read["revision"]
    assert (item["state"], item["rewritten_since_review"]) == ("current", False)
    return item


def _revisions(ch_client: Any, org: str) -> list[tuple[Any, ...]]:
    """Each stewardship row's event and the revision it stores, oldest first."""
    return list(
        ch_client.query(
            "SELECT event, target_revision FROM loom.stewardship_events "
            "WHERE org = {org:String} ORDER BY at",
            parameters={"org": org},
        ).result_rows
    )


def test_a_reupload_with_only_indentation_changed_reads_rewritten_since(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """A document written again with its lines indented keeps its content hash, so its
    review stays current, and the item says the text was stored again since: on the
    list, on the get and on the review's own row, which names the revision it read. The
    next review clears the mark. It fails when the item reads like one nobody touched."""
    team = _Team(control_plane_url, mint_test_token, "steward-rewritten")
    library = _Library(team)
    uri, title = "handbook/escalation.md", "Escalation"
    text = f"Page the lead first.\nThen page the manager.\nCase note {uuid.uuid4().hex}."
    item = _reviewed(team, library, uri, title, text)
    first = item["last_review"]["target_revision"]

    indented = library.write(uri, title, text.replace("\n", "\n    "))
    assert indented["content"] != text and indented["revision"] == first + 1
    marked = library.item(uri)
    assert marked == {**item, "rewritten_since_review": True}
    got = team.call("stewardship.get", **library.target(uri))
    assert got["item"] == marked
    assert [(r["target_revision"], r["of_current_content"]) for r in got["reviews"]] == [
        (first, True)
    ]

    again = library.review(team.person("ana@example.com"), uri, indented["content_sha256"])
    assert again.status_code == 200, again.text
    cleared = again.json()["item"]
    assert cleared["rewritten_since_review"] is False
    assert cleared["last_review"]["target_revision"] == first + 1
    assert library.item(uri) == cleared
    assert _revisions(ch_client, team.org) == [
        ("assign", -1),
        ("review", first),
        ("review", first + 1),
    ]


def test_a_reupload_with_a_word_changed_reads_out_of_date(
    control_plane_url: str, mint_test_token
) -> None:
    """Other words than the reviewed ones outdate the review and carry no mark: the
    mark is for the same words stored again."""
    team = _Team(control_plane_url, mint_test_token, "steward-reworded")
    library = _Library(team)
    uri, title = "handbook/escalation.md", "Escalation"
    text = f"Page the lead first. Case note {uuid.uuid4().hex}."
    _reviewed(team, library, uri, title, text)
    library.write(uri, title, text.replace("the lead", "the manager"))
    item = library.item(uri)
    assert (item["state"], item["rewritten_since_review"]) == ("out_of_date", False)


def test_a_title_edit_reads_out_of_date_and_a_tag_edit_reads_neither(
    control_plane_url: str, mint_test_token
) -> None:
    """An edit of the tags or the description writes a new row version and carries the
    revision: the item reads as it did. The same edit with `reindex` stores the text
    again, which sets the mark. A title edit changes the hash: the review is out of
    date and the mark is gone."""
    team = _Team(control_plane_url, mint_test_token, "steward-metadata")
    library = _Library(team)
    uri = "handbook/escalation.md"
    reviewed = _reviewed(
        team, library, uri, "Escalation", f"Page the lead first. Case note {uuid.uuid4().hex}."
    )
    team.call("knowledge.update_metadata", source_uri=uri, tags=["oncall"], description="Who.")
    assert library.item(uri) == reviewed
    team.call("knowledge.update_metadata", source_uri=uri, tags=["oncall", "pager"], reindex=True)
    assert library.item(uri) == {**reviewed, "rewritten_since_review": True}
    team.call("knowledge.update_metadata", source_uri=uri, title="Escalation path")
    item = library.item(uri)
    assert (item["state"], item["rewritten_since_review"]) == ("out_of_date", False)


def test_rewrites_during_lists_never_read_out_of_date(
    control_plane_url: str, mint_test_token
) -> None:
    """50 re-uploads of one reviewed document that change its spacing alone, one after
    the other, while the list is read in a loop: no answer reads `out_of_date`, and
    after the last write the item says the text was stored again."""
    team = _Team(control_plane_url, mint_test_token, "steward-rewrites")
    library = _Library(team)
    uri, title = "handbook/escalation.md", "Escalation"
    text = f"Page the lead first.\nThen page the manager.\nCase note {uuid.uuid4().hex}."
    reviewed = _reviewed(team, library, uri, title, text)
    done = threading.Event()

    def listed() -> dict[str, Any]:
        r = past_rate_limit_sync(lambda: team.refused("stewardship.list"))
        assert r.status_code == 200, r.text
        (item,) = r.json()["items"]
        return _as_answered(item)

    def reads() -> list[dict[str, Any]]:
        seen = [listed()]
        while not done.is_set():
            seen.append(listed())
        return seen

    with ThreadPoolExecutor(max_workers=1) as pool:
        reading = pool.submit(reads)
        try:
            for n in range(1, 51):
                body = {"source_uri": uri, "title": title}
                body["content"] = text.replace("\n", "\n" + " " * n)
                written = past_rate_limit_sync(lambda b=body: team.refused("knowledge.upsert", **b))
                assert written.status_code == 200, written.text
        finally:
            done.set()
        seen = reading.result(timeout=120)
    assert {item["state"] for item in seen} == {"current"}
    assert {item["next_review_at"] for item in seen} == {reviewed["next_review_at"]}
    assert listed() == {**reviewed, "rewritten_since_review": True}
