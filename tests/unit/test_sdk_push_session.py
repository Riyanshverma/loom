"""A push session runs one turn of a push source on the worker turn protocol.

A scripted server behind the Agent's transport answers the claim, keeps the source's
copies, answers `stored` from them, stores what `put_batch` sends unless a test scripts its
answer or refuses the call whole, and retires what a commit's `absent` observations name.
The TypeScript SDK's `push-session.test.ts` holds the same cases, and one of its own for a
runtime without Web Crypto.
"""

from __future__ import annotations

import base64
import gzip
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from loom import Agent, PushError, PushNotDue, PushResult, PushSession, PushTurnExpired
from loom import push_session as push_module
from loom.errors import NotAppliedError
from loom.push_session import OBSERVATIONS_PER_COMMIT, PUSH_PROFILE_DIGEST, PushDocument


class FakeTurn:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any], str]] = []
        self.copies: dict[str, dict[str, Any]] = {}
        self.features: list[str] | None = ["put_batch", "push_contract"]
        self.claims: list[dict[str, Any]] = []
        self.turn_ends_in_s = 600
        self.full_turn: bool | None = None
        # More of the claimed source, such as its access and permission lag bound.
        self.source: dict[str, Any] = {}
        self.absent_held = 0
        self.put_batch: Callable[[list[str]], list[dict[str, Any]] | None] = lambda ids: None
        # The answer to a put_batch call refused whole, for the ids it sends; None stores.
        self.refuse_call: Callable[[list[str]], httpx.Response | None] = lambda ids: None
        self._asked_full = False

    def ops(self, op: str) -> list[dict[str, Any]]:
        return [body for name, body, _ in self.sent if name == op]

    async def __call__(self, req: httpx.Request) -> httpx.Response:
        op = req.url.path.removeprefix("/v1/")
        body = json.loads(req.content)
        self.sent.append((op, body, req.headers.get("Idempotency-Key", "")))
        if op == "knowledge.source.sync_now":
            self._asked_full = body.get("full") is True
            answer: dict[str, Any] = {"status": "queued"}
        elif op == "knowledge.source.worker.claim":
            answer = self._claim()
        elif op == "knowledge.source.worker.stored":
            answer = self._stored(body)
        elif op == "knowledge.source.worker.put_batch":
            if refusal := self.refuse_call([e["document_id"] for e in body["entries"]]):
                return refusal
            answer = self._put(body)
        elif op == "knowledge.source.worker.commit":
            answer = self._commit(body)
        else:
            answer = {}
        return httpx.Response(200, json=answer, headers={"X-Request-Id": "r1"})

    def _claim(self) -> dict[str, Any]:
        full = self._asked_full if self.full_turn is None else self.full_turn
        answer = (
            self.claims.pop(0)
            if self.claims
            else {
                "status": "claimed",
                "claim": "claim-1",
                "turn_ends_in_s": self.turn_ends_in_s,
                "source": {"namespace": "docs", "name": "pages", "full": full, **self.source},
            }
        )
        if self.features is not None:
            answer = {**answer, "server_features": self.features}
        return answer

    def _stored(self, body: dict[str, Any]) -> dict[str, Any]:
        asked = body.get("document_ids")
        if asked is not None:
            page = [i for i in asked if i in self.copies]
            nxt = ""
        else:
            ids = sorted(i for i in self.copies if i > body.get("after", ""))
            page = ids[:500]
            nxt = page[-1] if len(ids) > 500 else ""
        return {"items": [{"document_id": i, **self.copies[i]} for i in page], "next": nxt}

    def _put(self, body: dict[str, Any]) -> dict[str, Any]:
        entries = body["entries"]
        results = self.put_batch([e["document_id"] for e in entries])
        if results is None:
            results = [{"status": "stored"} for _ in entries]
        for entry, result in zip(entries, results, strict=False):
            if result["status"] == "stored":
                self.copies[entry["document_id"]] = {
                    "revision": entry["revision"],
                    "searchable": True,
                }
        return {"results": results}

    def _commit(self, body: dict[str, Any]) -> dict[str, Any]:
        observed = [o["document_id"] for o in body["observations"]]
        if self.absent_held and observed:
            return {"status": "ok", "retired": 0, "absent_held": self.absent_held}
        for document_id in observed:
            self.copies.pop(document_id, None)
        return {"status": "ok", "retired": len(observed), "absent_held": 0}

    def store(self, ids: list[str], revision: str = "r1") -> None:
        for document_id in ids:
            self.copies[document_id] = {"revision": revision, "searchable": True}


