"""Starter vocabularies over HTTP against the real table: any signed-in caller lists them;
a viewer plans one and an admin applies it, under Pending its own terms pending and its
two seed relations accepted and used for memory facts, each row recording the starter;
a second plan is all `same` or `kept`; a bulk Accept with `keep_source` keeps each row's
starter; no starter term reaches agents, since none has usage notes; and a starter Loom
does not ship is refused."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx

from tests.integration._payloads import _post
from tests.integration._resources import unique_org

PLAN, APPLY = "namespace.plan_ontology", "namespace.apply_ontology"
LIST, STARTERS = "namespace.list_ontology", "namespace.list_ontology_starters"
ENGINEERING = "starter:engineering@1"


class _Namespace:
    def __init__(self, url: str, mint: Any) -> None:
        tag = uuid.uuid4().hex[:8]
        self.url, self.org, self.ns = url, unique_org("ontology-starter"), f"starter-{tag}"
        roles = ["admin", "writer"]
        self.admin = mint(org=self.org, namespaces=[self.ns], roles=roles, subject=f"ada-{tag}")
        self.viewer = mint(
            org=self.org, namespaces=[self.ns], roles=["viewer"], subject=f"vic-{tag}"
        )

    def ask(self, op: str, token: str, **body: Any) -> httpx.Response:
        return _post(self.url, token, op, {"org": self.org, "namespace": self.ns, **body})

    def ok(self, op: str, token: str | None = None, **body: Any) -> dict[str, Any]:
        r = self.ask(op, token or self.admin, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:600]}"
        out: dict[str, Any] = r.json()
        return out

    def own(self) -> dict[str, dict[str, Any]]:
        entries = self.ok(LIST, status=None)["entries"]
        return {e["name"]: e for e in entries if e.get("sha256") != "absent"}


def test_any_signed_in_caller_lists_the_starters(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token)
    r = _post(control_plane_url, space.viewer, STARTERS, {"org": space.org})
    assert r.status_code == 200, r.text[:400]
    listed = [(s["name"], s["version"], s["title"], len(s["terms"])) for s in r.json()["starters"]]
    assert listed == [("engineering", 1, "Engineering", 15), ("customer", 1, "Customer", 11)]


def test_a_pending_starter_writes_its_seed_relations_accepted_and_a_bulk_accept_keeps_it(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token)
    plan = space.ok(PLAN, space.viewer, starter="engineering", status="pending")
    assert (plan["version"], plan["totals"]) == ("engineering@1", {"add": 15})
    assert space.ask(APPLY, space.viewer, starter="engineering").status_code == 403
    applied = space.ok(APPLY, starter="engineering", status="pending", expect=plan["expect"])
    assert applied["applied"]["written"] == 15
    assert applied["applied"]["starter"] == "engineering@1"

    own = space.own()
    assert {e["source"] for e in own.values()} == {ENGINEERING}
    pending = sorted(n for n, e in own.items() if e["status"] == "pending")
    assert len(pending) == 13
    for seed in ("caused_by", "member_of"):
        assert (own[seed]["status"], own[seed]["memory_facts"]) == ("accepted", True)
    again = space.ok(PLAN, space.viewer, starter="engineering@1")
    assert set(again["totals"]) <= {"same", "kept"}

    # The bulk Accept: the pending terms as exported, accepted, in one apply.
    exported = json.loads(space.ok("namespace.export_ontology", format="json")["document"])
    terms = [{**t, "status": "accepted"} for t in exported["terms"] if t["name"] in pending]
    body = {
        "document": json.dumps({**exported, "terms": terms}),
        "format": "json",
        "only": [{"kind": t["kind"], "name": t["name"]} for t in terms],
        "keep_source": True,
    }
    accept = space.ok(PLAN, **body)
    done = space.ok(APPLY, **body, expect=accept["expect"])
    assert (done["applied"]["written"], done["applied"]["starter"]) == (13, "engineering@1")
    assert {(e["status"], e["source"]) for e in space.own().values()} == {("accepted", ENGINEERING)}
    # No starter term has usage notes, so none reaches agents.
    pack = space.ok("context.pack", agent="a", query="Which service caused the incident?")
    assert "vocabulary" not in pack["section_meta"]


def test_a_starter_loom_does_not_ship_is_refused(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token)
    r = space.ask(PLAN, space.viewer, starter="engineering@2")
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert (detail["reason"], detail["field"]) == ("starter_unknown", "starter")
    assert space.own() == {}
