"""An assistant answer for an audience checks each tool result's label before its model
reads it, against a live server with auth on and the assistant on its offline provider,
whose host context searches the answer's set before the model's one turn.

An answer for a group, or for a person named by address, reads the results of its
searches: each echoes the audience as the answer's token spells it and labels its items
for it, so the answer's coverage counts nothing withheld for the audience, and nothing of
a collection only the asker reads, or of another org's document with its own marker,
reaches any surface. A collection whose settings carry a default label, which the group
reads, is labelled `labelled` and read as the group by the search: its result is
withheld whole and counted under `coverage.withheld.audience`, and the same answer to the
asker alone counts none.

The test asks questions, so it runs only where `LOOM_TEST_ASSISTANT_OFFLINE=1` states
that the server's assistant answers with its offline provider
(`LOOM_ASSISTANT_PROVIDER=fake`), as `test_assistant_answer_set.py` runs.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration._audience_world import OTHER, PHRASE, audience_world
from tests.integration._eventually import acl_change_adopted, wait_until
from tests.integration._resources import auth_on_sync, past_rate_limit_sync, unique_org

OFFLINE_SWITCH = "LOOM_TEST_ASSISTANT_OFFLINE"
QUESTION = "What changed in the quarterly renewal plan this week?"
# One grant cache TTL (`grant_cache_ttl_seconds`) and the reads after it: every replica
# reads a new label setting by then.
_ADOPTED_S = float(os.environ.get("LOOM_GRANT_CACHE_TTL_SECONDS", "10")) + 50.0


@pytest.fixture(autouse=True)
def _offline_assistant(control_plane_url: str) -> None:
    if os.environ.get(OFFLINE_SWITCH) != "1":
        pytest.skip(
            f"asks the assistant a question: set {OFFLINE_SWITCH}=1 for a server whose "
            "assistant answers with its offline provider (LOOM_ASSISTANT_PROVIDER=fake)"
        )
    if not auth_on_sync(control_plane_url):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")


def _session(mint: Callable[..., str], org: str, subject: str, *roles: str) -> str:
    """A signed-in session of the person `subject`: pinned to no user, so an audience may
    narrow its reads, first-party, so an org admin's own authority holds on it
    (`authz.org_wide_admin`), and long enough for an answer."""
    return mint(
        org=org,
        namespaces=["*"],
        roles=list(roles),
        subject=subject,
        is_service_account=False,
        session_id=uuid.uuid4().hex,
        first_party=True,
        ttl_seconds=1800,
    )


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return past_rate_limit_sync(
        lambda: httpx.post(
            f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=120
        )
    )


def _ok(base: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _post(base, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    return dict(r.json())


def _ask(
    base: str, token: str, org: str, home: str, named: list[str], audience: str | None
) -> httpx.Response:
    body = {"org": org, "namespace": home, "question": QUESTION, "namespaces": named}
    if audience is not None:
        body["audience"] = audience
    r = _post(base, token, "assistant.ask", body)
    assert r.status_code == 200, r.text[:400]
    return r


def _withheld(answer: httpx.Response) -> int | None:
    """What the answer's coverage counts withheld for its audience; None for nothing."""
    coverage = answer.json().get("coverage") or {}
    return (coverage.get("withheld") or {}).get("audience")