async def _agent(fake: FakeTurn) -> Agent:
    agent = Agent("acme", "docs", "svc", base_url="http://x", api_key="k", coalesce_sets=False)
    await agent.transport._client.aclose()
    agent.transport._client = httpx.AsyncClient(
        base_url="http://x", transport=httpx.MockTransport(fake)
    )
    return agent


def _doc(document_id: str, revision: str = "r1") -> PushDocument:
    return {
        "id": document_id,
        "title": f"Page {document_id}",
        "text": f"the text of {document_id}",
        "revision": revision,
    }


async def test_a_session_claims_by_name_sends_commits_and_retires_in_commits_of_40() -> None:
    fake = FakeTurn()
    fake.store([f"old-{i:02d}" for i in range(45)])
    agent = await _agent(fake)
    async with PushSession(agent, namespace="docs", source="pages", full=True) as push:
        await push.put(_doc("a"))
        await push.put(_doc("b"))
        result = await push.finish()
    assert [op for op, _, _ in fake.sent] == [
        "knowledge.source.sync_now",
        "knowledge.source.worker.claim",
        "knowledge.source.worker.stored",
        "knowledge.source.worker.put_batch",
        "knowledge.source.worker.commit",
        "knowledge.source.worker.stored",
        "knowledge.source.worker.commit",
        "knowledge.source.worker.commit",
        "knowledge.source.worker.commit",
    ]
    claim = fake.ops("knowledge.source.worker.claim")[0]
    assert claim["org"] == "acme" and claim["namespace"] == "docs" and claim["name"] == "pages"
    assert claim["readers"] == ["push"] and claim["profile_digests"] == [PUSH_PROFILE_DIGEST]
    assert fake.ops("knowledge.source.sync_now")[0]["full"] is True
    commits = fake.ops("knowledge.source.worker.commit")
    assert [len(c["observations"]) for c in commits] == [0, OBSERVATIONS_PER_COMMIT, 5, 0]
    assert [c["seq"] for c in commits] == [1, 2, 3, 4]
    done = commits[-1]
    assert done["done"] and done["listing"] == "complete" and done["absence_checked"]
    assert done["claim"] == "claim-1"
    assert {k: done["counts"][k] for k in ("listed", "uploaded", "absent")} == {
        "listed": 2,
        "uploaded": 2,
        "absent": 45,
    }
    assert result == PushResult(status="ok", written=2, retired=45)
    # A push turn has no upstream to pace: no renew, and no budget asked for.
    assert not fake.ops("knowledge.source.worker.renew")
    assert not any("budget_want_rps" in body for _, body, _ in fake.sent)


async def test_a_split_batch_is_halved_until_the_failing_entry_goes_alone() -> None:
    fake = FakeTurn()

    def script(ids: list[str]) -> list[dict[str, Any]] | None:
        if "e07" not in ids:
            return None
        if len(ids) == 1:
            return [{"status": "failed", "error_code": "VALIDATION_FAILED"}]
        return [{"status": "failed", "error_code": "BATCH_SPLIT"}] + [
            {"status": "not_attempted"} for _ in ids[1:]
        ]

    fake.put_batch = script
    agent = await _agent(fake)
    async with PushSession(agent, namespace="docs", source="pages") as push:
        for i in range(16):
            await push.put(_doc(f"e{i:02d}"))
        result = await push.finish()
    calls = [(body, key) for op, body, key in fake.sent if op.endswith(".put_batch")]
    # 16; then the failing half of 8, its halves of 4, 2 and 1; then the other 8.
    assert [len(body["entries"]) for body, _ in calls] == [16, 8, 4, 4, 2, 2, 1, 1, 8]
    assert [key.split(":")[1] for _, key in calls] == [str(n) for n in range(1, 10)]
    assert len({key for _, key in calls}) == len(calls)
    assert result.written == 15
    assert result.refused == {"validation_failed": 1}


async def test_a_split_at_the_last_entry_sends_that_entry_again_alone() -> None:
    """Fails when a batch the server splits at its last entry, as it does once the texts
    before that entry fill the call's bound, ends the session instead of sending that
    entry again alone."""
    fake = FakeTurn()
    answers = [[{"status": "stored"}, {"status": "failed", "error_code": "BATCH_SPLIT"}]]
    fake.put_batch = lambda ids: answers.pop(0) if answers else None
    agent = await _agent(fake)
    async with PushSession(agent, namespace="docs", source="pages") as push:
        await push.put(_doc("a"))
        await push.put(_doc("b"))
        result = await push.finish()
    sent = [
        [e["document_id"] for e in b["entries"]]
        for b in fake.ops("knowledge.source.worker.put_batch")
    ]
    assert sent == [["a", "b"], ["b"]]
    assert (result.written, result.refused, sorted(fake.copies)) == (2, {}, ["a", "b"])


