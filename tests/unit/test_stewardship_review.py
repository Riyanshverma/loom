"""stewardship.review over an in-memory table and one memory row: who may record a
review, which content it binds, what a confirm and a correction request write through
the verify handler, and what a refusal leaves unwritten. The verify handler is the real
one, writing to a row held in memory; the server runs the same calls in
tests/integration/test_stewardship.py."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.auth import authz
from server.core.datetimes import as_aware_utc, naive_utc_now
from server.core.errors import (
    AuthInsufficientError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import served_content_sha256
from server.memory.api.models_crud import MemoryVerifyInput
from server.memory.api.models_stewardship import (
    StewardshipAssignInput,
    StewardshipItem,
    StewardshipReviewInput,
    StewardshipReviewOutput,
)
from server.memory.api.ops_stewardship import stewardship_review
from server.memory.app import stewardship as app
from server.memory.app import verify as mv
from server.memory.domain import trust
from server.memory.store import MemoryRow, build_memory_version_row
from server.memory.store import stewardship as store
from server.operations.base import Role
from tests.unit import test_stewardship_documents as documents
from tests.unit.principals import acting_as, principal
from tests.unit.single_user import NOT_LOCAL, NOT_THE_USER, from_peer, serve
from tests.unit.test_memory_verify import _row, past_expiry
from tests.unit.test_stewardship_assign import ANA, BO, NS, ORG, Postgres, _get, _World
from tests.unit.test_stewardship_assign import world as world  # the table and the grants
from tests.unit.test_stewardship_documents import library as library  # the documents

KEY = "glossary/sla"
TEXT = "An SLA is the response time we promise a customer."


class _Memory:
    """The one memory row the item names, as the strong read and the verify handler see
    it: an insert of a version row replaces the head, and `log` keeps the order of the
    writes to the memory and to the stewardship table."""

    def __init__(self, world: _World) -> None:
        self.row: MemoryRow | None = _row(
            org=ORG, namespace=NS, agent="-", memory_key=KEY, value=TEXT, version=100
        )
        self.world = world
        self.log: list[str] = []
        self.fail_insert = False

    @property
    def sha(self) -> str:
        assert self.row is not None
        return served_content_sha256(self.row.value)

    def edit(self, value: str) -> None:
        assert self.row is not None
        self.row = self.row.model_copy(update={"value": value, "version": self.row.version + 1})

    async def get_by_key(self, identity: Any, key: str, **kw: Any) -> MemoryRow | None:
        assert kw.get("strong") and kw.get("fresh")
        shared = (identity.user_id, identity.session_id) == ("-", "-")
        if self.row is None or not shared or key != self.row.memory_key:
            return None
        # As the store's keyed read: a row past its expiry is hidden from a read that
        # asks for none.
        hidden = not kw.get("include_expired", True) and past_expiry(self.row)
        return None if hidden else self.row

    async def live_revisions(self, org: str, ns: str, **_: Any) -> list[dict[str, Any]]:
        if self.row is None:
            return []
        return [
            {
                "agent": "-",
                "user_id": "-",
                "session_id": "-",
                "memory_key": KEY,
                "status": "active",
                "hash_withheld": "",
                "content_sha256": self.sha,
                "version": self.row.version,
            }
        ]

    async def query_all(self, sql: str, *_: Any, **__: Any) -> list[dict[str, Any]]:
        # The verify handler's fence reads the head's versions before it inserts over them;
        # the refusal policy read, which uses PREWHERE too, lists nothing.
        if "PREWHERE" not in sql or "loom.memory_refusals" in sql or self.row is None:
            return []
        return [build_memory_version_row(self.row)]

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        assert table == "loom.memory" and self.row is not None
        if self.fail_insert:
            raise RuntimeError("the memory insert failed")
        (new,) = rows
        self.row = self.row.model_copy(
            update={
                "version": new["version"],
                "verified_by": new["verified_by"],
                "verified_at": new["verified_at"],
                "verified_sha256": new["verified_sha256"],
            }
        )
        self.log.append("revoke" if not new["verified_by"] else "attest")

    @property
    def verification(self) -> str:
        assert self.row is not None
        return trust.verification_state(self.row.verified_by, self.row.verified_sha256, self.sha)


@pytest.fixture
def memory(world: _World, monkeypatch: pytest.MonkeyPatch) -> _Memory:
    from server.memory import store as memory_repo

    m = _Memory(world)

    async def plain(org: str, ns: str) -> bool:
        return False

    async def no_grant(org: str, ns: str, subject: str) -> Role | None:
        return None

    async def insert_event(row: dict[str, Any], **kw: Any) -> None:
        await world.insert_event(row, **kw)
        m.log.append(row["event"])

    monkeypatch.setattr(memory_repo, "get_by_key", m.get_by_key)
    monkeypatch.setattr(app, "live_revisions", m.live_revisions)
    monkeypatch.setattr(store, "insert_event", insert_event)
    monkeypatch.setattr(mv, "get_client", lambda: m)
    monkeypatch.setattr(mv, "_schedule_mirror", lambda *a, **k: None)
    monkeypatch.setattr(authz, "may_be_restricted", plain)
    monkeypatch.setattr(authz, "_lookup_grant", no_grant)
    return m


def _person(subject: str = ANA, role: str = "writer") -> Any:
    return principal(role, org=ORG, namespaces=(NS,), subject=subject, service_account=False)


@pytest.fixture
def as_ana() -> Iterator[None]:
    """Ana is signed in as a person who can write the namespace."""
    with acting_as(_person()):
        yield


async def _assign(**fields: Any) -> None:
    fields = {"steward": ANA, "review_every_days": 90, **fields}
    await app.handle_stewardship_assign(
        StewardshipAssignInput(
            org=ORG, namespace=NS, target_kind="memory", target_key=KEY, **fields
        )
    )


async def _review(sha: str, result: str = "confirmed", **over: Any) -> StewardshipItem:
    fields = {"target_kind": "memory", "target_key": KEY, **over}
    out = await app.handle_stewardship_review(
        StewardshipReviewInput(org=ORG, namespace=NS, result=result, if_match_sha256=sha, **fields)
    )
    assert isinstance(out, StewardshipReviewOutput)
    return out.item


def _reviews(world: _World) -> list[dict[str, Any]]:
    return [r for r in world.rows if r["event"] == "review"]


@pytest.mark.usefixtures("as_ana")
async def test_a_review_of_an_older_hash_is_refused_with_the_current_hash(
    world: _World, memory: _Memory
) -> None:
    """The content was edited after the reviewer read it: the answer is a 409 that
    carries the live hash outside its message, and neither an attestation nor a review
    is written, for a confirm and for a correction request alike."""
    await _assign()
    read = memory.sha
    memory.edit("An SLA is the uptime we promise a customer.")
    for result in ("confirmed", "correction_requested", "needs_evidence"):
        with pytest.raises(PreconditionFailedError) as refused:
            await _review(read, result)
        assert refused.value.message == (
            "the content changed since it was read; read it again and review what it says"
        )
        assert refused.value.extra == {"current_sha256": memory.sha}
    assert memory.log == ["assign"] and _reviews(world) == []
    assert memory.verification == "none"
    # The hash the 409 carried records the review of the content as it is now.
    assert (await _review(memory.sha)).state == "current"


@pytest.mark.usefixtures("as_ana")
async def test_expired_content_cannot_be_marked_for_correction_before_verification(
    world: _World,
    memory: _Memory,
) -> None:
    await _assign()
    assert memory.row is not None
    memory.row = memory.row.model_copy(
        update={"expires_at": naive_utc_now() - timedelta(seconds=1)}
    )
    with pytest.raises(ValidationError, match="unavailable for review"):
        await _review(memory.sha, "correction_requested")
    assert not _reviews(world)


@pytest.mark.usefixtures("as_ana")
@pytest.mark.parametrize("result", ["confirmed", "correction_requested"])
async def test_a_review_that_would_write_to_a_memory_past_its_expiry_is_refused(
    world: _World, memory: _Memory, result: str
) -> None:
    """A memory past its expiry takes no attestation and no revoke: a confirm of it, and
    another result on one that holds a live attestation, answer the refusal of an item
    that cannot be reviewed, and no review row follows."""
    await _assign()
    if result != "confirmed":
        await _review(memory.sha)  # the attestation the result would remove
    assert memory.row is not None
    memory.row = memory.row.model_copy(
        update={"expires_at": naive_utc_now() - timedelta(seconds=1)}
    )
    before = (list(memory.log), list(_reviews(world)), memory.verification)
    with pytest.raises(ValidationError) as refused:
        await _review(memory.sha, result)
    assert refused.value.message == f"{KEY} is unavailable for review"
    assert (memory.log, _reviews(world), memory.verification) == before
    assert before[0] == (["assign"] if result == "confirmed" else ["assign", "attest", "review"])


async def test_a_service_account_cannot_review(world: _World, memory: _Memory) -> None:
    """A review says a person read the text: a service account that can write the
    namespace and a call with no principal both answer 403 and write nothing."""
    await _assign()
    bot = principal("admin", org=ORG, namespaces=(NS,), subject="sa:ci-bot")
    for caller in (bot, None):
        with acting_as(caller), pytest.raises(AuthInsufficientError) as refused:
            await _review(memory.sha)
        assert refused.value.message == "A review needs an authenticated person."
        assert refused.value.status_code == 403
    assert memory.log == ["assign"] and memory.verification == "none"


async def test_a_viewer_named_steward_cannot_review(world: _World, memory: _Memory) -> None:
    """Being named the steward grants nothing: the op needs the writer role, the gate
    refuses a steward who only reads the namespace, and the handler never reads the
    steward to decide who may review. A writer who is not the steward records one."""
    await _assign(steward=ANA)
    assert stewardship_review.required_role == Role.WRITER
    assert stewardship_review.audit and stewardship_review.idempotent
    with pytest.raises(PermissionError):
        await authz.check_authorized(
            _person(ANA, "viewer"), stewardship_review.required_role, org=ORG, namespace=NS
        )
    await authz.check_authorized(
        _person(BO), stewardship_review.required_role, org=ORG, namespace=NS
    )
    with acting_as(_person(BO)):
        item = await _review(memory.sha)
    assert item.steward == ANA and item.last_review is not None
    assert item.last_review.reviewed_by == f"human:{BO}"


@pytest.mark.usefixtures("as_ana")
async def test_a_confirm_attests_through_the_verify_handler_then_records(
    world: _World, memory: _Memory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A confirm calls the verify handler with the hash the reviewer read, and the
    review row is written after the attestation: the memory reads verified by the
    reviewer, and the item reads current with its next review one interval ahead."""
    calls: list[MemoryVerifyInput] = []
    real = app.handle_memory_verify

    async def recorded(input: MemoryVerifyInput) -> Any:
        calls.append(input)
        return await real(input)

    monkeypatch.setattr(app, "handle_memory_verify", recorded)
    await _assign()
    item = await _review(memory.sha)
    (call,) = calls
    assert (call.memory_key, call.agent, call.user_id, call.session_id) == (KEY, "-", "-", "-")
    assert (call.if_match_sha256, call.revoke) == (memory.sha, False)
    assert memory.log == ["assign", "attest", "review"]
    assert memory.row is not None and memory.row.verified_by == f"human:{ANA}"
    assert memory.verification == "human"
    (row,) = _reviews(world)
    assert (row["result"], row["sha256"], row["actor"]) == ("confirmed", memory.sha, f"human:{ANA}")
    assert item.state == "current" and item.last_review is not None
    assert item.last_review.result == "confirmed"
    assert item.next_review_at == item.last_review.reviewed_at + timedelta(days=90)
    assert "actor" not in StewardshipReviewInput.model_fields