def test_an_answer_for_a_group_or_a_person_reads_what_its_audience_reads(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """ana asks from K, naming S, which only she reads, and P, which everyone reads, for
    the group `g` and for `bob` by address; both read K and P. Another org holds a
    document of its own with a marker and the same words."""
    world = audience_world(control_plane_url, mint_test_token, ch_client)
    other_org, marker = unique_org("sink-other"), f"zqsink{uuid.uuid4().hex[:10]}"
    holder = _session(mint_test_token, other_org, "ana", "writer")
    other = f"col-sink-{uuid.uuid4().hex[:6]}"
    _ok(control_plane_url, holder, "collection.create", {"org": other_org, "namespace": other})
    acl_change_adopted()
    doc = {"org": other_org, "namespace": other, "source_uri": "doc/plan"}
    _ok(control_plane_url, holder, "knowledge.upsert", {**doc, "content": f"{marker} {PHRASE}"})

    group, person = f"group:{world.group}", f"user:{OTHER}@example.com"
    for audience in (group, person):
        answer = _ask(
            control_plane_url, world.token, world.org, world.k, [world.s, world.p], audience
        )
        out = answer.json()
        assert (out["audience"], out["namespaces_read"]) == (audience, [world.k, world.p]), out
        # Each result echoed the audience as the answer's token spells it, and labelled
        # its items for it: nothing was withheld for the audience.
        assert _withheld(answer) is None, out.get("coverage")
        leaked = [h for h in (world.s, world.words[world.s], other, marker) if h in answer.text]
        assert not leaked, f"the answer for {audience} names {leaked}"


@pytest.mark.slow
def test_a_labelled_collection_the_group_reads_never_reaches_its_answer(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """ana made K and L and granted both to the group `g`; L's settings carry a default
    label naming K. The group reads K, so the gate admits L for it and the search names
    L's document by the group, but its label set is not on the result: the result is
    withheld. The answer to ana alone reads it."""
    org, tag = unique_org("sink-labelled"), uuid.uuid4().hex[:6]
    k, labelled, group = f"col-k-{tag}", f"col-l-{tag}", f"g{tag}"
    asker = _session(mint_test_token, org, "ana", "org_admin", "admin", "writer")
    idp = mint_test_token(org=org, namespaces=["*"], roles=["org_admin"], subject="sink-idp")
    scim = httpx.post(
        f"{control_plane_url}/scim/v2/Groups",
        json={"externalId": group, "members": [{"value": OTHER}]},
        headers={"Authorization": f"Bearer {idp}"},
        timeout=30,
    )
    assert scim.status_code == 201, scim.text[:400]
    for namespace in (k, labelled):
        _ok(control_plane_url, asker, "collection.create", {"org": org, "namespace": namespace})
        share = {"org": org, "namespace": namespace, "subject": f"group:{group}", "role": "viewer"}
        _ok(control_plane_url, asker, "grants.create", share)
    acl_change_adopted()
    marker = f"zqsink{uuid.uuid4().hex[:10]}"
    for namespace, word in ((k, f"zqsink{uuid.uuid4().hex[:10]}"), (labelled, marker)):
        doc = {"org": org, "namespace": namespace, "source_uri": f"doc/{tag}"}
        _ok(control_plane_url, asker, "knowledge.upsert", {**doc, "content": f"{word} {PHRASE}"})

    change = {"org": org, "namespace": labelled, "default_label": [k]}
    dry = _post(control_plane_url, asker, "collection.settings_set", {**change, "dry_run": True})
    if dry.status_code == 503 and (dry.json().get("detail") or {}).get("reason") == (
        "rollout_incomplete"
    ):
        pytest.skip("a replica a release behind refuses label changes")
    assert dry.status_code == 200, dry.text[:400]
    sha = dry.json()["label_preview"]["preview_sha256"]
    _ok(control_plane_url, asker, "collection.settings_set", {**change, "preview_sha256": sha})

    def withheld() -> httpx.Response | None:
        answer = _ask(control_plane_url, asker, org, k, [labelled], f"group:{group}")
        return answer if (_withheld(answer) or 0) >= 1 else None

    answer = wait_until(withheld, max_wait=_ADOPTED_S, interval=2, description="L withheld")
    assert answer.json()["namespaces_read"] == [k, labelled], answer.text[:400]
    assert marker not in answer.text
    alone = _ask(control_plane_url, asker, org, k, [labelled], None)
    assert alone.json()["namespaces_read"] == [k, labelled], alone.text[:400]
    assert _withheld(alone) is None, alone.json().get("coverage")