async def test_a_call_refused_whole_is_halved_until_the_entry_at_fault_goes_alone() -> None:
    """Fails when a put_batch call the server refuses whole, for a field of one entry
    that put() does not check or for the request's size, ends the session instead of
    counting that entry and storing the rest."""
    fake = FakeTurn()

    def refuse(ids: list[str]) -> httpx.Response | None:
        if "e05" in ids:
            detail = {"code": "VALIDATION_FAILED", "message": "source_author: too long"}
            return httpx.Response(422, json={"detail": detail})
        if "e09" in ids:
            return httpx.Response(413, text="request entity too large")
        return None

    fake.refuse_call = refuse
    agent = await _agent(fake)
    async with PushSession(agent, namespace="docs", source="pages") as push:
        for i in range(12):
            await push.put(_doc(f"e{i:02d}"))
        result = await push.finish()
    calls = [len(b["entries"]) for b in fake.ops("knowledge.source.worker.put_batch")]
    # 12, its halves of 6, 3 and 1 down to e05 alone; then e09's half of 6, down to it.
    assert calls == [12, 6, 3, 3, 1, 2, 1, 1, 6, 3, 3, 1, 2]
    assert sorted(fake.copies) == [f"e{i:02d}" for i in range(12) if i not in (5, 9)]
    assert (result.status, result.written) == ("ok", 10)
    assert result.refused == {"validation_failed": 1, "too_large": 1}
    done = fake.ops("knowledge.source.worker.commit")[-1]
    assert (done["counts"]["failed"], done["counts"]["too_large"]) == (1, 1)


async def test_a_refused_entry_is_counted_and_the_rest_sent_again_under_the_next_key() -> None:
    fake = FakeTurn()
    failure = {
        "status": "failed",
        "error_code": "VALIDATION_FAILED",
        "reason": "derivation_required",
    }
    answers = [[{"status": "stored"}] * 2 + [failure] + [{"status": "not_attempted"}] * 2]
    fake.put_batch = lambda ids: answers.pop(0) if answers else None
    agent = await _agent(fake)
    async with PushSession(agent, namespace="docs", source="pages") as push:
        for document_id in ("d1", "d2", "d3", "d4", "d5"):
            await push.put(_doc(document_id))
        result = await push.finish()
    calls = [(body, key) for op, body, key in fake.sent if op.endswith(".put_batch")]
    assert [e["document_id"] for e in calls[1][0]["entries"]] == ["d4", "d5"]
    assert len(calls) == 2 and calls[0][1] != calls[1][1]
    assert result.refused == {"derivation_required": 1}
    assert result.written == 4


async def test_a_dependency_outage_ends_the_turn_and_carries_its_wait() -> None:
    fake = FakeTurn()
    fake.put_batch = lambda ids: [
        {"status": "failed", "error_code": "PROVIDER_UNAVAILABLE", "retry_after_s": 30}
    ]
    agent = await _agent(fake)
    with pytest.raises(PushError) as caught:
        async with PushSession(agent, namespace="docs", source="pages") as push:
            await push.put(_doc("a"))
            await push.finish()
    assert caught.value.code == "PROVIDER_UNAVAILABLE"
    assert caught.value.retry_after_s == 30 and caught.value.retryable
    assert caught.value.category == "dependency"
    assert str(caught.value).endswith("run the session again after 30 s")
    last = fake.ops("knowledge.source.worker.commit")[-1]
    assert last["done"] and last["error"] == "internal"


@pytest.mark.parametrize(
    ("entry", "code", "category"),
    [
        ({"error_code": "MODEL_ENDPOINT_INSECURE"}, "MODEL_ENDPOINT_INSECURE", "configuration"),
        (
            {"error_code": "MODEL_ENDPOINT_INSECURE", "retry_after_s": 0},
            "MODEL_ENDPOINT_INSECURE",
            "configuration",
        ),
        ({"error_code": "PUBLICATION_PENDING"}, "PUBLICATION_PENDING", "dependency"),
        # An entry that names no code: the session names the server's own failure.
        ({}, "INTERNAL_ERROR", "internal"),
    ],
)
async def test_a_failed_entry_that_asks_no_wait_ends_the_turn_with_its_code(
    entry: dict[str, Any], code: str, category: str
) -> None:
    """Fails when an entry the server failed with a code and no wait, such as one whose
    embedding call it does not send for its endpoint, is counted and the session goes on,
    the error names a wait, or a code the SDK never resends does not read its category:
    the session raises PushError with the server's code, INTERNAL_ERROR for an entry that
    names none, a wait of 0 and `retryable` false, and ends the turn `internal`."""
    fake = FakeTurn()
    fake.put_batch = lambda ids: [{"status": "failed", **entry}]
    agent = await _agent(fake)
    with pytest.raises(PushError) as caught:
        async with PushSession(agent, namespace="docs", source="pages") as push:
            await push.put(_doc("a"))
            await push.finish()
    assert caught.value.code == code
    assert caught.value.retry_after_s == 0 and not caught.value.retryable
    assert caught.value.category == category
    assert caught.value.documents == 0
    assert str(caught.value).endswith("run the session again")
    last = fake.ops("knowledge.source.worker.commit")[-1]
    assert last["done"] and last["error"] == "internal"


