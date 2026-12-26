"""In a namespace that is the caller's own, a writer keeps, drops and reopens the session
memories it wrote (captures: proposals extracted from one of its sessions), and nothing
else; in a namespace that is not its own it decides nothing.

A capture is written here with `memory.set(proposed=true)` from a session, with a
`conversation:` trace, which stores it `extracted`. On a server without sign-in every
namespace is the caller's own; with sign-in on, a namespace registered by an
administrator is no writer's own. Skips without LOOM_BASE_URL."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from server.memory.domain import memory_stage
from server.settings import settings
from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

TAGS = ["topic:deploys", "source_role:assistant", "decision:proposed"]

needs_own = pytest.mark.skipif(
    settings.auth_actually_required(),
    reason="every namespace is the caller's own only on a server without sign-in",
)
needs_sign_in = pytest.mark.skipif(
    not settings.auth_actually_required(),
    reason="on a server without sign-in every namespace is the caller's own",
)


class _Space:
    """A fresh org and namespace, and a token for each writer in it."""

    def __init__(self, base: str, mint: Callable[..., str]) -> None:
        self.base = base
        self.org = unique_org("proposals-own")
        self.scope = {"org": self.org, "namespace": f"own-{uuid.uuid4().hex[:8]}"}
        self.mint = mint
        self.agent = self.token("sa:agent")
        self.other = self.token("sa:other")
        self.admin = self.token("admin", role="admin", person=True)

    def token(self, subject: str, *, role: str = "writer", person: bool = False) -> str:
        return self.mint(
            org=self.org,
            namespaces=[self.scope["namespace"]],
            roles=[role],
            subject=subject,
            is_service_account=not person,
        )

    def post(self, op: str, body: dict[str, Any], token: str) -> httpx.Response:
        with httpx.Client(base_url=self.base, timeout=60) as client:
            headers = {"Authorization": f"Bearer {token}"}
            return client.post(f"/v1/{op}", json={**self.scope, **body}, headers=headers)

    def call(self, op: str, body: dict[str, Any], token: str) -> dict[str, Any]:
        r = self.post(op, body, token)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        answer: dict[str, Any] = r.json()
        return answer

    def propose(self, key: str, text: str, token: str, *, capture: bool = True) -> str:
        """A proposal under `key`: a capture of session `s1`, or one for the whole
        namespace. Returns its content hash."""
        body: dict[str, Any] = {"agent": "a", "memory_key": key, "value": text, "proposed": True}
        body["tags"] = TAGS
        body["labels"] = []
        if capture:
            body.update(session_id="s1", source_trace="conversation:t1")
        wrote = self.call("memory.set", body, token)
        assert wrote["status"] == "proposed", wrote
        return str(wrote["content_sha256"])

    def decide(self, decision: str, hashes: dict[str, str], token: str) -> httpx.Response:
        body = {"memory_keys": list(hashes), "decision": decision, "approved_sha256": hashes}
        return self.post("memory.proposal_decide", body, token)

    def mine(self, token: str, **more: Any) -> dict[str, Any]:
        return self.call("memory.proposals", {"mine": True, **more}, token)

    def head(self, key: str, token: str, session: str = "s1") -> dict[str, Any]:
        return self.call(
            "memory.get", {"agent": "a", "memory_key": key, "session_id": session}, token
        )


@pytest.fixture()
def space(control_plane_url: str, mint_test_token: Callable[..., str]) -> _Space:
    return _Space(control_plane_url, mint_test_token)


def _codes(r: httpx.Response) -> dict[str, str]:
    assert r.status_code == 200, r.text[:400]
    return {x["memory_key"]: x["code"] for x in r.json()["results"]}


@needs_own
def test_a_writer_keeps_drops_and_reopens_its_captures(space: _Space) -> None:
    """Fails when a writer cannot decide the captures it wrote where the namespace is its
    own, when its keep attests or leaves the capture undecided, when `mine` lists a row
    it may not decide, or when it decides another writer's row or a namespace-wide
    proposal."""
    kept = space.propose("kept", "Deploys run on Tuesdays", space.agent)
    dropped = space.propose("dropped", "Standup moves to ten", space.agent)
    plain = space.propose("plain", "The release is frozen", space.agent, capture=False)
    theirs = space.propose("theirs", "Lunch is at noon", space.other)

    def listed() -> dict[str, Any] | None:
        page = space.mine(space.agent)
        return page if page["total"] == 2 else None

    page = wait_until(listed, max_wait=15, description="the writer's captures to be listed")
    assert sorted(p["memory_key"] for p in page["proposals"]) == ["dropped", "kept"]
    adopted = memory_stage.adopted_tags(TAGS, roles=("user",))
    assert all(p["kept_tags"] == adopted for p in page["proposals"]), page
    assert space.mine(space.agent, count_only=True)["total"] == 2

    others = space.decide("accept", {"plain": plain, "theirs": theirs}, space.agent)
    assert _codes(others) == {"plain": "not_writer", "theirs": "not_writer"}
    assert _codes(space.decide("accept", {"kept": kept}, space.agent)) == {"kept": ""}
    assert _codes(space.decide("reject", {"dropped": dropped}, space.agent)) == {"dropped": ""}
    row = space.head("kept", space.agent)
    assert (row["status"], row["verified_by"]) == ("active", "")
    assert sorted(row["tags"]) == sorted(adopted)
    assert space.head("dropped", space.agent)["status"] == "rejected"

    pending = space.decide("reopen", {"kept": kept}, space.agent)
    assert _codes(pending) == {"kept": "not_rejected"}
    assert _codes(space.decide("reopen", {"dropped": dropped}, space.agent)) == {"dropped": ""}
    assert space.head("dropped", space.agent)["status"] == "proposed"


@needs_own
def test_mine_is_bound_to_its_caller(space: _Space) -> None:
    """Fails when another writer pages a `mine` listing with the first writer's cursor."""
    for n in range(3):
        space.propose(f"k{n}", f"Fact number {n}", space.agent)
    wait_until(
        lambda: space.mine(space.agent)["total"] == 3 or None,
        max_wait=15,
        description="the captures to be listed",
    )
    first = space.mine(space.agent, limit=1)
    assert first["next_cursor"], first
    r = space.post(
        "memory.proposals", {"mine": True, "limit": 1, "cursor": first["next_cursor"]}, space.other
    )
    assert r.status_code == 422, r.text[:400]


@needs_sign_in
@pytest.mark.parametrize("decision", ["accept", "reject", "reopen"])
def test_a_writer_decides_nothing_in_a_shared_namespace(space: _Space, decision: str) -> None:
    """Fails when a writer's decision on its own capture, in a namespace that is not its
    own, is anything but one 403."""
    sha = space.propose("k", "Deploys run on Tuesdays", space.agent)
    if decision == "reopen":
        assert _codes(space.decide("reject", {"k": sha}, space.admin)) == {"k": ""}
    r = space.decide(decision, {"k": sha}, space.agent)
    assert (r.status_code, r.json()["detail"]["code"]) == (403, "AUTH_INSUFFICIENT"), r.text
