"""Stewardship of a labelled memory over HTTP, on a server that enforces auth: bot x
reads restricted `r1` under a run and writes `summary` into `c`, so the row is stored in
`c`'s derived shadow with the label `[r1]`, and an admin of both puts it under
stewardship. A viewer of both lists the item; a viewer of `c` alone, whom `memory.get`
answers `found: false`, is listed no item and no count of it, `stewardship.get` answers
`found: false`, an admin of `c` alone is answered as for a key nobody holds, writing
nothing, and a person writing in `c` alone is answered as for an item not under
stewardship (docs/architecture/stewardship.md#how-a-state-is-derived). All of it holds
once x deletes the memory, whose tombstone carries the label. The audit rows of the
assign and of a review, which name the key, are listed by `audit.list` to the viewer of
both and not to the viewer of `c` alone (docs/architecture/labels.md#audit-rows-of-labelled-rows).
The server must enforce auth to assign labels."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

VALUE = "The r1 incident review names three follow-ups for the platform team."


class _World:
    """One org with a restricted namespace `r1` and a target `c`, each name tagged so
    runs never share them."""

    def __init__(self, base: str, mint: Any) -> None:
        tag = uuid.uuid4().hex[:6]
        self.base, self.mint = base, mint
        self.org = unique_org("steward-label")
        self.r1, self.c = f"r1-{tag}", f"c-{tag}"
        with httpx.Client(base_url=base, timeout=30.0) as c:
            unsigned = {"org": self.org, "namespace": self.c, "memory_key": "k"}
            if c.post("/v1/memory.get", json=unsigned).status_code != 401:
                pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")

    def token(self, *namespaces: str, role: str = "writer", subject: str = "") -> str:
        name = subject or f"sa:steward-label-{uuid.uuid4().hex[:6]}"
        return str(self.mint(org=self.org, namespaces=list(namespaces), roles=[role], subject=name))

    def post(self, token: str, op: str, body: dict[str, Any], run: str = "") -> httpx.Response:
        headers = {"Authorization": f"Bearer {token}"}
        if run:
            headers["X-Loom-Run-Id"] = run
        with httpx.Client(base_url=self.base, timeout=60.0) as c:
            return c.post(f"/v1/{op}", json={"org": self.org, **body}, headers=headers)

    def ok(self, token: str, op: str, body: dict[str, Any], run: str = "") -> dict[str, Any]:
        r = self.post(token, op, body, run)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    def target(self, key: str) -> dict[str, str]:
        return {"namespace": self.c, "target_kind": "memory", "target_key": key, "agent": "x"}

    def listed(self, token: str) -> tuple[list[str], int]:
        out = self.ok(token, "stewardship.list", {"namespace": self.c})
        return sorted(i["target_key"] for i in out["items"]), int(out["counts"]["total"])

    def stewardship_rows(self, token: str) -> set[tuple[str, str]]:
        """The (event, target key) of each stewardship audit row of `c` the caller lists."""
        out = self.ok(token, "audit.list", {"namespace": self.c, "limit": 200})
        subjects = [(r["event_type"], json.loads(r["subject"])) for r in out["rows"]]
        return {
            (event, str(s.get("target_key")))
            for event, s in subjects
            if event.startswith("stewardship.")
        }

    def labelled_summary(self, key: str = "summary") -> str:
        """Bot x's summary in `c`, written in a run that read `r1`, so it is stored in
        `c`'s derived shadow with the label `[r1]`; and `plain`, which every reader of `c`
        reads. Answers x's token."""
        x = self.token(self.r1, self.c, subject=f"sa:x-{uuid.uuid4().hex[:6]}")
        incident = {"namespace": self.r1, "agent": "x", "memory_key": "incident"}
        self.ok(x, "memory.set", {**incident, "value": VALUE, "labels": []})
        run = f"run-{uuid.uuid4().hex[:10]}"
        self.ok(x, "run.begin", {"namespace": self.c, "agent": "x", "run_id": run, "goal": "sum"})
        assert self.ok(x, "memory.get", incident, run)["found"] is True
        summary = {"namespace": self.c, "agent": "x", "memory_key": key, "value": VALUE}
        assert self.ok(x, "memory.set", summary, run)["input_namespaces"] == [self.r1]
        plain = {
            "namespace": self.c,
            "agent": "x",
            "memory_key": "plain",
            "value": f"Plain {uuid.uuid4()}.",
            "labels": [],
        }
        assert self.ok(self.token(self.c), "memory.set", plain)["input_namespaces"] == []
        return x

    def hidden_from_c(self) -> None:
        """What a caller of `c` alone is answered about `summary`, each the same as for
        `absent`, a key nobody holds and nobody assigned."""
        only_c = self.token(self.c, role="viewer")
        got = {"namespace": self.c, "agent": "x", "memory_key": "summary"}
        assert self.ok(only_c, "memory.get", got)["found"] is False
        assert self.listed(only_c) == (["plain"], 1)
        for key in ("summary", "absent"):
            told = self.ok(only_c, "stewardship.get", self.target(key))
            answer = (told["found"], told.get("item"), told.get("reviews", []))
            assert answer == (False, None, []), told
        c_admin = self.token(self.c, role="admin", subject=f"lead-{uuid.uuid4().hex[:6]}")
        person: str = self.mint(
            org=self.org,
            namespaces=[self.c],
            roles=["writer"],
            subject=f"ana-{uuid.uuid4().hex[:6]}@loom.test",
            is_service_account=False,
        )
        for key in ("summary", "absent"):
            body = {**self.target(key), "review_every_days": 60}
            r = self.post(c_admin, "stewardship.assign", body)
            assert r.status_code == 404 and f"no live memory {key} in" in r.text, r.text[:300]
            review = {**self.target(key), "result": "confirmed", "if_match_sha256": "0" * 64}
            r = self.post(person, "stewardship.review", review)
            refused = f"{key} is not under stewardship"
            assert r.status_code == 422 and refused in r.text, r.text[:300]