async def _failed_with(entry: dict[str, Any]) -> PushError:
    """The PushError of a session whose one put_batch entry the server failed with `entry`."""
    fake = FakeTurn()
    fake.put_batch = lambda ids: [{"status": "failed", **entry}]
    agent = await _agent(fake)
    with pytest.raises(PushError) as caught:
        async with PushSession(agent, namespace="docs", source="pages") as push:
            await push.put(_doc("a"))
            await push.finish()
    return caught.value


@pytest.mark.parametrize(
    ("entry", "category", "retryable"),
    [
        # Codes the SDK's own rule would read `internal`.
        ({"error_code": "LEGAL_HOLD", "category": "input", "retryable": False}, "input", False),
        (
            {"error_code": "PROVIDER_REFUSED", "category": "configuration", "retryable": False},
            "configuration",
            False,
        ),
        # The server's class wins over the wait, which alone reads `dependency`.
        (
            {
                "error_code": "MODEL_CALL_DEFERRED",
                "retry_after_s": 3,
                "category": "capacity",
                "retryable": True,
            },
            "capacity",
            True,
        ),
        (
            {
                "error_code": "PROVIDER_REFUSED",
                "retry_after_s": 30,
                "category": "dependency",
                "retryable": True,
            },
            "dependency",
            True,
        ),
        # A class with no `retryable` is not retryable, whatever the wait alone would read.
        (
            {"error_code": "MODEL_CALL_DEFERRED", "retry_after_s": 3, "category": "capacity"},
            "capacity",
            False,
        ),
    ],
    ids=["hold", "refused", "deferred", "key-missing", "no-retryable"],
)
async def test_a_failed_entry_the_server_classed_ends_the_turn_with_that_class(
    entry: dict[str, Any], category: str, retryable: bool
) -> None:
    """Fails when the PushError of an entry the server failed with a `category` reads the
    SDK's own class of its code or its wait instead of the entry's `category` and
    `retryable`."""
    err = await _failed_with(entry)
    assert (err.code, err.category, err.retryable) == (entry["error_code"], category, retryable)
    assert err.retry_after_s == entry.get("retry_after_s", 0)


@pytest.mark.parametrize(
    ("entry", "category", "retryable"),
    [
        # A server one version older sends no class: the wait decides, then the code.
        ({"error_code": "PROVIDER_UNAVAILABLE", "retry_after_s": 30}, "dependency", True),
        ({"error_code": "PROVIDER_UNAVAILABLE", "retry_after_s": -5}, "internal", False),
        ({"error_code": "MODEL_ENDPOINT_INSECURE", "retry_after_s": -5}, "configuration", False),
        ({"error_code": "LEGAL_HOLD"}, "internal", False),
        ({"error_code": "CLAIM_LOST"}, "dependency", True),
        # An empty category is no class, and neither is a word that names no category.
        ({"error_code": "LEGAL_HOLD", "category": "", "retryable": True}, "internal", False),
        ({"error_code": "LEGAL_HOLD", "category": "novel", "retryable": True}, "internal", False),
    ],
    ids=["wait", "negative", "negative-listed", "other", "claim-lost", "empty", "unknown"],
)
async def test_a_failed_entry_the_server_did_not_class_is_classed_by_the_sdk(
    entry: dict[str, Any], category: str, retryable: bool
) -> None:
    """Fails when the PushError of an entry that carries no `category` reads `dependency`
    for a wait that is not above 0, is retryable without one, or takes `retryable` from an
    entry whose `category` names none."""
    err = await _failed_with(entry)
    assert (err.category, err.retryable) == (category, retryable)
    assert ("after" in str(err)) is (entry.get("retry_after_s", 0) > 0)


