"""A namespace admin's confirmation of a held catalogue partition (`live.catalogue.confirm`):
the dry run answers the preview and writes nothing; the confirmation needs the preview's
hash, writes its audit row before the state, lowers the baseline and asks for a refresh;
a partition no longer held and a preview whose counts changed refuse with 409; a call
that finds the state lease busy, or a state row a later build wrote, answers a retryable
503 and confirms nothing, and one whose audit row is not written a 503 that is not; a
source or catalogue the caller's namespace does not hold answers as missing; and the op
is an admin's write that MCP does not serve."""

from __future__ import annotations

import functools
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import (
    BackendUnavailableError,
    LoomServerError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    classified,
    handler_failure_detail,
)
from server.knowledge.app import entity_catalog as app
from server.knowledge.domain import entity_catalog as ec
from server.knowledge.domain.entity_catalog import CatalogState, HeldPartition, PartitionState
from server.knowledge.store.entity_catalog_state import read_state as stored_state
from server.knowledge.store.source_governance import STATE_TABLE
from server.live.api import ops_catalogues
from server.live.api.models_catalogues import LiveCatalogueConfirmInput
from server.live.app import catalogues
from server.operations.base import Role
from server.operations.toolsets import _MCP_HIDDEN_OPS
from server.transport import mcp_op
from tests.unit.ch_fake import RecordingCH

KEY = ("acme", "eng", "directory:accounts")
AT = "2026-12-17T12:00:00.000Z"