@pytest.mark.slow
def test_a_finding_cites_a_shared_memory_only_for_readers_of_its_sources(
    control_plane_url: str, mint_test_token: Any
) -> None:
    w = _World(control_plane_url, mint_test_token)
    key = "summaries/" + uuid.uuid4().hex
    w.labelled_summary(key)
    admin = w.token(w.c, w.r1, role="admin")
    body = {"namespace": w.c, "sample_limit": 3}
    report = w.ok(admin, "namespace.audit", body)
    finding = next(f for f in report["findings"] if f["code"] == "hash_keys")
    assert finding["count"] == 1
    assert [s["memory_key"] for s in finding["samples"]] == [key]
    assert finding["samples_complete"]
    (cited,) = finding["evidence"]
    assert cited["memory_key"] == key
    assert cited["memory_id"] == finding["samples"][0]["memory_id"]

    restricted = w.ok(w.token(w.c, role="admin"), "namespace.audit", body)
    assert all(f["code"] != "hash_keys" or f["count"] == 0 for f in restricted["findings"])
    assert key not in str(restricted)


@pytest.mark.slow
def test_a_labelled_memorys_item_is_listed_only_to_readers_of_its_label(
    control_plane_url: str, mint_test_token: Any
) -> None:
    w = _World(control_plane_url, mint_test_token)
    x = w.labelled_summary()

    admin = w.token(w.c, w.r1, role="admin", subject=f"lead-{uuid.uuid4().hex[:6]}")
    for key in ("summary", "plain"):
        w.ok(admin, "stewardship.assign", {**w.target(key), "review_every_days": 90})
    assert w.listed(w.token(w.c, w.r1, role="viewer")) == (["plain", "summary"], 2)

    w.hidden_from_c()
    item = w.ok(admin, "stewardship.get", w.target("summary"))["item"]
    assert (item["review_every_days"], item["state"]) == (90, "never_reviewed")

    gone = w.ok(x, "memory.delete", {"namespace": w.c, "agent": "x", "memory_key": "summary"})
    assert gone["tombstoned"] is True, gone
    w.hidden_from_c()
    item = w.ok(admin, "stewardship.get", w.target("summary"))["item"]
    assert (item["review_every_days"], item["state"]) == (90, "missing")
    assert w.listed(w.token(w.c, w.r1, role="viewer")) == (["plain", "summary"], 2)


@pytest.mark.slow
@pytest.mark.parametrize("result", ["needs_evidence", "confirmed"])
def test_the_audit_rows_of_an_assign_and_a_review_of_a_labelled_memory_go_only_to_its_readers(
    control_plane_url: str, mint_test_token: Any, result: str
) -> None:
    """An admin of both puts `summary` and `plain` under stewardship, and a person who
    writes both reviews each. Every audit row names its key: a viewer of both lists the
    four, and a viewer of `c` alone lists those of `plain` and none of `summary`."""
    w = _World(control_plane_url, mint_test_token)
    w.labelled_summary()
    admin = w.token(w.c, w.r1, role="admin", subject=f"lead-{uuid.uuid4().hex[:6]}")
    person: str = w.mint(
        org=w.org,
        namespaces=[w.c, w.r1],
        roles=["writer"],
        subject=f"ana-{uuid.uuid4().hex[:6]}@loom.test",
        is_service_account=False,
    )
    for key in ("summary", "plain"):
        w.ok(admin, "stewardship.assign", {**w.target(key), "review_every_days": 90})
        read = {"namespace": w.c, "agent": "x", "memory_key": key}
        sha = w.ok(person, "memory.get", read)["content_sha256"]
        review = {**w.target(key), "result": result, "if_match_sha256": sha}
        w.ok(person, "stewardship.review", review)
        if result == "confirmed":
            assert w.ok(admin, "stewardship.get", w.target(key))["item"]["state"] == "current"
            assert w.ok(person, "memory.get", read)["verification"] == "human"
    rows = {
        (event, key)
        for event in ("stewardship.assign", "stewardship.review")
        for key in ("summary", "plain")
    }
    both = w.token(w.c, w.r1, role="viewer")
    wait_until(
        lambda: rows <= w.stewardship_rows(both),
        max_wait=60.0,
        description="the stewardship audit rows listed",
    )
    alone = w.stewardship_rows(w.token(w.c, role="viewer"))
    assert alone == {r for r in rows if r[1] == "plain"}, alone