async def test_a_call_refused_for_a_lost_claim_ends_the_turn_to_run_again() -> None:
    """Fails when a turn call the server refuses with CLAIM_LOST raises a PushError that
    reads as Loom's fault or as not retryable: its message says to run the session again."""
    fake = FakeTurn()
    detail = {"code": "CLAIM_LOST", "message": "the turn ended"}
    fake.refuse_call = lambda ids: httpx.Response(409, json={"detail": detail})
    agent = await _agent(fake)
    with pytest.raises(PushError) as caught:
        async with PushSession(agent, namespace="docs", source="pages") as push:
            await push.put(_doc("a"))
            await push.finish()
    assert (caught.value.code, caught.value.category, caught.value.retryable) == (
        "CLAIM_LOST",
        "dependency",
        True,
    )
    assert str(caught.value).endswith("run the session again")


async def test_an_entry_failed_for_a_lost_claim_ends_the_turn_as_a_refused_call_does() -> None:
    """Fails when an entry the server failed with CLAIM_LOST takes the entry's class,
    `input` and not retryable (the class of the call, which cannot pass again), where a
    call refused for a lost claim is `dependency` and retryable: both messages say to run
    the session again."""
    lost = {"error_code": "CLAIM_LOST", "category": "input", "retryable": False}
    err = await _failed_with(lost)
    assert (err.code, err.category, err.retryable) == ("CLAIM_LOST", "dependency", True)
    assert str(err).endswith("run the session again")


async def test_kept_documents_are_named_without_being_sent_and_none_retires() -> None:
    fake = FakeTurn()
    kept = [f"k{i}" for i in range(1000)]
    changed = [f"c{i}" for i in range(10)]
    fake.store(kept)
    fake.store(changed, "r1")
    agent = await _agent(fake)
    async with PushSession(agent, namespace="docs", source="pages", full=True) as push:
        await push.keep(kept)
        for document_id in changed:
            await push.put(_doc(document_id, "r2"))
        result = await push.finish()
    sent = [
        e["document_id"]
        for b in fake.ops("knowledge.source.worker.put_batch")
        for e in b["entries"]
    ]
    assert sent == changed
    assert not [o for c in fake.ops("knowledge.source.worker.commit") for o in c["observations"]]
    assert (result.status, result.written, result.unchanged, result.retired) == ("ok", 10, 1000, 0)
    assert len(fake.copies) == 1010


async def test_keep_belongs_to_a_full_session() -> None:
    agent = await _agent(FakeTurn())
    async with PushSession(agent, namespace="docs", source="pages") as push:
        with pytest.raises(ValueError, match="full session"):
            await push.keep(["a"])


async def test_absent_observations_stop_once_the_share_guard_holds_them() -> None:
    fake = FakeTurn()
    fake.store([f"p{i:03d}" for i in range(100)])
    fake.absent_held = 90
    agent = await _agent(fake)
    async with PushSession(agent, namespace="docs", source="pages", full=True) as push:
        await push.keep([f"p{i:03d}" for i in range(10)])
        result = await push.finish()
    commits = fake.ops("knowledge.source.worker.commit")
    assert len([c for c in commits if c["observations"]]) == 1
    assert (result.status, result.absent_held, result.retired) == ("held", 90, 0)


async def test_an_older_server_ends_the_claimed_turn_and_refuses_the_session() -> None:
    fake = FakeTurn()
    fake.features = None
    agent = await _agent(fake)
    with pytest.raises(NotAppliedError) as caught:
        async with PushSession(agent, namespace="docs", source="pages"):
            pass
    assert caught.value.fields == ("push_contract",)
    [commit] = fake.ops("knowledge.source.worker.commit")
    assert (commit["seq"], commit["done"], commit["listing"]) == (1, True, "partial")


async def test_an_exception_ends_the_turn_with_an_error() -> None:
    fake = FakeTurn()
    agent = await _agent(fake)
    with pytest.raises(RuntimeError, match="export failed"):
        async with PushSession(agent, namespace="docs", source="pages") as push:
            await push.put(_doc("a"))
            raise RuntimeError("the owner's export failed")
    assert not fake.ops("knowledge.source.worker.put_batch")
    [commit] = fake.ops("knowledge.source.worker.commit")
    assert commit["done"] and commit["error"] == "internal"


async def test_an_unfinished_session_whose_last_send_fails_ends_the_turn_with_an_error() -> None:
    """Fails when leaving the session without finish() sends what is buffered, that send
    fails, and the turn is left to run out instead of ending with an error."""
    fake = FakeTurn()
    fake.put_batch = lambda ids: [
        {"status": "failed", "error_code": "PROVIDER_UNAVAILABLE", "retry_after_s": 30}
    ]
    agent = await _agent(fake)
    with pytest.raises(PushError) as caught:
        async with PushSession(agent, namespace="docs", source="pages") as push:
            await push.put(_doc("a"))
    assert caught.value.code == "PROVIDER_UNAVAILABLE"
    [commit] = fake.ops("knowledge.source.worker.commit")
    assert commit["done"] and commit["error"] == "internal"