@pytest.mark.usefixtures("as_ana")
async def test_a_failed_attestation_records_no_review(world: _World, memory: _Memory) -> None:
    """The memory write fails under the confirm: no review row follows it, so the item
    never reads current over content nobody attested."""
    await _assign()
    memory.fail_insert = True
    with pytest.raises(RuntimeError, match="the memory insert failed"):
        await _review(memory.sha)
    assert memory.log == ["assign"] and _reviews(world) == []
    assert memory.verification == "none"
    listed = await app.handle_stewardship_list(app.StewardshipListInput(org=ORG, namespace=NS))
    assert [i.state for i in listed.items] == ["never_reviewed"]


@pytest.mark.usefixtures("as_ana")
async def test_a_failed_review_insert_leaves_the_attestation_for_the_retry(
    world: _World, memory: _Memory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review row fails after the attestation landed: the item still reads as not
    reviewed, and the retry attests again, dated now as every confirm is, and appends
    the review."""
    await _assign()
    recorded = store.insert_event

    async def failing(row: dict[str, Any], **kw: Any) -> None:
        raise RuntimeError("the review insert failed")

    monkeypatch.setattr(store, "insert_event", failing)
    with pytest.raises(RuntimeError, match="the review insert failed"):
        await _review(memory.sha)
    assert memory.log == ["assign", "attest"] and _reviews(world) == []
    monkeypatch.setattr(store, "insert_event", recorded)
    assert (await _review(memory.sha)).state == "current"
    assert memory.log == ["assign", "attest", "attest", "review"]


@pytest.mark.usefixtures("as_ana")
async def test_a_recorded_review_answers_without_another_read(
    world: _World, memory: _Memory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing is read after the review row is written, so a call that recorded its
    review cannot fail and be retried into a second row: with the memory revised under
    every later read of its head, the answer is still the item of the row written."""
    await _assign()
    recorded = store.insert_event

    async def unsettled(org: str, ns: str, **kw: Any) -> list[dict[str, Any]]:
        return [{**r, "content_sha256": ""} for r in await memory.live_revisions(org, ns, **kw)]

    async def then_revised(row: dict[str, Any], **kw: Any) -> None:
        await recorded(row, **kw)
        monkeypatch.setattr(app, "live_revisions", unsettled)

    monkeypatch.setattr(store, "insert_event", then_revised)
    item = await _review(memory.sha)
    (row,) = _reviews(world)
    assert item.state == "current" and item.last_review is not None
    assert item.last_review.model_dump() == {
        "reviewed_by": f"human:{ANA}",
        "reviewed_at": as_aware_utc(row["at"]),
        "result": "confirmed",
        "target_version": row["target_version"],
        "target_version_text": str(row["target_version"]),
        "target_revision": None,
    }
    assert item.next_review_at == as_aware_utc(row["at"] + timedelta(days=90))
    # The read this call no longer makes: the next reader is asked to retry.
    with pytest.raises(OverloadedError, match="changed while its state was read"):
        await _get()


@pytest.mark.usefixtures("as_ana")
@pytest.mark.parametrize("result", ["confirmed", "correction_requested", "needs_evidence"])
async def test_a_review_answers_the_item_the_next_get_reads(
    world: _World, memory: _Memory, result: str
) -> None:
    """The answer is built from the row the call wrote and the head it reviewed: it is
    the item `stewardship.get` serves next, field for field, with a fallback steward
    named and after an earlier review by someone else."""
    await _assign(steward="group:platform")
    await app.handle_stewardship_assign(
        StewardshipAssignInput(org=ORG, namespace=NS, target_kind="namespace", steward=BO)
    )
    world.groups["platform"] = []
    with acting_as(_person(BO)):
        await _review(memory.sha, "needs_evidence")
    item = await _review(memory.sha, result)
    read = await _get()
    assert read.item == item
    assert (item.problem, item.responsible) == ("group_inactive", BO)
    assert item.last_review is not None and item.last_review.reviewed_by == f"human:{ANA}"
    assert [r.reviewed_by for r in read.reviews] == [f"human:{ANA}", f"human:{BO}"]


@pytest.mark.usefixtures("as_ana")
@pytest.mark.parametrize("result", ["correction_requested", "needs_evidence"])
async def test_a_correction_request_removes_the_attestation_of_the_reviewed_hash(
    world: _World, memory: _Memory, result: str
) -> None:
    """A memory must not read verified while its newest review asks for a correction:
    the live attestation of the reviewed content is revoked before the review is
    recorded. Content nobody attested takes no memory write at all."""
    await _assign()
    await _review(memory.sha)
    assert memory.verification == "human"
    item = await _review(memory.sha, result)
    assert memory.log == ["assign", "attest", "review", "revoke", "review"]
    assert memory.verification == "none" and item.state == result
    assert item.next_review_at is None
    again = await _review(memory.sha, result)
    assert memory.log[-2:] == ["review", "review"] and again.state == result


@pytest.mark.usefixtures("as_ana")
async def test_a_correction_request_changes_no_value(world: _World, memory: _Memory) -> None:
    """A review holds no text and rewrites nothing: after a correction request, with and
    without an attestation to remove, the memory holds the value and the hash it held."""
    await _assign()
    assert memory.row is not None
    value, sha = memory.row.value, memory.sha
    await _review(sha, "correction_requested")
    await _review(sha)
    await _review(sha, "correction_requested")
    assert memory.row.value == value and memory.sha == sha
    assert "value" not in StewardshipReviewInput.model_fields
    assert not {"note", "comment", "text"} & set(StewardshipReviewInput.model_fields)


@pytest.mark.usefixtures("as_ana")
async def test_a_review_names_the_version_that_holds_the_content(
    world: _World, memory: _Memory
) -> None:
    """`target_version` is the version the attestation or the revoke wrote, else the
    head's: the live version straight after the review, as a number and as the exact
    decimal string a JavaScript caller reads."""
    await _assign()
    assert memory.row is not None
    untouched = memory.row.version
    first = await _review(memory.sha, "needs_evidence")
    assert first.last_review is not None and first.last_review.target_version == untouched
    confirmed = await _review(memory.sha)
    revoked = await _review(memory.sha, "correction_requested")
    for item in (confirmed, revoked):
        assert item.last_review is not None
        assert item.last_review.target_version > untouched
        assert item.last_review.target_version_text == str(item.last_review.target_version)
    assert revoked.last_review is not None
    assert revoked.last_review.target_version == memory.row.version
    assert [r["target_version"] for r in _reviews(world)] == sorted(
        r["target_version"] for r in _reviews(world)
    )


@pytest.mark.usefixtures("as_ana")
async def test_a_verify_outside_a_review_leaves_the_item_due(
    world: _World, memory: _Memory
) -> None:
    """Verifying a memory and reviewing it are two acts: memory.verify alone records no
    review, and removing the verification afterwards does not undo a review."""
    await _assign()
    verify = MemoryVerifyInput(org=ORG, namespace=NS, memory_key=KEY, if_match_sha256=memory.sha)
    assert (await mv.handle_memory_verify(verify)).verification == "human"
    read = await app.handle_stewardship_get(
        app.StewardshipGetInput(org=ORG, namespace=NS, target_kind="memory", target_key=KEY)
    )
    assert read.item is not None and read.item.state == "never_reviewed"
    assert read.reviews == [] and _reviews(world) == []
    assert (await _review(memory.sha)).state == "current"
    await mv.handle_memory_verify(verify.model_copy(update={"revoke": True}))
    assert memory.verification == "none"
    after = await app.handle_stewardship_get(
        app.StewardshipGetInput(org=ORG, namespace=NS, target_kind="memory", target_key=KEY)
    )
    assert after.item is not None and after.item.state == "current"
    assert [(r.result, r.of_current_content) for r in after.reviews] == [("confirmed", True)]


@pytest.mark.usefixtures("as_ana")
async def test_a_later_review_wins_over_a_faster_clock(world: _World, memory: _Memory) -> None:
    """A review another replica stamped ahead of this clock does not outrank the next
    one: the new row is stamped one millisecond after the target's newest review, so the
    list and the get read the later verdict."""
    await _assign()
    ahead = datetime.now() + timedelta(days=2)
    await world.insert_event(
        store.review_row(
            ORG,
            NS,
            ("memory", KEY, "-"),
            at=ahead,
            result="confirmed",
            sha256=memory.sha,
            target_version=100,
            target_revision=-1,
            actor=f"human:{BO}",
        )
    )
    item = await _review(memory.sha, "correction_requested")
    assert _reviews(world)[-1]["at"] == ahead + timedelta(milliseconds=1)
    assert item.state == "correction_requested" and item.last_review is not None
    assert item.last_review.reviewed_by == f"human:{ANA}"
    listed = await app.handle_stewardship_list(app.StewardshipListInput(org=ORG, namespace=NS))
    assert [i.state for i in listed.items] == ["correction_requested"]


@pytest.mark.usefixtures("as_ana")
@pytest.mark.parametrize(
    ("setup", "message"),
    [
        ({}, "glossary/sla is not under stewardship; a namespace admin assigns a review"),
        ({"ended": True}, "glossary/sla is not under stewardship"),
        ({"gone": True}, "glossary/sla is unavailable for review"),
    ],
)
async def test_a_review_needs_an_item_under_stewardship_with_a_reviewable_head(
    world: _World, memory: _Memory, setup: dict[str, bool], message: str
) -> None:
    """An item nobody assigned, one whose stewardship ended and one whose memory is gone
    each answer 422 in the words of the case, and nothing is written."""
    sha = memory.sha
    if setup:
        await _assign()
    if setup.get("ended"):
        await _assign(steward="", review_every_days=0)
    if setup.get("gone"):
        memory.row = None
    written = list(memory.log)
    with pytest.raises(ValidationError) as refused:
        await _review(sha)
    assert message in refused.value.message
    assert memory.log == written and _reviews(world) == []


@pytest.mark.usefixtures("as_ana")
async def test_a_review_of_a_head_clickhouse_trails_asks_for_a_retry(
    world: _World, memory: _Memory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority another review's attestation commits after this
    call's wait for ClickHouse began, so ClickHouse serves no row for the live memory.
    The call answers a retryable 503, never the 422 of a memory that is gone, and writes
    nothing."""
    await _assign()
    postgres = Postgres(monkeypatch, KEY)
    postgres.published = 7
    with pytest.raises(OverloadedError, match="changed while its state was read") as retry:
        await _review(memory.sha)
    assert retry.value.status_code == 503 and retry.value.extra["retry_after_s"] == 1
    assert memory.log == ["assign"] and _reviews(world) == []
    assert memory.verification == "none"


@pytest.mark.usefixtures("as_ana")
async def test_the_namespace_takes_no_review_and_a_hash_is_64_hex(memory: _Memory) -> None:
    with pytest.raises(ValidationError, match="a review is of a memory"):
        await _review(memory.sha, target_kind="namespace", target_key="")
    for bad in ("", "abc", memory.sha.upper(), memory.sha + "0"):
        with pytest.raises(ValueError, match="if_match_sha256"):
            StewardshipReviewInput(
                org=ORG,
                namespace=NS,
                target_kind="memory",
                target_key=KEY,
                result="confirmed",
                if_match_sha256=bad,
            )


@pytest.mark.usefixtures("as_ana")
async def test_a_review_refuses_while_a_replica_predates_the_table(
    world: _World, memory: _Memory
) -> None:
    """An older replica's erasure has no step for the rows, so a review is refused as an
    assignment is, before the memory is attested."""
    await _assign()
    world.fleet = app.STEWARDSHIP_MIGRATION - 1
    with pytest.raises(OverloadedError, match="not every replica records stewardship"):
        await _review(memory.sha)
    assert memory.log == ["assign"] and memory.verification == "none"


async def test_the_local_single_user_reviews_as_you(
    world: _World, memory: _Memory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the one user of a single-user server only this machine reaches cannot
    review from the HTTP transport, or when the review or the attestation it makes does
    not name the user."""
    with acting_as(_person(role="admin")):
        await _assign()
    serve(monkeypatch)
    with acting_as(None), from_peer():
        item = await _review(memory.sha)
    assert memory.log == ["assign", "attest", "review"]
    assert memory.row is not None and memory.row.verified_by == "human:you"
    (row,) = _reviews(world)
    assert (row["result"], row["sha256"], row["actor"]) == ("confirmed", memory.sha, "human:you")
    assert item.last_review is not None and item.last_review.reviewed_by == "human:you"


@pytest.mark.parametrize(
    ("posture", "peer"),
    [*((p, "127.0.0.1") for p in NOT_LOCAL), *(("local", h) for h in NOT_THE_USER.values())],
)
async def test_no_single_user_review_elsewhere(
    world: _World, memory: _Memory, monkeypatch: pytest.MonkeyPatch, posture: str, peer: str
) -> None:
    """Fails when a call without a token reviews on a server others can reach or with
    sign-in on, or from another host or the MCP transport of a local one."""
    with acting_as(_person(role="admin")):
        await _assign()
    serve(monkeypatch, **NOT_LOCAL.get(posture, {}))
    with acting_as(None), from_peer(peer), pytest.raises(AuthInsufficientError) as refused:
        await _review(memory.sha)
    assert refused.value.message == "A review needs an authenticated person."
    assert memory.log == ["assign"] and memory.verification == "none"


async def test_mine_lists_the_local_single_users_items(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `mine` on a local single-user server lists nothing for a call without
    a token, or lists the single user's items on any other server."""
    from server.auth import aliases

    async def spellings(org: str, subject: str) -> list[str]:
        return [subject]

    monkeypatch.setattr(aliases, "subject_aliases", spellings)
    serve(monkeypatch)
    with acting_as(None):
        assert await app.caller_spellings(ORG) == frozenset({"you"})
        serve(monkeypatch, bind_host="0.0.0.0")
        assert await app.caller_spellings(ORG) == frozenset()


@pytest.mark.usefixtures("as_ana")
async def test_a_document_review_stores_the_revision_it_read(
    world: _World, library: documents._Library
) -> None:
    """A document's review row holds the revision of the row that held the text, beside
    its row version, and the wire serves it on `last_review` and on each row of the
    history. It fails when the review stores the row version, or nothing, in its place."""
    sha = library.write(revision=4)
    await documents._assign()
    item = await documents._review(sha)
    (row,) = _reviews(world)
    assert (row["target_version"], row["target_revision"]) == (2, 4)
    assert item.last_review is not None and item.last_review.target_revision == 4
    read = await documents._get()
    assert [r.target_revision for r in read.reviews] == [4]
    (listed,) = await documents._listed()
    assert listed.last_review is not None and listed.last_review.target_revision == 4


@pytest.mark.usefixtures("as_ana")
async def test_a_memory_review_stores_no_revision(world: _World, memory: _Memory) -> None:
    """A memory has no revision: its review row stores -1, the wire serves null, and no
    read of the item carries the flag. It fails when a memory's version is stored as a
    revision, which a confirm's own attestation write would then outdate."""
    await _assign()
    item = await _review(memory.sha)
    (row,) = _reviews(world)
    assert row["target_revision"] == -1
    assert item.last_review is not None and item.last_review.target_revision is None
    assert item.rewritten_since_review is False
    read = await _get()
    assert read.item is not None and read.item.rewritten_since_review is False
    assert [r.target_revision for r in read.reviews] == [None]


@pytest.mark.usefixtures("as_ana")
async def test_a_review_just_recorded_answers_not_rewritten(
    world: _World, library: documents._Library
) -> None:
    """The review handler answers from the head whose revision it stored, so the item
    of a review just recorded never says the text was stored again since it. A later
    write of the same words says so on every read and changes neither the state nor
    the next date; the next review clears it; an edit that carries the revision (a tag
    edit) leaves it clear."""
    sha = library.write(revision=1)
    await documents._assign()
    first = await documents._review(sha)
    assert first.rewritten_since_review is False and first.state == "current"

    respaced = documents.TEXT.replace("\n", "\n\n")
    assert library.write(content=respaced, revision=2) == sha
    read = await documents._get()
    assert read.item is not None and read.item.rewritten_since_review is True
    assert (read.item.state, read.item.next_review_at) == ("current", first.next_review_at)
    assert [r.of_current_content for r in read.reviews] == [True]
    (listed,) = await documents._listed()
    # Only the list counts a document's open drafts, to a writer.
    assert listed.open_drafts == 0
    assert listed.model_copy(update={"open_drafts": None}) == read.item

    again = await documents._review(sha, "needs_evidence")
    assert again.rewritten_since_review is False
    assert again.last_review is not None and again.last_review.target_revision == 2
    assert (await documents._get()).item == again
    assert library.write(content=respaced, revision=2, tags=["policy"]) == sha
    kept = (await documents._get()).item
    assert kept is not None and kept.rewritten_since_review is False

    # An item whose stewardship ended has no state and carries no flag.
    library.write(content=documents.TEXT, revision=3)
    flagged = (await documents._get()).item
    assert flagged is not None and flagged.rewritten_since_review is True
    ended = await documents._assign(steward="", review_every_days=0)
    assert ended.item is not None and ended.item.state is None
    assert ended.item.rewritten_since_review is False
