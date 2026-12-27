# ruff: noqa: F811 — the `store` and `ch` fixtures are imported and named in signatures
"""Promoting a proposed live operation (`learnings.review` with `promote`) adds it to its
live source's approved spec through the Live tab's own handlers, with the golden
parameters of the shape's newest surviving record the reviewer read, by the hash
`learnings.list` served with them, before the review's private claim and writer fence:
the golden check outlasts both. Each handler's audit row is written as its op writes it.
The approval repeats safely, resumes or replaces the spec it left pending, never replaces
another pending spec, and leaves the draft pending on any refusal. A spec it left pending
is withdrawn, its golden parameters emptied, when it is replaced, when no record remains
and when the draft is rejected."""

from __future__ import annotations

import asyncio
import copy
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth import authz
from server.core import leases, naming
from server.core.datetimes import naive_utc_now_seconds
from server.core.errors import (
    ErasureRunningError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import served_content_sha256
from server.knowledge.app import gaps
from server.live.app import engines, proven
from server.live.app import sources as handlers
from server.live.domain import checks
from server.live.domain.checks import CheckResult
from server.live.domain.model import SourceRow, Spec
from server.live.domain.proven import operation_id
from server.live.domain.spec import STRING_MAX
from server.live.store import specs as spec_store
from server.live.store.proven import ShapeCount
from server.memory.api.models_learnings import LearningsListInput, LearningsReviewInput
from server.memory.app import after_write, definition_drafts, definition_review, learnings, query
from server.memory.domain.definitions import LIVE_OPERATION_DRAFT_KIND
from server.memory.domain.read_receipts import MEMORY
from server.observability import audit
from server.observability.budget_shape import budget_shape_var, current_budget_shape
from server.observability.budgets import declared_budget_ms
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings.catalog import OP_BUDGETS_P99_MS, OP_SHAPE_BUDGETS_P99_MS
from tests.unit.definition_queue_fake import install
from tests.unit.receipt_fakes import captured_inserts
from tests.unit.test_live_promotion_pass import SHAPE, example
from tests.unit.test_live_sources import Store, store  # noqa: F401 — fixture reuse
from tests.unit.test_live_spec_ops import (  # noqa: F401 — fixture reuse
    _PASSED,
    DIGEST,
    RAW,
    SpecCH,
    _approve,
    _digest,
    _set,
    ch,
)

OP = operation_id(SHAPE)
STATEMENT = "SELECT service, count() AS n FROM errors WHERE service = {p1:String} GROUP BY service"
RESOURCE = f"src-1/{SHAPE}"
CID = definition_drafts.candidate_id("acme", "team", LIVE_OPERATION_DRAFT_KIND, RESOURCE)
CLAIM = f"live.draft/acme/team/{CID}"


def _record(key: str, source_id: str, service: str) -> SimpleNamespace:
    """A record of the shape whose literal is `service`, written by `<service>@example.com`."""
    value = example(
        source_id,
        statement=STATEMENT,
        example={"p1": service},
        registration="team/events",
    )
    return SimpleNamespace(
        memory_key=key,
        namespace="team",
        value=value.model_dump(mode="json"),
        actor=f"human:{service}@example.com",
    )


@dataclass
class World:
    store: Store
    # The proven-query records of the shape, the newest first.
    records: list[SimpleNamespace] = field(default_factory=list)
    candidates: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Each golden check: the operations it proved, and the claims and fences held then.
    checked: list[list[str]] = field(default_factory=list)
    held_during: list[set[str]] = field(default_factory=list)
    fenced_during: list[set[str]] = field(default_factory=list)
    check_s: float = 0.0
    check_ok: bool = True
    fence: Any = None
    # The read scope of each read of the records, and each audit row written.
    scopes: list[Any] = field(default_factory=list)
    audited: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    # Each note of records served: the op, the org, the namespace and the keys.
    noted: list[tuple[str, str, str, list[str]]] = field(default_factory=list)

    def draft(self) -> dict[str, Any]:
        return self.candidates[CID]


def _draft_row(row: SourceRow) -> dict[str, Any]:
    value = proven.draft_value(
        row, ShapeCount(SHAPE, runs=12, principals=4), example(statement=STATEMENT), window_days=14
    )
    return {
        "candidate_id": CID,
        "org": "acme",
        "namespace": "team",
        "memory_key": f"live_operation/{RESOURCE}",
        "memory_type": LIVE_OPERATION_DRAFT_KIND,
        "proposed_value": json.dumps(value, sort_keys=True),
        "supporter_count": 4,
        "confidence_avg": 0.0,
        "supporters": [],
        "rationale": "Run 12 times by 4 people in 14 days.",
        "source_kind": LIVE_OPERATION_DRAFT_KIND,
        "source_resource_id": RESOURCE,
        "agent": "",
        "status": "pending",
        "proposed_at": naive_utc_now_seconds(),
        "decided_at": None,
        "decided_by": "",
        "decision_reason": "",
        "version": 10**18,
    }


@pytest.fixture
def world(store: Store, ch: SpecCH, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    w = World(store=store)
    w.fence = install(monkeypatch)

    async def check(row: SourceRow, s: Spec, **_: Any) -> CheckResult:
        w.checked.append(sorted(s.operations))
        w.held_during.append(set(store.held))
        w.fenced_during.append(set(w.fence.holders))
        if w.check_s:
            await asyncio.sleep(w.check_s)
        if not w.check_ok:
            return checks.result("golden", False, detail=OP)
        return checks.result("golden", True)

    clickhouse = replace(engines.ENGINES["clickhouse"], check_spec=check)
    monkeypatch.setattr(engines, "adapter", lambda engine: clickhouse)

    async def shape_keys(
        org: str, ns: str, name: str, source_id: str, shapes: list[str], *, per_shape: int
    ) -> list[str]:
        assert (org, ns, name, source_id, shapes) == ("acme", "team", "events", "src-1", [SHAPE])
        return [r.memory_key for r in w.records][:per_shape]

    async def shared_rows(org: str, ns: str, keys: Any, *, scope: Any = None) -> list[Any]:
        w.scopes.append(scope)
        return [r for r in w.records if r.memory_key in keys]

    async def audit(event_type: str, **row: Any) -> str:
        assert (row["org"], row["namespace"], row["actor"]) == ("acme", "team", "admin")
        w.audited.append((event_type, row["subject"]))
        return ""

    async def find(org: str, ns: str, cid: str) -> dict[str, Any] | None:
        found = w.candidates.get(cid)
        return dict(found) if found is not None else None

    async def insert(row: dict[str, Any]) -> None:
        w.candidates[row["candidate_id"]] = row

    async def yes(*_: Any, **__: Any) -> bool:
        return True

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(proven.store, "shape_keys", shape_keys)
    monkeypatch.setattr(proven, "shared_rows", shared_rows)
    monkeypatch.setattr(
        proven,
        "note_shared_served",
        lambda op, org, ns, rows: w.noted.append((op, org, ns, [r.memory_key for r in rows])),
    )
    monkeypatch.setattr(proven.audit, "emit", audit)
    monkeypatch.setattr(proven, "acting_subject", lambda: "admin")
    monkeypatch.setattr(learnings.pg, "enabled", lambda: False)
    monkeypatch.setattr(learnings.learnings_repo, "find_candidate", find)
    monkeypatch.setattr(learnings.learnings_repo, "insert_row", insert)
    monkeypatch.setattr(learnings, "private_candidates_visible", yes)
    monkeypatch.setattr(learnings, "refuse_non_person", nothing)
    monkeypatch.setattr(learnings, "deciding_actor", lambda: "user:admin")
    monkeypatch.setattr(definition_review, "require_draft_fleet", nothing)

    # The live source, every check before the golden one passed.
    store.seed(check_items=_PASSED)
    yield w


async def _ready(w: World) -> SourceRow:
    """Approve the fixture spec, then propose the shape: the live source it was proposed for."""
    await handlers.handle_set_spec(_set())
    await handlers.handle_approve(_approve())
    w.checked.clear()
    w.held_during.clear()
    w.fenced_during.clear()
    w.audited.clear()
    w.records = [
        # The newest, written on a removed registration of the same name.
        _record(f"proven_query:events:{SHAPE}:c", "src-old", "billing"),
        _record(f"proven_query:events:{SHAPE}:b", "src-1", "checkout"),
        _record(f"proven_query:events:{SHAPE}:a", "src-1", "search"),
    ]
    row = SourceRow.of(w.store.rows[-1])
    w.candidates[CID] = _draft_row(row)
    return row


def _sha(w: World, golden: str = "checkout") -> str:
    """The hash `learnings.list` serves for the draft with `golden` parameters."""
    value = json.loads(w.draft()["proposed_value"])
    return served_content_sha256({**value, "golden_params": {"p1": golden}})


def _review(w: World, golden: str = "checkout", **fields: Any) -> LearningsReviewInput:
    """A promote of the draft by the hash it was listed with under `golden` parameters."""
    return LearningsReviewInput(
        **{
            "org": "acme",
            "namespace": "team",
            "candidate_id": CID,
            "decision": "promote",
            "approved_sha256": _sha(w, golden),
        }
        | fields
    )


def _reject() -> LearningsReviewInput:
    """A reject of the draft."""
    return LearningsReviewInput(org="acme", namespace="team", candidate_id=CID, decision="reject")


def _withdrawal(digest: str, reason: str) -> tuple[str, dict[str, Any]]:
    """The audit row of the withdrawal of the spec `digest` for `reason`."""
    return (
        "live.source.spec_withdrawn",
        {
            "org": "acme",
            "namespace": "team",
            "name": "events",
            "digest": digest,
            "state": "retired",
            "reason": reason,
        },
    )


async def _active(w: World) -> Spec:
    head = w.store.rows[-1]
    found = await spec_store.read("acme", "team", "events", head["active_spec"])
    assert found is not None
    return found


def _with_operation(w: World, golden: str = "checkout") -> dict[str, Any]:
    """The fixture spec with the draft's operation, under `golden` parameters."""
    raw = copy.deepcopy(RAW)
    value = json.loads(w.draft()["proposed_value"])
    raw["operations"].append({**value["operation"], "golden_params": {"p1": golden}})
    return raw


async def test_approve_draft_reaches_ready(world: World) -> None:
    await _ready(world)
    out = await learnings.handle_learnings_review(_review(world))
    assert (out.new_status, out.promoted_to_shared) == ("promoted", False)
    head = world.store.rows[-1]
    assert head["check_state"] == "ready" and head["pending_spec"] == ""
    assert head["active_spec"] == _digest(_with_operation(world)) != DIGEST
    active = await _active(world)
    assert sorted(active.operations) == sorted(
        ["errors_by_service", "event", "recent", "search_events", OP]
    )
    # The header's card text is kept, and the golden parameters are those of the newest
    # record written on this registration.
    assert active.header["description"] == RAW["description"]
    assert active.header["cards"] == RAW["cards"]
    assert dict(active.operations[OP].golden_params) == {"p1": "checkout"}
    assert world.checked == [sorted(active.operations)]
    decided = world.draft()
    assert (decided["status"], decided["decided_by"]) == ("promoted", "user:admin")
    # The records are read as the reviewer's request reads them.
    assert world.scopes == [None]
    # The two handlers' audit rows, as their ops write them.
    digest = head["active_spec"]
    assert world.audited == [
        (
            "live.source.set_spec",
            {
                "org": "acme",
                "namespace": "team",
                "name": "events",
                "digest": digest,
                "operations": 5,
                "state": "pending",
            },
        ),
        (
            "live.source.approve",
            {
                "org": "acme",
                "namespace": "team",
                "name": "events",
                "digest": digest,
                "operations": 5,
                "state": "ready",
            },
        ),
    ]


async def test_an_approval_is_held_to_the_priced_shape_of_its_spec_writes(world: World) -> None:
    """Fails when a promote that runs the spec writes and the golden check is held to the
    review's base budget, which every approval would be counted over."""
    await _ready(world)
    token = budget_shape_var.set("")
    try:
        await learnings.handle_learnings_review(_review(world))
        assert current_budget_shape() == "live_operation"
        assert (
            declared_budget_ms("learnings.review", OP_BUDGETS_P99_MS["learnings.review"])
            == (OP_SHAPE_BUDGETS_P99_MS["learnings.review"]["live_operation"])
        )
    finally:
        budget_shape_var.reset(token)


async def test_a_list_that_reads_golden_parameters_is_held_to_its_priced_shape(
    world: World,
) -> None:
    """Fails when a `learnings.list` page whose drafts' newest records are read is held to
    the list's base budget, or a page with no pending draft to read is priced as one."""
    await _ready(world)
    token = budget_shape_var.set("")
    try:
        await proven.served_drafts("acme", "team", [{**world.draft(), "status": "promoted"}])
        assert current_budget_shape() == ""
        await proven.served_drafts("acme", "team", [world.draft()])
        assert current_budget_shape() == "live_operation"
        assert (
            declared_budget_ms("learnings.list", OP_BUDGETS_P99_MS["learnings.list"])
            == OP_SHAPE_BUDGETS_P99_MS["learnings.list"]["live_operation"]
        )
    finally:
        budget_shape_var.reset(token)


async def test_a_subject_that_cannot_be_built_still_writes_the_audit_row(world: World) -> None:
    """Fails when an op's subject that raises stops the approval's audit row, which the
    transport writes with an empty subject."""

    def broken(input: Any, answer: Any) -> dict[str, Any]:
        raise KeyError("digest")

    op = SimpleNamespace(name="live.source.approve", audit_subject=broken)
    await proven._audited(op, _approve(), _approve())  # type: ignore[arg-type]
    assert world.audited == [("live.source.approve", {})]
    # An op that declares no subject is audited with its input's, as the transport does.
    bare = SimpleNamespace(name="live.source.approve", audit_subject=None)
    await proven._audited(bare, _approve(), _approve())  # type: ignore[arg-type]
    assert world.audited[-1] == ("live.source.approve", audit.input_subject(_approve()))


async def test_the_listed_hash_is_the_one_the_approval_takes(world: World) -> None:
    """Fails when `learnings.list` serves other golden parameters or another hash than the
    approval compares, or reads the records outside the request's scope."""
    await _ready(world)
    served = await proven.served_drafts("acme", "team", [world.draft()])
    value, sha = served[CID]
    assert value["golden_params"] == {"p1": "checkout"} and sha == _sha(world)
    assert world.scopes == [None]
    # The record whose literals it serves is noted as the request's read.
    assert world.noted == [("learnings.list", "acme", "team", [f"proven_query:events:{SHAPE}:b"])]
    # A decided draft and a draft of another kind are served as stored.
    assert (
        await proven.served_drafts("acme", "team", [{**world.draft(), "status": "promoted"}]) == {}
    )
    # With no record left of the shape, none is served, and no hash.
    world.records = []
    assert await proven.served_drafts("acme", "team", [world.draft()]) == {}
    assert world.noted[-1] == ("learnings.list", "acme", "team", [])


@pytest.fixture
def receipts(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[list[dict[str, Any]]]]:
    """Read receipts on and every live replica able to erase them: the rows of each
    insert."""
    yield from captured_inserts(monkeypatch)


async def test_the_list_receipts_the_record_it_serves_golden_parameters_from(
    world: World, receipts: list[list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `learnings.list`, as registered, serves a person's kept values as a
    draft's golden parameters with no read receipt or exposure entry naming the record
    they come from, or with one naming a record it did not serve them from."""
    await _ready(world)
    for version, record in enumerate(world.records, 1):
        record.version = version
    exposed: list[tuple[str, list[str]]] = []

    async def pending(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [world.draft()]

    monkeypatch.setattr(learnings.learnings_repo, "list_by_status", pending)
    monkeypatch.setattr(proven, "note_shared_served", query.note_shared_served)
    monkeypatch.setattr(
        query, "_record_read_exposure", lambda op, _identity, keys: exposed.append((op, keys))
    )
    handler = OPERATIONS_BY_NAME["learnings.list"].handler
    out = await handler(LearningsListInput(org="acme", namespace="team"))
    await after_write.drain()
    [listed] = out.rows
    assert listed.proposed_value["golden_params"] == {"p1": "checkout"}
    key = f"proven_query:events:{SHAPE}:b"
    assert [
        (r["kind"], r["namespace"], r["item_key"], r["version"]) for b in receipts for r in b
    ] == [(MEMORY, "team", key, 2)]
    assert exposed == [("learnings.list", [key])]


async def test_a_record_whose_head_is_in_the_shadow_gives_no_golden_parameters(
    world: World,
) -> None:
    """Fails when the golden parameters come from a key whose newest head the request is
    served from the namespace's derived shadow, which the key read leaves out."""
    await _ready(world)
    world.records[1].namespace = naming.shadow_of("team")
    value, _ = (await proven.served_drafts("acme", "team", [world.draft()]))[CID]
    assert value["golden_params"] == {"p1": "search"}


async def test_the_live_sources_of_a_page_are_read_side_by_side_within_a_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `learnings.list` reads the drafts' live sources one after another, or
    more of them at once than the bound, or drops a source's drafts from the answer."""
    names = [f"src{i}" for i in range(proven.SERVED_SOURCES_AT_ONCE + 2)]
    running, peak = 0, 0

    async def row(org: str, ns: str, name: str, **_: Any) -> SimpleNamespace:
        return SimpleNamespace(deleted=False, source_id=f"id-{name}")

    async def newest(reg: Any, shapes: Any, **_: Any) -> dict[str, Any]:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        record = SimpleNamespace(memory_key=f"proven_query:{reg.source_id}:{SHAPE}:a")
        return {SHAPE: (record, example(reg.source_id, example={"p1": reg.source_id}))}

    noted: list[list[Any]] = []
    monkeypatch.setattr(proven.registrations, "row", row)
    monkeypatch.setattr(proven, "newest_examples", newest)
    monkeypatch.setattr(proven, "note_shared_served", lambda op, org, ns, rows: noted.append(rows))
    value = {"operation": {"id": OP}}
    drafts = [
        {
            "candidate_id": name,
            "source_kind": LIVE_OPERATION_DRAFT_KIND,
            "status": "pending",
            "proposed_value": json.dumps(
                {**value, "registration": f"team/{name}", "source_id": f"id-{name}"}
            ),
        }
        for name in names
    ]
    served = await proven.served_drafts("acme", "team", drafts)
    assert {cid: listed["golden_params"] for cid, (listed, _) in served.items()} == {
        name: {"p1": f"id-{name}"} for name in names
    }
    assert peak == proven.SERVED_SOURCES_AT_ONCE
    # Every source's record is noted at once, after the reads.
    assert len(noted) == 1 and len(noted[0]) == len(names)


async def test_a_hash_of_other_golden_parameters_refuses(world: World) -> None:
    """Fails when an approval adds golden parameters the reviewer was not shown: a newer
    record brought others since the list, or no hash was sent."""
    await _ready(world)
    written = (len(world.store.rows), len(world.store.specs))
    for review in (_review(world, golden="search"), _review(world, approved_sha256="")):
        with pytest.raises(PreconditionFailedError) as e:
            await learnings.handle_learnings_review(review)
        assert "list it again" in e.value.message
    assert (len(world.store.rows), len(world.store.specs)) == written
    assert world.checked == [] and world.audited == []
    assert world.draft()["status"] == "pending"


async def test_a_reviewer_who_is_not_an_admin_is_answered_as_for_a_missing_draft(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _ready(world)
    written = (len(world.store.rows), len(world.store.specs))

    async def viewer(org: str, ns: str, role: Any = None) -> bool:
        return False

    monkeypatch.setattr(authz, "row_reach", viewer)
    with pytest.raises(NotFoundError):
        await proven.approve_draft("acme", "team", world.draft(), approved_sha256=_sha(world))
    assert (len(world.store.rows), len(world.store.specs)) == written
    assert world.checked == []


async def test_a_reviewer_who_cannot_read_private_drafts_gets_404(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _ready(world)

    async def no(*_: Any) -> bool:
        return False

    monkeypatch.setattr(learnings, "private_candidates_visible", no)
    with pytest.raises(HTTPException) as e:
        await learnings.handle_learnings_review(_review(world))
    assert e.value.status_code == 404 and world.checked == []


async def test_a_pending_spec_of_another_digest_refuses_naming_it(world: World) -> None:
    await _ready(world)
    raw = copy.deepcopy(RAW)
    raw["operations"][1]["title"] = "One error"
    other = (await handlers.handle_set_spec(_set(raw))).digest
    with pytest.raises(ValidationError) as e:
        await learnings.handle_learnings_review(_review(world))
    assert other[:12] in e.value.message and "live source" in e.value.message
    assert world.store.rows[-1]["pending_spec"] == other
    assert world.draft()["status"] == "pending" and world.checked == []


async def test_approve_draft_survives_a_slow_check(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A claim of a fixed 30 s TTL is cut after 0.3 s here, as the review's private claim
    would be after 12 s: a check of 0.5 s ends only under the draft's own claim."""
    await _ready(world)
    monkeypatch.setattr(leases, "_WORK_SHARE", 0.01)
    held = leases.holding

    @asynccontextmanager
    async def cutting(name: str, *, ttl_s: float, **kw: Any) -> AsyncIterator[bool]:
        started = time.monotonic()
        async with held(name, ttl_s=ttl_s, **kw) as mine:
            yield mine
        if time.monotonic() - started > ttl_s * leases._WORK_SHARE:
            raise leases.ClaimExpired(f"{name} was cut")

    monkeypatch.setattr(leases, "holding", cutting)
    world.check_s = 0.5
    out = await learnings.handle_learnings_review(_review(world))
    assert out.new_status == "promoted"
    assert world.store.rows[-1]["check_state"] == "ready"
    [during] = world.held_during
    assert CLAIM in during
    assert not any(n.startswith("definition.review/") for n in during)
    assert world.fenced_during == [set()]


async def test_approve_draft_resumes_its_own_pending_spec(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _ready(world)
    approve, failed = proven.handle_approve, []

    async def once(input: Any) -> Any:
        if not failed:
            failed.append(input.digest)
            raise ConnectionError("the reply was lost")
        return await approve(input)

    monkeypatch.setattr(proven, "handle_approve", once)
    with pytest.raises(ConnectionError):
        await learnings.handle_learnings_review(_review(world))
    digest = _digest(_with_operation(world))
    assert failed == [digest] and world.store.rows[-1]["pending_spec"] == digest
    assert world.draft()["status"] == "pending"
    pending_rows = len(world.store.specs)
    out = await learnings.handle_learnings_review(_review(world))
    assert out.new_status == "promoted" and world.store.rows[-1]["active_spec"] == digest
    # No second pending spec was set: only the approval's rows were written.
    assert not [r for r in world.store.specs[pending_rows:] if r["state"] == "pending"]


async def test_a_newer_record_replaces_the_spec_it_left_pending(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a retry is refused for the draft's own pending spec once a newer record
    changed its golden parameters, approves the older record's values, or retires the
    spec it replaces with them."""
    await _ready(world)
    approve, failed = proven.handle_approve, []

    async def once(input: Any) -> Any:
        if not failed:
            failed.append(input.digest)
            raise ConnectionError("the reply was lost")
        return await approve(input)

    monkeypatch.setattr(proven, "handle_approve", once)
    with pytest.raises(ConnectionError):
        await learnings.handle_learnings_review(_review(world))
    first = _digest(_with_operation(world))
    assert world.store.rows[-1]["pending_spec"] == first
    world.records.insert(1, _record(f"proven_query:events:{SHAPE}:d", "src-1", "billing"))
    out = await learnings.handle_learnings_review(_review(world, golden="billing"))
    assert out.new_status == "promoted"
    head = world.store.rows[-1]
    assert head["active_spec"] == _digest(_with_operation(world, "billing")) != first
    assert dict((await _active(world)).operations[OP].golden_params) == {"p1": "billing"}
    # The older pending spec was withdrawn before the set, keeping none of its values.
    _assert_emptied(world, first)
    assert _withdrawal(first, "REPLACED") in world.audited


async def test_promoting_twice_adds_one_operation(world: World) -> None:
    await _ready(world)
    await learnings.handle_learnings_review(_review(world))
    written = (len(world.store.rows), len(world.store.specs))
    again = await learnings.handle_learnings_review(_review(world))
    assert again.new_status == "promoted"
    assert (len(world.store.rows), len(world.store.specs)) == written
    # A draft decided again from another state finds the operation approved.
    world.candidates[CID] = {**world.draft(), "status": "rejected"}
    approved = await proven.approve_draft(
        "acme", "team", world.draft(), approved_sha256=_sha(world)
    )
    assert approved == _digest(_with_operation(world))
    assert (len(world.store.rows), len(world.store.specs)) == written
    assert list(await _active_ids(world)).count(OP) == 1


async def _active_ids(world: World) -> list[str]:
    return list((await _active(world)).operations)


async def test_two_reviewers_at_once_approve_once(world: World) -> None:
    await _ready(world)
    world.check_s = 0.2
    first, second = await asyncio.gather(
        learnings.handle_learnings_review(_review(world)),
        learnings.handle_learnings_review(_review(world)),
        return_exceptions=True,
    )
    outcomes = sorted([first, second], key=lambda o: isinstance(o, BaseException))
    assert not isinstance(outcomes[0], BaseException) and outcomes[0].new_status == "promoted"
    assert isinstance(outcomes[1], OverloadedError)
    assert "another reviewer is deciding this draft" in outcomes[1].message
    assert len(world.checked) == 1 and world.store.rows[-1]["check_state"] == "ready"


async def test_an_operation_approved_on_the_live_tab_is_confirmed(world: World) -> None:
    await _ready(world)
    digest = (await handlers.handle_set_spec(_set(_with_operation(world, "search")))).digest
    await handlers.handle_approve(_approve(digest))
    written = (len(world.store.rows), len(world.store.specs))
    out = await learnings.handle_learnings_review(_review(world))
    assert out.new_status == "promoted"
    assert (len(world.store.rows), len(world.store.specs)) == written
    assert (await _active_ids(world)).count(OP) == 1


async def test_a_spec_replaced_before_the_status_write_leaves_the_draft_pending(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _ready(world)
    approve = proven.approve_draft

    async def then_replaced(org: str, ns: str, row: Any, **kw: Any) -> str:
        digest = await approve(org, ns, row, **kw)
        # The Live tab approves the fixture spec again, without the operation.
        await handlers.handle_set_spec(_set())
        await handlers.handle_approve(_approve())
        return digest

    monkeypatch.setattr(proven, "approve_draft", then_replaced)
    with pytest.raises(ValidationError) as e:
        await learnings.handle_learnings_review(_review(world))
    assert "not in the live source's approved spec" in e.value.message
    assert world.draft()["status"] == "pending"


async def test_no_surviving_record_refuses(world: World) -> None:
    await _ready(world)
    world.records = [_record(f"proven_query:events:{SHAPE}:c", "src-old", "billing")]
    written = (len(world.store.rows), len(world.store.specs))
    with pytest.raises(ValidationError) as e:
        await learnings.handle_learnings_review(_review(world))
    assert "no proven query of this shape that you can read remains" in e.value.message
    assert (len(world.store.rows), len(world.store.specs)) == written
    assert world.draft()["status"] == "pending"


async def test_an_open_erasure_of_the_golden_records_writer_refuses(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an approval copies the literals of a person whose user erasure is
    registered but has not deleted their records yet: no user erasure reaches a spec."""
    await _ready(world)
    # The newest record of the registration is an end user's, under any case.
    world.records[1].actor = "human:user:Checkout@Example.com"
    asked: list[tuple[int, set[str]]] = []

    async def erasure_since(org: str, ns: str, since_s: int, people: set[str]) -> bool:
        asked.append((since_s, people))
        return "checkout@example.com" in people

    monkeypatch.setattr(gaps, "erasure_since", erasure_since)
    written = (len(world.store.rows), len(world.store.specs))
    before = int(time.time())
    with pytest.raises(ErasureRunningError):
        await learnings.handle_learnings_review(_review(world))
    # Asked for the record's writer as the erasure names them, from the time it was read.
    [(since_s, people)] = asked
    assert people == {"checkout@example.com"} and before <= since_s <= int(time.time())
    assert (len(world.store.rows), len(world.store.specs)) == written
    assert world.checked == [] and world.audited == []
    assert world.draft()["status"] == "pending"


def _writer_erased_after(
    checks: int, then: Callable[[], Awaitable[None]] | None = None
) -> Callable[..., Awaitable[bool]]:
    """An erasure ledger in which the golden record's writer is being erased from their
    check number `checks` on, which first awaits `then`; no namespace erasure runs."""
    asked = 0

    async def erasure_since(org: str, ns: str, since_s: int, people: set[str]) -> bool:
        nonlocal asked
        if "checkout@example.com" not in people:
            return False
        asked += 1
        if asked == checks and then is not None:
            await then()
        return asked >= checks

    return erasure_since


async def test_an_erasure_that_begins_while_the_spec_is_set_withdraws_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an approval goes on to approve, or leaves pending, the spec holding the
    golden record's literals once its writer's erasure began while the spec was set, after
    the check before it."""
    await _ready(world)
    monkeypatch.setattr(gaps, "erasure_since", _writer_erased_after(2))
    with pytest.raises(ErasureRunningError):
        await learnings.handle_learnings_review(_review(world))
    digest = _digest(_with_operation(world))
    _assert_withdrawn(world, digest)
    assert [event for event, _ in world.audited] == [
        "live.source.set_spec",
        "live.source.spec_withdrawn",
    ]
    assert world.audited[-1] == _withdrawal(digest, "ERASURE_RUNNING")


def _assert_emptied(w: World, digest: str) -> None:
    """The spec `digest` is retired, its operation's golden parameters emptied."""
    stored = [r for r in w.store.specs if r["spec_digest"] == digest]
    assert stored and stored[-1]["state"] == "retired"
    [*_, operation] = [r for r in stored if r["operation"] == OP]
    assert (operation["state"], json.loads(operation["definition"])["golden_params"]) == (
        "retired",
        {},
    )


def _assert_withdrawn(w: World, digest: str) -> None:
    """The spec `digest` is retired unapproved, its operation's golden parameters emptied,
    and the draft is pending."""
    head = w.store.rows[-1]
    assert (head["active_spec"], head["pending_spec"]) == (DIGEST, "")
    _assert_emptied(w, digest)
    assert w.checked == [] and w.draft()["status"] == "pending"


async def _busy(*_: Any, **__: Any) -> None:
    """A withdrawal that cannot be written: the registration's lease is held."""
    raise OverloadedError("live sources are being changed", retry_after_s=1)


async def test_a_spec_a_withdrawal_left_pending_is_withdrawn_by_the_next_refusal(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a spec whose withdrawal could not be written stays pending, for the Live
    tab to approve, once a later approval of the draft is refused before it sets a spec."""
    await _ready(world)
    monkeypatch.setattr(gaps, "erasure_since", _writer_erased_after(2))
    withdraw = proven._withdraw
    monkeypatch.setattr(proven, "_withdraw", _busy)
    with pytest.raises(OverloadedError):
        await learnings.handle_learnings_review(_review(world))
    digest = _digest(_with_operation(world))
    assert world.store.rows[-1]["pending_spec"] == digest
    monkeypatch.setattr(proven, "_withdraw", withdraw)
    with pytest.raises(ErasureRunningError):
        await learnings.handle_learnings_review(_review(world))
    _assert_withdrawn(world, digest)
    assert [event for event, _ in world.audited] == [
        "live.source.set_spec",
        "live.source.spec_withdrawn",
    ]


async def test_a_withdrawal_leaves_a_spec_set_since_by_another_write(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the withdrawal of the approval's spec retires the spec another admin set
    pending after it."""
    await _ready(world)
    raw = copy.deepcopy(RAW)
    raw["operations"][1]["title"] = "One error"

    async def set_other() -> None:
        await handlers.handle_set_spec(_set(raw))

    monkeypatch.setattr(gaps, "erasure_since", _writer_erased_after(2, set_other))
    with pytest.raises(ErasureRunningError):
        await learnings.handle_learnings_review(_review(world))
    other = _digest(raw)
    assert world.store.rows[-1]["pending_spec"] == other
    assert {r["state"] for r in world.store.specs if r["spec_digest"] == other} == {"pending"}


async def test_a_destination_refuses(world: World) -> None:
    await _ready(world)
    with pytest.raises(ValidationError) as e:
        await learnings.handle_learnings_review(_review(world, destination="memory"))
    assert "live source's spec" in e.value.message
    assert world.checked == [] and world.draft()["status"] == "pending"


async def test_a_failed_golden_check_leaves_the_draft_pending(world: World) -> None:
    await _ready(world)
    world.check_ok = False
    with pytest.raises(ValidationError) as e:
        await learnings.handle_learnings_review(_review(world))
    assert e.value.extra["reason"] == "check_failed"
    head = world.store.rows[-1]
    assert head["active_spec"] == DIGEST and head["pending_spec"] == _digest(_with_operation(world))
    assert world.draft()["status"] == "pending"


async def _left_pending(w: World) -> str:
    """The digest of the spec a promote whose golden check failed left pending."""
    w.check_ok = False
    with pytest.raises(ValidationError):
        await learnings.handle_learnings_review(_review(w))
    w.check_ok = True
    digest = _digest(_with_operation(w))
    assert w.store.rows[-1]["pending_spec"] == digest
    w.audited.clear()
    return digest


async def test_rejecting_the_draft_withdraws_the_spec_it_left_pending(world: World) -> None:
    """Fails when a rejected draft leaves its own pending spec, holding a person's literals
    as golden parameters, for the Live tab to approve the operation the admin rejected."""
    await _ready(world)
    digest = await _left_pending(world)
    out = await learnings.handle_learnings_review(_reject())
    assert out.new_status == "rejected" and world.draft()["status"] == "rejected"
    head = world.store.rows[-1]
    assert (head["active_spec"], head["pending_spec"]) == (DIGEST, "")
    _assert_emptied(world, digest)
    assert world.audited == [_withdrawal(digest, "REJECTED")]


async def test_a_reject_whose_withdrawal_cannot_be_written_leaves_the_draft_pending(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a reject marks the draft rejected while the spec it left pending, holding
    a person's literals as golden parameters, stays for the Live tab to approve."""
    await _ready(world)
    digest = await _left_pending(world)
    monkeypatch.setattr(proven, "_withdraw", _busy)
    with pytest.raises(OverloadedError):
        await learnings.handle_learnings_review(_reject())
    assert world.draft()["status"] == "pending"
    assert world.store.rows[-1]["pending_spec"] == digest
    assert {r["state"] for r in world.store.specs if r["spec_digest"] == digest} == {"pending"}


async def test_rejecting_the_draft_leaves_a_spec_another_write_set_pending(
    world: World,
) -> None:
    await _ready(world)
    raw = copy.deepcopy(RAW)
    raw["operations"][1]["title"] = "One error"
    other = (await handlers.handle_set_spec(_set(raw))).digest
    written = (len(world.store.rows), len(world.store.specs))
    out = await learnings.handle_learnings_review(_reject())
    assert out.new_status == "rejected"
    assert world.store.rows[-1]["pending_spec"] == other
    assert (len(world.store.rows), len(world.store.specs)) == written
    assert world.audited == []


async def test_a_reject_is_held_to_its_priced_shape(world: World) -> None:
    """Fails when a reject that reads the live source and may withdraw its pending spec is
    held to the review's base budget, or to the promote's."""
    await _ready(world)
    token = budget_shape_var.set("")
    try:
        await learnings.handle_learnings_review(_reject())
        assert current_budget_shape() == "live_operation_reject"
        assert (
            declared_budget_ms("learnings.review", OP_BUDGETS_P99_MS["learnings.review"])
            == (OP_SHAPE_BUDGETS_P99_MS["learnings.review"]["live_operation_reject"])
        )
    finally:
        budget_shape_var.reset(token)


async def test_no_surviving_record_withdraws_the_spec_it_left_pending(world: World) -> None:
    """Fails when the draft's own pending spec keeps the literals of a record that is gone,
    an erased writer's among them, once no record remains to approve it from."""
    await _ready(world)
    digest = await _left_pending(world)
    world.records = [_record(f"proven_query:events:{SHAPE}:c", "src-old", "billing")]
    with pytest.raises(ValidationError) as e:
        await learnings.handle_learnings_review(_review(world))
    assert "no proven query of this shape that you can read remains" in e.value.message
    head = world.store.rows[-1]
    assert (head["active_spec"], head["pending_spec"]) == (DIGEST, "")
    _assert_emptied(world, digest)
    assert world.audited == [_withdrawal(digest, "NO_RECORD")]
    assert world.draft()["status"] == "pending"


async def test_a_newer_record_whose_values_do_not_bind_withdraws_the_spec_it_left_pending(
    world: World,
) -> None:
    """Fails when the draft's own pending spec keeps the older record's literals once the
    spec with the newest record's values is refused: a value too long to bind."""
    await _ready(world)
    digest = await _left_pending(world)
    long = "x" * (STRING_MAX + 1)
    world.records.insert(1, _record(f"proven_query:events:{SHAPE}:d", "src-1", long))
    with pytest.raises(ValidationError) as e:
        await learnings.handle_learnings_review(_review(world, golden=long))
    # The set refused the spec, after the withdrawal.
    assert e.value.extra["reason"] == "spec_invalid"
    assert e.value.extra["findings"][0]["rule"] == "golden_params"
    head = world.store.rows[-1]
    assert (head["active_spec"], head["pending_spec"]) == (DIGEST, "")
    _assert_emptied(world, digest)
    assert world.audited == [_withdrawal(digest, "REPLACED")]
    assert world.draft()["status"] == "pending"


async def test_a_gone_live_source_refuses(world: World) -> None:
    await _ready(world)
    head = {k: v for k, v in world.store.rows[-1].items() if k != "version"}
    world.store.seed(**{**head, "source_id": "src-2"})
    with pytest.raises(ValidationError) as e:
        await learnings.handle_learnings_review(_review(world))
    assert "the live source this operation was proposed for is gone" in e.value.message
    assert world.draft()["status"] == "pending"