async def test_a_call_the_turn_has_no_time_for_names_the_way_through() -> None:
    fake = FakeTurn()
    fake.turn_ends_in_s = 20
    agent = await _agent(fake)
    with pytest.raises(PushTurnExpired) as caught:
        async with PushSession(agent, namespace="docs", source="pages") as push:
            await push.put(_doc("a"))
            await push.finish()
    message = str(caught.value)
    assert "a turn lasts 20 s" in message
    assert "knowledge_source_sync_max_pass_seconds" in message and "keep()" in message
    assert (caught.value.category, caught.value.retryable) == ("input", False)
    [commit] = fake.ops("knowledge.source.worker.commit")
    assert commit["error"] == "internal"


async def test_a_source_not_due_is_claimed_again_after_the_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeTurn()
    fake.claims = [{"status": "none", "retry_after_s": 15} for _ in range(4)]
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(push_module, "_sleep", sleep)
    agent = await _agent(fake)
    with pytest.raises(PushNotDue) as caught:
        async with PushSession(agent, namespace="docs", source="pages"):
            pass
    assert caught.value.retry_after_s == 15
    assert (caught.value.category, caught.value.retryable) == ("dependency", True)
    assert waits == [15, 15, 15]
    assert len(fake.ops("knowledge.source.worker.claim")) == 4