class World:
    """The state rows, the state lease and the audit rows written."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rows: dict[tuple[str, str, str], CatalogState] = {}
        self.free = True
        self.audited: list[dict[str, Any]] = []
        self.audit_fails = False
        self.order: list[str] = []

        async def read_state(org: str, ns: str, key: str, **_: Any) -> CatalogState | None:
            return self.rows.get((org, ns, key))

        async def write_catalog_state(
            org: str, ns: str, key: str, state: CatalogState, **_: Any
        ) -> None:
            self.order.append("state")
            self.rows[(org, ns, key)] = state

        @asynccontextmanager
        async def holding(name: str, **_: Any) -> AsyncIterator[bool]:
            yield self.free

        async def emit_strict(event: str, **kw: Any) -> str:
            if self.audit_fails:
                raise ConnectionError("down")
            self.order.append("audit")
            self.audited.append({"event": event, **kw})
            return "a1"

        monkeypatch.setattr(app.store, "read_state", read_state)
        monkeypatch.setattr(app.store, "write_catalog_state", write_catalog_state)
        monkeypatch.setattr(app.leases, "holding", holding)
        monkeypatch.setattr(app.audit, "emit_strict", emit_strict)

    def hold(self, partition: str = "eu", *, baseline: int = 100, proposed: int = 30) -> None:
        self.rows[KEY] = CatalogState(
            state="held",
            rows=baseline,
            partitions={
                partition: PartitionState(rows=baseline, baseline=baseline, accepted_at=AT)
            },
            held={partition: HeldPartition(proposed=proposed, first_held_at=AT)},
        )

    def confirm(self, partition: str = "eu", preview: str = "") -> Any:
        return app.confirm(
            "acme",
            "eng",
            "directory",
            "accounts",
            partition,
            preview_sha256=preview,
            actor="ana@example.com",
            request_id="req-1",
        )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World(monkeypatch)


def _answer(e: LoomServerError) -> dict[str, Any]:
    """The body HTTP, the one transport that serves the op, builds from the error `e` of
    its handler: the route marks the detail (`handler_failure_detail`) and the exception
    handler classes it (`classified`)."""
    op = ops_catalogues.live_catalogue_confirm
    status = e.status_code
    return classified(handler_failure_detail(e.to_detail(), status, op.idempotent), status)


async def test_a_dry_run_answers_the_preview_and_writes_nothing(world: World) -> None:
    world.hold()
    answer = await world.confirm()
    assert not answer.confirmed
    assert (answer.plan.accepted_rows, answer.plan.proposed_rows, answer.plan.would_retire) == (
        100,
        30,
        70,
    )
    assert answer.plan.preview_sha256 == ec.confirm_preview_sha256(
        "directory", "accounts", "eu", 100, 30
    )
    assert world.order == [] and world.audited == []


async def test_the_previews_hash_confirms_with_its_audit_row_first(world: World) -> None:
    """Fails when the state changes before the audit row is written, the row does not name
    the admin and the counts, or the baseline and the refresh request are not written."""
    world.hold()
    preview = (await world.confirm()).plan.preview_sha256
    answer = await world.confirm(preview=preview)
    assert answer.confirmed
    assert world.order == ["audit", "state"]
    (row,) = world.audited
    assert (row["event"], row["actor"], row["request_id"]) == (
        "live.catalogue.confirm",
        "ana@example.com",
        "req-1",
    )
    assert row["subject"] == {
        "source_name": "directory",
        "operation": "accounts",
        "partition": "eu",
        "accepted_rows": 100,
        "proposed_rows": 30,
    }
    state = world.rows[KEY]
    assert state.partitions["eu"].baseline == 30 and state.partitions["eu"].rows == 100
    assert state.requested and state.held == {} and state.state == "fresh"
    assert [(c.by, c.request_id) for c in state.confirmations] == [("admin", "req-1")]


async def test_a_second_confirmation_finds_the_partition_no_longer_held(world: World) -> None:
    world.hold()
    preview = (await world.confirm()).plan.preview_sha256
    await world.confirm(preview=preview)
    with pytest.raises(PreconditionFailedError) as refused:
        await world.confirm(preview=preview)
    assert refused.value.extra["reason"] == "not_held"
    assert len(world.audited) == 1


@pytest.mark.parametrize("partition", ["us", ""])
async def test_a_partition_that_is_not_held_refuses(world: World, partition: str) -> None:
    world.hold()
    with pytest.raises(PreconditionFailedError) as refused:
        await world.confirm(partition)
    assert refused.value.extra["reason"] == "not_held"


async def test_a_catalogue_with_no_state_refuses_as_not_held(world: World) -> None:
    with pytest.raises(PreconditionFailedError) as refused:
        await world.confirm()
    assert refused.value.extra["reason"] == "not_held"


async def test_a_preview_of_other_counts_refuses_with_the_new_preview(world: World) -> None:
    """Fails when a hash taken before a later refresh changed the held count still
    confirms, or the refusal does not carry what to review instead."""
    world.hold(proposed=30)
    stale = (await world.confirm()).plan.preview_sha256
    world.hold(proposed=20)
    with pytest.raises(PreconditionFailedError) as refused:
        await world.confirm(preview=stale)
    extra = refused.value.extra
    assert extra["reason"] == "preview_changed"
    assert extra["preview"] == {
        "accepted_rows": 100,
        "proposed_rows": 20,
        "would_retire": 80,
        "preview_sha256": ec.confirm_preview_sha256("directory", "accounts", "eu", 100, 20),
    }
    assert world.order == []


async def test_an_unwritten_audit_row_confirms_nothing(world: World) -> None:
    world.hold()
    preview = (await world.confirm()).plan.preview_sha256
    world.audit_fails = True
    with pytest.raises(BackendUnavailableError) as refused:
        await world.confirm(preview=preview)
    assert world.order == [] and world.rows[KEY].held
    # An insert that raised may still have written the audit row, so the answer names no
    # `retryable` and the class of an op that is not idempotent stands.
    assert _answer(refused.value)["retryable"] is False


async def test_a_one_partition_catalogue_is_confirmed_by_its_empty_partition(world: World) -> None:
    world.hold("")
    preview = (await world.confirm("")).plan.preview_sha256
    assert (await world.confirm("", preview)).confirmed


# ---- the op


def _input(**over: Any) -> LiveCatalogueConfirmInput:
    body = {"org": "acme", "namespace": "eng", "source_name": "directory", "operation": "accounts"}
    return LiveCatalogueConfirmInput.model_validate({**body, **over})


def _registration(monkeypatch: pytest.MonkeyPatch, *, found: bool, declares: list[str]) -> None:
    reg = SimpleNamespace(active_spec="d1") if found else None

    async def head(org: str, ns: str, name: str, *, fresh: bool = False) -> Any:
        assert fresh
        return reg

    async def active_spec(r: Any) -> Any:
        return object() if declares else None

    monkeypatch.setattr(catalogues.registrations, "head", head)
    monkeypatch.setattr(catalogues.registrations, "active_spec", active_spec)
    monkeypatch.setattr(
        catalogues.spec,
        "declarations",
        lambda s: [SimpleNamespace(operation=op) for op in declares],
    )


async def test_the_handler_answers_the_preview_of_a_declared_catalogue(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.hold()
    _registration(monkeypatch, found=True, declares=["accounts"])
    out = await catalogues.handle_live_catalogue_confirm(_input(partition="eu"))
    assert (out.partition, out.accepted_rows, out.proposed_rows, out.would_retire) == (
        "eu",
        100,
        30,
        70,
    )
    assert (out.confirmed, out.refresh_requested) == (False, False)
    done = await catalogues.handle_live_catalogue_confirm(
        _input(partition="eu", preview_sha256=out.preview_sha256)
    )
    assert (done.confirmed, done.refresh_requested) == (True, True)


@pytest.mark.parametrize(("found", "declares"), [(False, []), (True, []), (True, ["services"])])
async def test_a_source_or_catalogue_the_namespace_does_not_hold_is_missing(
    world: World, monkeypatch: pytest.MonkeyPatch, found: bool, declares: list[str]
) -> None:
    world.hold()
    _registration(monkeypatch, found=found, declares=declares)
    with pytest.raises(NotFoundError):
        await catalogues.handle_live_catalogue_confirm(_input(partition="eu"))
    assert world.order == []


@pytest.mark.parametrize("preview", ["", "a" * 64])
async def test_a_busy_state_lease_answers_retryable_before_any_state_read_or_write(
    world: World, monkeypatch: pytest.MonkeyPatch, preview: str
) -> None:
    """Fails when the busy answer to a dry run or a confirmation is not `retryable` after
    5 s in the HTTP body, though the op is not idempotent, or when a call that did not
    get the state lease reads the state, or writes it or an audit row."""
    read: list[str] = []

    async def read_state(org: str, ns: str, key: str, **_: Any) -> None:
        read.append(key)

    monkeypatch.setattr(app.store, "read_state", read_state)
    world.free = False
    _registration(monkeypatch, found=True, declares=["accounts"])
    with pytest.raises(OverloadedError) as busy:
        await catalogues.handle_live_catalogue_confirm(
            _input(partition="eu", preview_sha256=preview)
        )
    body = _answer(busy.value)
    assert (body["code"], body["retryable"], body["retry_after_s"]) == ("OVERLOADED", True, 5)
    assert read == [] and world.order == [] and world.audited == []


@pytest.mark.parametrize("preview", ["", "a" * 64])
async def test_a_state_row_a_later_build_wrote_answers_retryable_and_confirms_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, preview: str
) -> None:
    """Fails when the store's refusal of a state row this build cannot read is not
    `retryable` after 30 s in the HTTP body, or when the call writes an audit row or the
    state after the read that decides them."""
    ch = RecordingCH().on(f"FROM {STATE_TABLE} FINAL", [{"detail": '{"failures": "many"}'}])
    monkeypatch.setattr(app.store, "read_state", functools.partial(stored_state, ch=ch))
    _registration(monkeypatch, found=True, declares=["accounts"])
    with pytest.raises(OverloadedError) as unread:
        await catalogues.handle_live_catalogue_confirm(
            _input(partition="eu", preview_sha256=preview)
        )
    body = _answer(unread.value)
    assert (body["reason"], body["retryable"], body["retry_after_s"]) == (
        "state_unreadable",
        True,
        30,
    )
    assert len(ch.calls) == 1 and world.order == [] and world.audited == []


def test_an_input_hash_is_a_whole_sha256_or_nothing() -> None:
    assert _input().preview_sha256 == "" and _input().partition == ""
    _input(preview_sha256="a" * 64)
    for bad in ("a" * 63, "A" * 64, "z" * 64):
        with pytest.raises(ValueError):
            _input(preview_sha256=bad)


def test_the_op_is_an_admins_audited_write_that_mcp_does_not_serve() -> None:
    op = ops_catalogues.live_catalogue_confirm
    assert (op.name, op.required_role, op.writes, op.idempotent) == (
        "live.catalogue.confirm",
        Role.ADMIN,
        True,
        False,
    )
    # The handler writes the audit row itself, strictly; the transport's would duplicate it.
    assert op.audit is False
    assert "live.catalogue.confirm" in _MCP_HIDDEN_OPS
    assert mcp_op._INSTEAD["live.catalogue.confirm"].startswith(mcp_op.PERSON_DECISION)