async def test_a_stored_answer_that_repeats_its_page_ends_the_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `stored` answer that names the page just read as the next one is read
    again without end, instead of raising PushError (UNREADABLE) and ending the turn."""
    fake = FakeTurn()
    monkeypatch.setattr(fake, "_stored", lambda body: {"items": [], "next": "page-2"})
    agent = await _agent(fake)
    with pytest.raises(PushError) as caught:
        async with PushSession(agent, namespace="docs", source="pages", full=True) as push:
            await push.keep(["a"])
            await push.finish()
    assert caught.value.code == "UNREADABLE"
    assert (caught.value.category, caught.value.retryable) == ("internal", False)
    assert len(fake.ops("knowledge.source.worker.stored")) == 2
    assert fake.ops("knowledge.source.worker.commit")[-1]["error"] == "internal"


@pytest.mark.parametrize(
    ("answer", "max_wait_s", "waits", "retry_after_s"),
    [
        # The sync interval: the source is not one the caller may claim, or a turn runs.
        ({"status": "none", "retry_after_s": 900}, 60, [], 900),
        ({"status": "none", "retry_after_s": 15}, 20, [15], 15),
        # Only a person ends the wait: no claim is sent again, and nothing says when.
        (
            {
                "status": "none",
                "retry_after_s": 900,
                "attention": [
                    {"namespace": "docs", "name": "pages", "status": "blocked", "reason": "x"}
                ],
            },
            60,
            [],
            0,
        ),
    ],
)
async def test_a_session_waits_for_its_turn_no_longer_than_it_may(
    monkeypatch: pytest.MonkeyPatch,
    answer: dict[str, Any],
    max_wait_s: float,
    waits: list[float],
    retry_after_s: float,
) -> None:
    """Fails when a session sleeps a wait past `max_wait_s`, or any wait for a source the
    claim answer says waits for a person, instead of raising PushNotDue at once: a
    dependency to wait out with a wait, and the source's configuration, which only a
    person changes, with none."""
    fake = FakeTurn()
    fake.claims = [dict(answer) for _ in range(4)]
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(push_module, "_sleep", sleep)
    agent = await _agent(fake)
    with pytest.raises(PushNotDue) as caught:
        async with PushSession(agent, namespace="docs", source="pages", max_wait_s=max_wait_s):
            pass
    assert slept == waits
    assert caught.value.retry_after_s == retry_after_s
    assert caught.value.retryable is (retry_after_s > 0)
    assert caught.value.category == ("dependency" if retry_after_s > 0 else "configuration")
    assert len(fake.ops("knowledge.source.worker.claim")) == len(waits) + 1
    if "attention" in answer:
        assert "waits for a person: blocked (x)" in str(caught.value)


async def test_a_turn_that_is_not_full_ends_when_a_full_one_was_asked_for() -> None:
    """The turn started with a plain request that still waited: its empty listing answers
    that request, so the next session's full request is the one that waits, and the error
    says the session can be run again."""
    fake = FakeTurn()
    fake.full_turn = False
    fake.store(["old"])
    agent = await _agent(fake)
    with pytest.raises(PushError, match="not full") as caught:
        async with PushSession(agent, namespace="docs", source="pages", full=True):
            pass
    assert (caught.value.code, caught.value.category, caught.value.retryable) == (
        "PUSH_FAILED",
        "dependency",
        True,
    )
    [commit] = fake.ops("knowledge.source.worker.commit")
    assert (commit["done"], commit["listing"], commit["observations"]) == (True, "complete", [])
    assert "absence_checked" not in commit and "old" in fake.copies


async def test_a_full_session_that_names_no_document_retires_nothing_and_says_so() -> None:
    fake = FakeTurn()
    fake.store(["old"])
    agent = await _agent(fake)
    with pytest.raises(PushError) as caught:
        async with PushSession(agent, namespace="docs", source="pages", full=True) as push:
            await push.finish()
    assert caught.value.code == "EMPTY_LISTING" and "names no document" in str(caught.value)
    assert (caught.value.category, caught.value.retryable) == ("input", False)
    [commit] = fake.ops("knowledge.source.worker.commit")
    assert (commit["done"], commit["listing"], commit["observations"]) == (True, "partial", [])
    assert "old" in fake.copies


async def test_the_last_commit_is_sent_however_little_of_the_turn_is_left() -> None:
    """Fails when a session whose work is done ends its turn failed because less than the
    margin is left, instead of sending the commit that ends it."""
    fake = FakeTurn()
    fake.turn_ends_in_s = 20
    agent = await _agent(fake)
    async with PushSession(agent, namespace="docs", source="pages") as push:
        result = await push.finish()
    assert result.status == "ok"
    [commit] = fake.ops("knowledge.source.worker.commit")
    assert (commit["done"], commit["listing"], commit["error"]) == (True, "complete", "")


async def test_a_mirrored_copy_whose_list_is_due_is_sent_again() -> None:
    """Fails when a mirrored copy at the document's revision whose access list is older
    than half the source's permission lag bound counts unchanged instead of being sent with
    the document's list, when a copy with a fresh list is sent, or when keep() hides such a
    copy instead of answering it for put()."""
    fake = FakeTurn()
    fake.source = {"access": "mirrored", "permission_lag_bound_s": 3600}
    now = datetime.now(UTC)
    fresh = (now - timedelta(minutes=10)).isoformat()
    stale = (now - timedelta(minutes=40)).isoformat()
    for document_id, checked_at in (
        ("fresh", fresh),
        ("stale", stale),
        ("kept-fresh", fresh),
        ("kept-stale", stale),
        ("kept-unread", ""),
    ):
        fake.copies[document_id] = {
            "revision": "r1",
            "searchable": True,
            "access_checked_at": checked_at,
        }
    access = {"emails": ["a@example.com"], "checked_at": now.isoformat()}
    agent = await _agent(fake)
    async with PushSession(agent, namespace="docs", source="pages", full=True) as push:
        due = await push.keep(["kept-fresh", "kept-stale", "kept-unread"])
        assert due == ["kept-stale", "kept-unread"]
        with pytest.raises(ValueError, match="once"):
            await push.put({**_doc("kept-fresh"), "access": access})
        for document_id in ("fresh", "stale", "kept-stale"):
            await push.put({**_doc(document_id), "access": access})
        result = await push.finish()
    sent = [
        e["document_id"]
        for b in fake.ops("knowledge.source.worker.put_batch")
        for e in b["entries"]
    ]
    assert sent == ["stale", "kept-stale"]
    assert (result.written, result.unchanged, result.retired) == (2, 2, 0)


async def test_an_incremental_session_ends_a_full_turn_partial() -> None:
    """A full request still waits, so the turn is full: the incremental session's listing
    names only what it sent, and must not stand as the source's full listing."""
    fake = FakeTurn()
    fake.full_turn = True
    fake.store(["old"])
    agent = await _agent(fake)
    async with PushSession(agent, namespace="docs", source="pages") as push:
        await push.put(_doc("a"))
        result = await push.finish()
    assert (result.status, result.written, result.retired) == ("ok", 1, 0)
    done = fake.ops("knowledge.source.worker.commit")[-1]
    assert (done["done"], done["listing"], done["observations"]) == (True, "partial", [])
    assert "absence_checked" not in done and "old" in fake.copies


async def test_a_long_text_goes_as_gzip_and_the_optional_fields_under_their_wire_names() -> None:
    fake = FakeTurn()
    text = "x" * (70 * 1024)
    agent = await _agent(fake)
    async with PushSession(agent, namespace="docs", source="pages") as push:
        await push.put(
            {
                **_doc("long"),
                "text": text,
                "link": "https://docs.example.com/long",
                "author": "Ada",
                "labels": [],
                "access": {"emails": ["a@example.com"], "checked_at": "2026-01-02T03:04:05Z"},
            }
        )
        await push.finish()
    [entry] = fake.ops("knowledge.source.worker.put_batch")[0]["entries"]
    assert entry["payload_encoding"] == "gzip"
    assert gzip.decompress(base64.b64decode(entry["payload"])).decode() == text
    assert entry["source_link"] == "https://docs.example.com/long"
    assert entry["source_author"] == "Ada" and entry["labels"] == []
    assert entry["access"]["emails"] == ["a@example.com"]


async def test_a_document_put_refuses_keeps_its_copy_in_a_full_session() -> None:
    """Fails when a document whose put() raises for a field the wire refuses goes unnamed,
    so the full session retires its stored copy, or is not counted refused."""
    fake = FakeTurn()
    fake.store(["a", "b"])
    agent = await _agent(fake)
    async with PushSession(agent, namespace="docs", source="pages", full=True) as push:
        with pytest.raises(ValueError, match="tags"):
            await push.put({**_doc("a"), "tags": [f"t{i}" for i in range(33)]})
        with pytest.raises(ValueError, match="id"):
            await push.put({**_doc("x"), "id": ""})
        await push.put(_doc("b", "r2"))
        result = await push.finish()
    assert "a" in fake.copies
    assert (result.written, result.retired, result.refused) == (1, 0, {"validation_failed": 1})
    done = fake.ops("knowledge.source.worker.commit")[-1]
    assert (done["counts"]["listed"], done["counts"]["failed"]) == (2, 1)


async def test_a_document_is_put_once_a_session() -> None:
    agent = await _agent(FakeTurn())
    async with PushSession(agent, namespace="docs", source="pages") as push:
        await push.put(_doc("a"))
        with pytest.raises(ValueError, match="once"):
            await push.put(_doc("a"))


def test_a_push_error_carries_what_its_keywords_name_and_push_failed_by_default() -> None:
    named = PushError(
        "the provider is down",
        code="PROVIDER_UNAVAILABLE",
        retry_after_s=30,
        documents=3,
        request_id="req-1",
    )
    assert (named.code, named.retry_after_s, named.documents, named.request_id) == (
        "PROVIDER_UNAVAILABLE",
        30,
        3,
        "req-1",
    )
    assert (named.category, named.retryable) == ("dependency", True)
    bare = PushError("stopped")
    assert (bare.code, bare.retry_after_s, bare.documents, bare.request_id) == (
        "PUSH_FAILED",
        0,
        0,
        "",
    )
    # The default code is the SDK's for a turn to run again.
    assert (bare.category, bare.retryable) == ("dependency", True)


@pytest.mark.parametrize(
    ("error", "category", "retryable"),
    [
        (PushError("no document", code="EMPTY_LISTING"), "input", False),
        (PushTurnExpired("no time"), "input", False),
        (PushNotDue("waits for a person"), "configuration", False),
        (PushNotDue("a turn runs", retry_after_s=15), "dependency", True),
        (PushError("the turn ended", code="CLAIM_LOST"), "dependency", True),
        (PushError("not full"), "dependency", True),
        (PushError("no answer", code="UNREADABLE"), "internal", False),
        # A code the SDK never resends keeps its category; any other code is `internal`.
        (PushError("plain HTTP", code="MODEL_ENDPOINT_INSECURE"), "configuration", False),
        (PushError("committed", code="PUBLICATION_PENDING"), "dependency", False),
        (PushError("held", code="LEGAL_HOLD"), "internal", False),
        # A wait above 0 is a dependency to wait out, whatever the code.
        (PushError("no document", code="EMPTY_LISTING", retry_after_s=5), "dependency", True),
        (PushTurnExpired("no time", retry_after_s=0.5), "dependency", True),
        # A wait that is not above 0 is none.
        (PushError("down", code="PROVIDER_UNAVAILABLE", retry_after_s=-1), "internal", False),
        (PushNotDue("waits for a person", retry_after_s=-1), "configuration", False),
    ],
)
def test_a_push_error_is_classed_by_its_wait_then_its_code(
    error: PushError, category: str, retryable: bool
) -> None:
    """Fails when a PushError reads `dependency` for a wait that is not above 0, or
    `internal`, Loom's fault, for a code the SDK raises itself."""
    assert (error.category, error.retryable) == (category, retryable)
