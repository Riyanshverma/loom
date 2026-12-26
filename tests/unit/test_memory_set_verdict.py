"""memory.set returns its verdict.

The write path runs `check_on_commit` on every set; the verdict, the peers
it was reached against and a `next` hint ride every response. `dry_run=True` runs the check and writes
nothing: no loom.memory row, no embedding row, no audit hash, no usage
event. A `merge` is the first-class noop: `noop=True`, the existing row
reinforced through the auto_reinforce evidence event.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from typing import Any

import pytest

import server.memory.app.handlers as mem_handlers
from server.core import usage_counters
from server.memory.api.models_common import (
    UNLINKED_NOT_YOURS,
    MemorySetPeer,
    proposal_next_hint,
    set_next_hint,
    set_peer_excerpt,
)
from server.memory.api.models_crud import MemorySetInput, MemorySetOutput
from server.memory.app import conflicts as cf
from server.memory.app import restore as _restore_mod
from server.memory.app import set_commit as set_commit
from server.memory.app import stack as _stack_mod
from server.memory.app import write as write_mod
from server.memory.app.bulk_verdicts import _stamp_result
from server.memory.domain import protection
from server.memory.domain.conflicts import ConflictPeer, ConflictResult
from server.memory.store import MemoryRow
from server.memory.store import reads as memory_reads
from server.memory.store.rows import identity_key
from server.observability.event_args import project_result
from tests.unit.memory_store import pair_read_from

_NOW = datetime(2026, 9, 14, 12, 0, 0)
_PEER_ID = "33333333-3333-3333-3333-333333333333"


class _CH:
    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []
        self.heads = {}
        self.usage_totals: list[dict[str, Any]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        """The graph-write marks a scheduled projection flushes are not the write under test."""
        if table not in ("loom.namespace_write_marks", "loom.graph_projections"):
            self.inserts.append((table, rows))
        if table == "loom.memory":
            self.heads.update({identity_key(row): dict(row) for row in rows})

    async def query_one(self, *_: Any, **__: Any) -> dict[str, Any] | None:
        return None

    async def query_all(self, sql: str, params: Any = None, **__: Any) -> list[dict[str, Any]]:
        if "FROM loom.memory FINAL" in sql and "keys" in (params or {}):
            rows = [self.heads[key] for key in params["keys"] if key in self.heads]
            live = "tombstoned_at IS NULL" in sql
            return [r for r in rows if not live or r.get("tombstoned_at") is None]
        if sql == usage_counters.TOTALS_BY_ID:
            return self.usage_totals
        return []

    async def execute(self, *_: Any, **__: Any) -> None:
        return None


class _Embedder:
    model_name = "fake"
    dim = 4

    async def embed(self, _text: str) -> list[float]:
        return [0.1, 0.2, 0.3, 0.4]

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [await self.embed(text) for text in texts]


class _Calls:
    def __init__(self) -> None:
        self.check: list[dict[str, Any]] = []
        self.marked: list[dict[str, Any]] = []
        self.audit: list[dict[str, Any]] = []
        self.usage: list[dict[str, Any]] = []
        self.superseded: list[Any] = []


def _peer(**kw: Any) -> ConflictPeer:
    base: dict[str, Any] = {
        "memory_id": _PEER_ID,
        "memory_key": "deploy_day",
        "similarity": 0.91,
        "pinned": False,
        "canonical": "deploys happen on tuesday",
        "value": '"Deploys happen on Tuesday"',
        "valid_at": _NOW - timedelta(days=10),
    }
    base.update(kw)
    return ConflictPeer(**base)


def _existing_row(
    evidence_count: int = 1, reinforcement_count: int = 1, user_id: str = "-"
) -> MemoryRow:
    return MemoryRow(
        memory_id=_PEER_ID,
        org="test",
        namespace="personal",
        agent="cursor",
        user_id=user_id,
        session_id="-",
        memory_key="deploy_day",
        memory_type="semantic",
        value="Deploys happen on Tuesday",
        confidence=0.9,
        version=100,
        pinned=False,
        created_at=_NOW - timedelta(days=10),
        expires_at=None,
        valid_at=_NOW - timedelta(days=10),
        evidence_count=evidence_count,
        reinforcement_count=reinforcement_count,
    )


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    verdict: ConflictResult,
    *,
    existing_by_id: MemoryRow | None = None,
) -> tuple[_CH, _Calls]:
    ch, calls = _CH(), _Calls()
    monkeypatch.setattr(mem_handlers, "get_client", lambda: ch)
    monkeypatch.setattr(_stack_mod, "get_client", lambda: ch)
    monkeypatch.setattr(_restore_mod, "get_client", lambda: ch)
    monkeypatch.setattr("server.memory.app.write.get_client", mem_handlers.get_client)
    monkeypatch.setattr("server.memory.app.update.get_client", mem_handlers.get_client)
    monkeypatch.setattr(mem_handlers, "get_embedder", lambda: _Embedder())
    monkeypatch.setattr("server.memory.app.write.get_embedder", mem_handlers.get_embedder)
    monkeypatch.setattr("server.memory.app.update.get_embedder", mem_handlers.get_embedder)
    monkeypatch.setattr("server.memory.app.lock.get_client", lambda: ch, raising=False)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    import server.memory.app.blacklist_guard as _bl

    monkeypatch.setattr(_bl, "get_client", lambda: ch, raising=False)
    monkeypatch.setattr(cf, "get_client", lambda: ch, raising=False)

    async def _none(*_: Any, **__: Any) -> None:
        return None

    async def _by_id(*_: Any, include_usage_totals: bool = False, **__: Any) -> MemoryRow | None:
        if existing_by_id is None or not include_usage_totals:
            return existing_by_id
        [raised] = await memory_reads.overlay_usage_totals_many([existing_by_id], ch=ch)
        return raised

    monkeypatch.setattr("server.memory.store.get_by_key", _none)
    monkeypatch.setattr("server.memory.store.get_by_key_for_write", _none)
    pair_read_from(monkeypatch, _none)
    monkeypatch.setattr("server.memory.store.get_by_id", _by_id)

    async def _check(**kw: Any) -> ConflictResult:
        calls.check.append(kw)
        return verdict

    async def _mark(**kw: Any) -> str:
        calls.marked.append(kw)
        return "conflict"

    monkeypatch.setattr(cf, "check_on_commit", _check)
    monkeypatch.setattr(cf, "mark_peers_conflicted", _mark)

    async def _audit(event_type: str, **kw: Any) -> str:
        calls.audit.append({"event_type": event_type, **kw})
        return "hash"

    monkeypatch.setattr("server.observability.audit.emit", _audit)
    monkeypatch.setattr("server.observability.audit.emit_strict", _audit)

    async def _usage(**kw: Any) -> None:
        calls.usage.append(kw)

    monkeypatch.setattr("server.memory.store.record_usage_event", _usage)

    async def _supersede(**kw: Any) -> Any:
        calls.superseded.append(kw)
        return 0

    monkeypatch.setattr("server.memory.app.key_supersession.supersede_same_key_rows", _supersede)
    monkeypatch.setattr(set_commit, "_project_set_entities_fail_open", _none)
    return ch, calls


def _input(**kw: Any) -> MemorySetInput:
    base: dict[str, Any] = {
        "org": "test",
        "namespace": "personal",
        "agent": "cursor",
        "memory_key": "release_day",
        "value": "Deploys happen on Thursday",
        "classify": False,
        # These tests read the verdict in the answer.
        "wait_for_verdict": True,
    }
    base.update(kw)
    return MemorySetInput(**base)


# --- dry run -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_dry_run_returns_the_verdict_and_inserts_nothing(monkeypatch) -> None:
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="conflict", peers=[_peer()]))
    out = await write_mod.handle_memory_set(_input(dry_run=True))
    assert ch.inserts == [], "a dry run must not insert into loom.memory or memory_embeddings"
    assert calls.audit == [], "a dry run leaves no audit hash row"
    assert calls.marked == [] and calls.superseded == [] and calls.usage == []
    assert len(calls.check) == 1, "the conflict check still runs"
    assert out.dry_run is True and out.noop is True and out.version == 0
    assert out.conflict_verdict == "conflict"
    assert [p.memory_key for p in out.peers] == ["deploy_day"]
    assert out.peers[0].excerpt == "Deploys happen on Tuesday"
    assert out.peers[0].similarity == 0.91 and out.peers[0].memory_id == _PEER_ID
    assert out.peers[0].valid_at == _NOW - timedelta(days=10)
    assert "memory.update(memory_key='deploy_day'" in out.next


@pytest.mark.asyncio
async def test_dry_run_on_a_clear_write_is_empty_handed_and_silent(monkeypatch) -> None:
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    out = await write_mod.handle_memory_set(_input(dry_run=True))
    assert ch.inserts == [] and calls.audit == []
    assert out.conflict_verdict == "clear" and out.peers == [] and out.next == ""
    assert out.noop is True and out.dry_run is True


@pytest.mark.asyncio
async def test_dry_run_against_a_pinned_peer_answers_rejected_not_409(monkeypatch) -> None:
    ch, _ = _wire(
        monkeypatch,
        ConflictResult(verdict="rejected", peers=[_peer(pinned=True)], pinned_blocker_id=_PEER_ID),
    )
    out = await write_mod.handle_memory_set(_input(dry_run=True))
    assert ch.inserts == []
    assert out.conflict_verdict == "rejected" and out.noop is True
    assert "`deploy_day`, which is pinned" in out.next and "memory.update" not in out.next


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [True, False])
async def test_a_rejection_names_the_pinned_peer_not_the_closest(monkeypatch, listed) -> None:
    closest = _peer(memory_id="22222222-2222-2222-2222-222222222222", memory_key="deploy_note")
    # A verdict does not list the pinned row of another user among its peers.
    peers = [closest, _peer(similarity=0.88, pinned=True)] if listed else [closest]
    verdict = ConflictResult(verdict="rejected", peers=peers, pinned_blocker_id=_PEER_ID)
    _wire(monkeypatch, verdict)
    out = await write_mod.handle_memory_set(_input(dry_run=True))
    assert out.peers[0].memory_key == "deploy_note"
    named = "`deploy_day`, which is pinned" if listed else "a pinned memory"
    assert f"close to {named}. " in out.next and "deploy_note" not in out.next
    refusal: Any = set_commit.pinned_peer_refusal(verdict).detail
    assert out.next == f"verdict=rejected: {refusal['message']}"
    result = NS()
    _stamp_result(result, verdict, "rejected")
    assert (result.next, result.pinned_blocker_id) == (out.next, _PEER_ID)


@pytest.mark.asyncio
async def test_dry_run_merge_records_no_evidence_event(monkeypatch) -> None:
    ch, calls = _wire(
        monkeypatch,
        ConflictResult(
            verdict="merge", peers=[_peer(similarity=0.99)], existing_memory_id=_PEER_ID
        ),
        existing_by_id=_existing_row(),
    )
    out = await write_mod.handle_memory_set(_input(dry_run=True))
    assert ch.inserts == [] and calls.usage == [] and calls.audit == []
    assert out.conflict_verdict == "merge" and out.noop is True and out.memory_id == _PEER_ID


@pytest.mark.asyncio
async def test_dry_run_on_a_non_searchable_type_inserts_nothing(monkeypatch) -> None:
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    out = await write_mod.handle_memory_set(_input(memory_type="episodic", dry_run=True))
    assert ch.inserts == [] and calls.check == []
    assert out.conflict_verdict == "" and out.noop is True and out.dry_run is True


# --- real writes carry the verdict -------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("landed", ["clear", "moved"])
async def test_a_conflict_the_mark_did_not_flag_answers_clear(monkeypatch, landed: str) -> None:
    # Nothing was flagged, so there is no conflict to report or resolve.
    _wire(monkeypatch, ConflictResult(verdict="conflict", peers=[_peer()]))

    # `clear`: every peer retired before the mark; `moved`: the new row did.
    async def _not_flagged(**_: Any) -> str:
        return landed

    monkeypatch.setattr(cf, "mark_peers_conflicted", _not_flagged)
    out = await write_mod.handle_memory_set(_input())
    assert (out.conflict_verdict, out.peers, out.next) == ("clear", [], "")


@pytest.mark.asyncio
async def test_a_conflict_write_carries_verdict_peers_and_the_update_hint(monkeypatch) -> None:
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="conflict", peers=[_peer()]))
    out = await write_mod.handle_memory_set(_input())
    tables = sorted(t for t, _ in ch.inserts)
    assert tables == ["loom.memory", "loom.memory_embeddings"]
    assert len(calls.marked) == 1 and len(calls.audit) == 1
    assert out.conflict_verdict == "conflict" and out.noop is False and out.dry_run is False
    # The mark flagged the inserted row after the insert: the answer says so.
    assert out.status == "conflicted"
    assert out.version > 0
    assert [p.memory_key for p in out.peers] == ["deploy_day"]
    assert (
        out.next.startswith("verdict=conflict")
        and "memory.update(memory_key='deploy_day'" in out.next
    )


@pytest.mark.asyncio
async def test_a_refused_substitution_answers_conflict_with_only_the_peers_left_live(
    monkeypatch,
) -> None:
    # Two refined peers: one retires, the other outranks the new row and is left live.
    kept_id = "44444444-4444-4444-4444-444444444444"
    retired = _peer(similarity=0.97, agent="cursor", user_id="-", session_id="-")
    kept = _peer(memory_id=kept_id, memory_key="deploy_day_ops", similarity=0.9)
    _wire(
        monkeypatch,
        ConflictResult(verdict="refines", peers=[retired, kept], refined_peers=[retired, kept]),
    )

    async def _refuse_one(
        *,
        refused: list[str],
        replaced: list[ConflictPeer],
        flagged: set[str],
        new_memory_id: str,
        **_: Any,
    ) -> int:
        refused.append(kept_id)
        replaced.append(retired)
        flagged.add(new_memory_id)
        return 1

    monkeypatch.setattr(cf, "apply_refines", _refuse_one)
    out = await write_mod.handle_memory_set(_input())
    assert out.conflict_verdict == "conflict" and out.status == "conflicted"
    assert [p.memory_id for p in out.peers] == [kept_id]
    assert "memory.update(memory_key='deploy_day_ops'" in out.next
    # The retired row is offered for a restore, not for an update.
    assert out.next.endswith(
        "bring it back: memory.restore("
        "namespace='personal', memory_key='deploy_day', agent='cursor')."
    )
    assert out.next.count("'deploy_day'") == 1


@pytest.mark.asyncio
async def test_a_write_that_replaces_other_keys_names_the_calls_that_bring_them_back(
    monkeypatch,
) -> None:
    """A restore reads one exact identity, so the call names the namespace and the agent,
    and the user and session unless both rows hold the default. A row in a label's shadow
    has no such call."""
    own = _peer(agent="cursor", user_id="-", session_id="-")
    other = _peer(memory_id="o", memory_key="ops_day", agent="codex", user_id="-", session_id="s1")
    hidden = _peer(memory_id="h", memory_key="hidden_day", namespace="personal--derived")
    monkeypatch.setattr(set_commit, "is_shadow", lambda ns: ns.endswith("--derived"))
    peers = [own, other, hidden]
    _wire(monkeypatch, ConflictResult(verdict="refines", peers=peers, refined_peers=peers))

    async def _retire_all(*, replaced: list[ConflictPeer], **_: Any) -> int:
        replaced.extend(peers)
        return len(peers)

    monkeypatch.setattr(cf, "apply_refines", _retire_all)
    for dry_run in (True, False):
        out = await write_mod.handle_memory_set(_input(dry_run=dry_run))
        assert out.conflict_verdict == "refines"
        assert out.next.endswith(
            "bring it back: "
            "memory.restore(namespace='personal', memory_key='deploy_day', agent='cursor'); "
            "memory.restore(namespace='personal', memory_key='ops_day', agent='codex', "
            "session_id='s1')."
        )
    # A user the write and the peer share is named: a restore without it reads '-'.
    peers[:] = [_peer(agent="cursor", user_id="u1", session_id="-")]
    out = await write_mod.handle_memory_set(_input(user_id="u1"))
    assert out.next.endswith(
        "bring it back: memory.restore("
        "namespace='personal', memory_key='deploy_day', agent='cursor', user_id='u1')."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sent", "hint"),
    [
        ({}, ""),  # every peer is locked, or only a person may retire it
        ({"proposed": True}, proposal_next_hint("personal")),
        ({"proposed": True, "dry_run": True}, ""),
    ],
)
async def test_a_substitution_that_retired_nothing_names_no_restore(
    monkeypatch, sent: dict[str, Any], hint: str
) -> None:
    peer = _peer()
    _wire(monkeypatch, ConflictResult(verdict="refines", peers=[peer], refined_peers=[peer]))

    async def _retire_none(**_: Any) -> int:
        return 0

    monkeypatch.setattr(cf, "apply_refines", _retire_none)
    out = await write_mod.handle_memory_set(_input(**sent))
    assert (out.conflict_verdict, out.next) == ("refines", hint)


@pytest.mark.asyncio
async def test_an_agents_pin_that_replaces_a_row_answers_both_hints(monkeypatch) -> None:
    peer = _peer()
    _wire(monkeypatch, ConflictResult(verdict="refines", peers=[peer], refined_peers=[peer]))

    async def _retire(*, replaced: list[ConflictPeer], **_: Any) -> int:
        replaced.append(peer)
        return 1

    async def _agent(_input: Any) -> str:
        return protection.AGENT

    async def _people_only(org: str, namespace: str, **_: Any) -> frozenset[tuple[str, str]]:
        return frozenset({(org, namespace)})

    monkeypatch.setattr(cf, "apply_refines", _retire)
    monkeypatch.setattr(write_mod, "_pin_maker", _agent)
    monkeypatch.setattr(write_mod.protection_gate, "own_call", lambda: False)
    monkeypatch.setattr(write_mod.protection_gate, "of", _people_only)
    out = await write_mod.handle_memory_set(_input(pinned=True))
    assert "memory.restore(namespace='personal', memory_key='deploy_day'" in out.next
    assert out.next.endswith(protection.AGENTS_PIN)


@pytest.mark.asyncio
async def test_a_refused_substitution_whose_flag_did_not_land_answers_the_written_status(
    monkeypatch,
) -> None:
    """The kept peer outranks the new row, but its flag raised or found the new row
    replaced: nothing flagged the row. Fails when the write answers `conflicted`."""
    kept = _peer(similarity=0.9)
    _wire(monkeypatch, ConflictResult(verdict="refines", peers=[kept], refined_peers=[kept]))

    async def _refuse_unflagged(*, refused: list[str], **_: Any) -> int:
        refused.append(kept.memory_id)
        return 0

    monkeypatch.setattr(cf, "apply_refines", _refuse_unflagged)
    out = await write_mod.handle_memory_set(_input())
    assert (out.conflict_verdict, out.status) == ("conflict", "active")


@pytest.mark.asyncio
async def test_a_refused_same_key_retirement_answers_the_status_its_row_holds(
    monkeypatch,
) -> None:
    """The inline check skips the write's own key (`clear`), and an older row of the key
    outranks it: the same-key supersession flags the new row. Fails when the write
    answers `active`, or a proposal answers anything but `proposed`."""
    _, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))

    async def _refused(*, new_rows: list[dict[str, Any]], flagged: set[str], **_: Any) -> int:
        calls.superseded.append(new_rows)
        flagged |= {str(r["memory_id"]) for r in new_rows}
        return 0

    monkeypatch.setattr("server.memory.app.key_supersession.supersede_same_key_rows", _refused)
    out = await write_mod.handle_memory_set(_input())
    assert (out.conflict_verdict, out.status) == ("clear", "conflicted")
    proposal = await write_mod.handle_memory_set(_input(memory_key="other_day", proposed=True))
    assert proposal.status == "proposed"


@pytest.mark.asyncio
async def test_a_proposal_with_a_conflict_verdict_answers_proposed(monkeypatch) -> None:
    """The mark lands and flags its peers; the proposal keeps its status. Fails when it
    answers `conflicted`."""
    _wire(monkeypatch, ConflictResult(verdict="conflict", peers=[_peer()]))
    out = await write_mod.handle_memory_set(_input(proposed=True))
    assert out.status == "proposed"


@pytest.mark.asyncio
async def test_a_clear_write_has_an_empty_next_and_no_peers(monkeypatch) -> None:
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    out = await write_mod.handle_memory_set(_input())
    assert len(ch.inserts) == 2
    assert (
        out.conflict_verdict == "clear" and out.peers == [] and out.next == "" and out.noop is False
    )
    assert out.status == "active"


@pytest.mark.asyncio
async def test_the_answer_holds_the_stored_row_for_in_process_callers(monkeypatch) -> None:
    # Off the wire: a caller ranks the row it wrote without reading it back.
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    out = await write_mod.handle_memory_set(_input())
    [stored] = [row for table, rows in ch.inserts if table == "loom.memory" for row in rows]
    assert out._row == stored and out._row["memory_id"] == out.memory_id
    assert "_row" not in out.model_dump()
    dry = await write_mod.handle_memory_set(_input(dry_run=True))
    assert dry.noop is True and dry._row == {}


@pytest.mark.asyncio
async def test_a_merge_is_a_noop_with_an_evidence_event(monkeypatch) -> None:
    ch, calls = _wire(
        monkeypatch,
        ConflictResult(
            verdict="merge", peers=[_peer(similarity=0.99)], existing_memory_id=_PEER_ID
        ),
        existing_by_id=_existing_row(),
    )
    out = await write_mod.handle_memory_set(_input())
    assert ch.inserts == []
    assert calls.usage and calls.usage[0]["event_type"] == "evidence"
    assert calls.usage[0]["memory_id"] == _PEER_ID
    assert out.noop is True and out.conflict_verdict == "merge" and out.memory_id == _PEER_ID
    assert out.peers[0].memory_key == "deploy_day"
    # The call named release_day, which holds no row: the answer names the key that does.
    assert out.merged_into_key == "deploy_day" and out.status == ""
    assert out.next == (
        "verdict=merge: nothing was stored under this key. Loom already holds this fact as "
        "'deploy_day', so read or revise it there (memory.get(memory_key='deploy_day'))."
    )


@pytest.mark.asyncio
async def test_a_merge_into_another_users_row_names_that_user(monkeypatch) -> None:
    """A namespace-wide token writes with no user and merges into a row filed under
    `alice`. Fails when the call it names reads the key under the caller's user, which
    misses, or a repeated merge says twice that loom holds the fact."""
    _wire(
        monkeypatch,
        ConflictResult(
            verdict="merge", peers=[_peer(similarity=0.99)], existing_memory_id=_PEER_ID
        ),
        existing_by_id=_existing_row(evidence_count=3, user_id="alice"),
    )
    out = await write_mod.handle_memory_set(_input())
    assert "memory.get(memory_key='deploy_day', user_id='alice')" in out.next
    assert "memory.set(memory_key='deploy_day', user_id='alice', value=..., pinned=true)" in (
        out.next
    )
    assert out.next.count("already holds this fact") == 1, out.next


@pytest.mark.asyncio
async def test_a_merge_into_a_row_outside_the_read_scope_names_no_key(monkeypatch) -> None:
    """Fails when `next` or `merged_into_key` names the key of a row the caller may not
    read."""
    _wire(
        monkeypatch,
        ConflictResult(verdict="merge", peers=[], existing_memory_id=_PEER_ID),
        existing_by_id=_existing_row(),
    )
    monkeypatch.setattr(set_commit, "_peer_in_read_scope", lambda _row: False)
    out = await write_mod.handle_memory_set(_input())
    assert (out.noop, out.memory_id, out.merged_into_key) == (True, "", "")
    assert "deploy_day" not in out.next


@pytest.mark.asyncio
async def test_a_repeated_merge_names_a_pinned_set(monkeypatch) -> None:
    _, _ = _wire(
        monkeypatch,
        ConflictResult(
            verdict="merge", peers=[_peer(similarity=0.99)], existing_memory_id=_PEER_ID
        ),
        existing_by_id=_existing_row(evidence_count=3),
    )
    out = await write_mod.handle_memory_set(_input())
    assert "memory.set(memory_key='deploy_day', value=..., pinned=true)" in out.next


@pytest.mark.asyncio
async def test_a_merge_after_an_unfolded_merge_names_a_pinned_set(monkeypatch) -> None:
    """The row still holds its write's count; an earlier merge's evidence event in the
    usage totals is enough to make this merge a repeat."""
    ch, _ = _wire(
        monkeypatch,
        ConflictResult(
            verdict="merge", peers=[_peer(similarity=0.99)], existing_memory_id=_PEER_ID
        ),
        existing_by_id=_existing_row(evidence_count=1),
    )
    ch.usage_totals = [
        {"memory_id": _PEER_ID, "evidence_count": 1, "recall_count": 0, "last_recalled_at": None}
    ]
    out = await write_mod.handle_memory_set(_input())
    assert "memory.set(memory_key='deploy_day', value=..., pinned=true)" in out.next


@pytest.mark.asyncio
async def test_a_merge_without_cosine_peers_names_the_row_it_merged_into(monkeypatch) -> None:
    _, _ = _wire(
        monkeypatch,
        ConflictResult(verdict="merge", peers=[], existing_memory_id=_PEER_ID),
        existing_by_id=_existing_row(reinforcement_count=2),
    )
    out = await write_mod.handle_memory_set(_input())
    assert [p.memory_key for p in out.peers] == ["deploy_day"]
    assert out.peers[0].excerpt == "Deploys happen on Tuesday" and out.peers[0].similarity == 1.0
    assert "pinned=true" in out.next


@pytest.mark.asyncio
async def test_a_duplicate_write_keeps_duplicate_of_and_adds_the_verdict(monkeypatch) -> None:
    ch, _ = _wire(
        monkeypatch,
        ConflictResult(
            verdict="duplicate", peers=[_peer(similarity=0.98)], duplicate_of_id=_PEER_ID
        ),
    )
    out = await write_mod.handle_memory_set(_input())
    assert len(ch.inserts) == 2
    assert out.duplicate_of == _PEER_ID and out.conflict_verdict == "duplicate"
    assert out.next == "" and out.peers[0].memory_id == _PEER_ID


# --- shapes -------------------------------------------------------------------


def test_peers_are_closest_first_and_capped_at_five() -> None:
    peers = [
        _peer(memory_id=f"id{i}", memory_key=f"k{i}", similarity=0.85 + i / 100) for i in range(7)
    ]
    out = set_commit.set_peers(NS(verdict="conflict", peers=peers, refined_peers=[]))
    assert len(out) == 5
    assert [p.memory_key for p in out] == ["k6", "k5", "k4", "k3", "k2"]


def test_refined_peers_are_listed_once() -> None:
    p = _peer()
    out = set_commit.set_peers(NS(verdict="refines", peers=[p], refined_peers=[p]))
    assert [x.memory_id for x in out] == [_PEER_ID]


def test_a_peer_names_its_class_when_it_was_copied() -> None:
    """A copied peer's excerpt is fenced over MCP by the class it names; a peer whose class
    was not read reads as copied, and one written in Loom names none."""
    peers = [
        _peer(memory_id=f"id{i}", similarity=0.9 - i / 100, source_class=cls)
        for i, cls in enumerate(["external", "asserted", ""])
    ]
    out = set_commit.set_peers(NS(verdict="conflict", peers=peers, refined_peers=[]))
    assert [p.source_class for p in out] == ["external", "", "imported"]


def test_excerpt_drops_json_quotes_and_clips() -> None:
    assert set_peer_excerpt('"Tuesday"') == "Tuesday"
    assert set_peer_excerpt("a  b\n c") == "a b c"
    long = set_peer_excerpt("x" * 500)
    assert len(long) == 200 and long.endswith("…")


def test_next_hint_is_empty_on_the_common_cases() -> None:
    peer = MemorySetPeer(memory_key="k", similarity=0.9)
    assert set_next_hint("clear", []) == ""
    assert set_next_hint("duplicate", [peer]) == ""
    assert set_next_hint("refines", [peer]) == ""
    assert set_next_hint("merge", [peer]) == ""
    assert set_next_hint("conflict", []) == ""
    # The peer left live is outside the read scope: the answer still names what it retired.
    assert set_next_hint("conflict", [], restore=["memory.restore(memory_key='k')"]) == (
        "verdict=conflict: this write replaces what another key held. If both are true, "
        "bring it back: memory.restore(memory_key='k')."
    )
    assert "memory.update(memory_key='k'" in set_next_hint("conflict", [peer])
    assert "memory.set(memory_key='k', value=..., pinned=true)" in set_next_hint(
        "merge", [peer], repeated_merge=True
    )
    unlinked = set_next_hint("merge", [peer], relations_unlinked=UNLINKED_NOT_YOURS)
    # Restating them would merge again: no call is suggested.
    assert (
        unlinked == "verdict=merge: relations not linked: this merged into a row that is not yours."
    )
    both = set_next_hint(
        "merge", [peer], repeated_merge=True, relations_unlinked=UNLINKED_NOT_YOURS
    )
    assert both.startswith(unlinked) and "pinned=true" in both
    assert both.count("verdict=merge") == 1
    elsewhere = set_next_hint("merge", [peer], merged_into_key="k")
    assert "Loom already holds this fact as 'k'" in elsewhere
    assert "memory.get(memory_key='k')" in elsewhere


def test_the_noop_lands_on_the_agent_events_row() -> None:
    out = MemorySetOutput(version=0, conflict_verdict="merge", noop=True, memory_id=_PEER_ID)
    projected = project_result(out)
    assert projected["out_conflict_verdict"] == "merge"
    assert projected["out_noop"] == "true"


def test_bulk_rows_carry_the_verdict_peers_and_next() -> None:
    from server.memory.api.models_bulk import _BulkSetResult
    from server.memory.app.bulk_verdicts import apply_bulk_verdicts

    memory_rows = [
        {"memory_key": f"k{i}", "memory_id": f"id{i}", "status": "active"} for i in range(3)
    ]
    embedding_rows = [{"memory_key": f"k{i}", "status": "active"} for i in range(3)]
    results = [_BulkSetResult(memory_key=f"k{i}", version=100 + i) for i in range(3)]
    verdicts = {
        0: ConflictResult(verdict="conflict", peers=[_peer()]),
        1: ConflictResult(
            verdict="merge", peers=[_peer(similarity=0.99)], existing_memory_id=_PEER_ID
        ),
        2: ConflictResult(verdict="refines", peers=[_peer()], refined_peers=[_peer()]),
    }
    # The merged row (1) does not land.
    landed = {id(memory_rows[0]), id(memory_rows[2])}
    apply_bulk_verdicts(
        memory_rows, embedding_rows, [0, 1, 2], results, verdicts, stale_rows=(), landed_rows=landed
    )
    assert results[0].conflict_verdict == "conflict"
    assert results[0].peers[0].memory_key == "deploy_day"
    assert "memory.update(memory_key='deploy_day'" in results[0].next
    assert (
        results[1].conflict_verdict == "merge" and results[1].version == 0 and results[1].next == ""
    )
    # Nothing is retired yet: `_answer_refines` names what was.
    assert results[2].conflict_verdict == "refines" and results[2].next == ""


def test_set_input_dry_run_defaults_off_and_output_defaults_are_empty() -> None:
    assert _input().dry_run is False
    out = MemorySetOutput(version=1)
    assert out.conflict_verdict == "" and out.peers == [] and out.next == ""
    assert out.noop is False and out.dry_run is False


@pytest.mark.asyncio
async def test_only_a_stored_write_is_judged_against_the_scan_ceiling(monkeypatch) -> None:
    from server.memory.app import scan_ceiling

    flagged: list[tuple[str, str]] = []
    monkeypatch.setattr(scan_ceiling, "flag_write", lambda org, ns: flagged.append((org, ns)))
    ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    await write_mod.handle_memory_set(_input(dry_run=True))
    assert flagged == [] and ch.inserts == []
    await write_mod.handle_memory_set(_input())
    assert flagged == [("test", "personal")] and ch.inserts
    # a merge stores nothing either
    _wire(
        monkeypatch,
        ConflictResult(
            verdict="merge", peers=[_peer(similarity=0.99)], existing_memory_id=_PEER_ID
        ),
        existing_by_id=_existing_row(),
    )
    assert (await write_mod.handle_memory_set(_input())).noop
    assert flagged == [("test", "personal")]


# --- the restate probe: the replaced value's restatements (`restates`) ---------

_OWN_ID = "55555555-5555-5555-5555-555555555555"


class _CountingEmbedder(_Embedder):
    """Each provider request recorded."""

    def __init__(self) -> None:
        self.requests: list[list[str]] = []

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.requests.append(list(texts))
        return [[float(i), 0.0, 0.0, 1.0] for i in range(len(texts))]


def _revise(monkeypatch: pytest.MonkeyPatch, **cfg: Any) -> tuple[_CountingEmbedder, list[Any]]:
    """`_wire` with a live row of `release_day` under the key, a counting embedder, the
    write config `cfg` when given, and the restate probes the write ran."""
    from server.memory.app import restates
    from server.memory.domain.conflicts import WriteConfig

    _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    head = _existing_row().model_copy(
        update={"memory_id": _OWN_ID, "memory_key": "release_day", "content_sha256": "sha-t"}
    )

    async def by_key(*_: Any, **__: Any) -> MemoryRow | None:
        return head

    monkeypatch.setattr("server.memory.store.get_by_key", by_key)
    monkeypatch.setattr("server.memory.store.get_by_key_for_write", by_key)
    pair_read_from(monkeypatch, by_key)
    embedder = _CountingEmbedder()
    monkeypatch.setattr(mem_handlers, "get_embedder", lambda: embedder)
    monkeypatch.setattr("server.memory.app.write.get_embedder", lambda: embedder)
    if cfg:

        async def prefetch(*_: Any) -> WriteConfig:
            return WriteConfig(**cfg)

        monkeypatch.setattr(cf, "prefetch_write_config", prefetch)
    probes: list[Any] = []

    async def read(probe: Any, *_: Any) -> list[dict[str, Any]]:
        probes.append(probe)
        return []

    monkeypatch.setattr(restates, "_read_restaters", read)
    return embedder, probes


@pytest.mark.asyncio
async def test_a_revision_embeds_the_replaced_value_in_the_same_request(monkeypatch) -> None:
    embedder, probes = _revise(monkeypatch)
    out = await write_mod.handle_memory_set(_input())
    assert out.memory_id == _OWN_ID
    (request,) = embedder.requests  # value, key, then the replaced value
    assert len(request) == 3 and "Thursday" in request[0] and "Tuesday" in request[-1]
    (probe,) = probes
    assert (probe.successor_id, probe.successor_key, probe.op) == (
        _OWN_ID,
        "release_day",
        "memory.set",
    )
    assert probe.new_value == '"Deploys happen on Thursday"' and probe.retired_sha == "sha-t"
    assert probe.retired_embedding == [2.0, 0.0, 0.0, 1.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["new_key", "dry_run", "proposal"])
async def test_a_new_key_dry_run_or_proposal_embeds_no_replaced_value(
    monkeypatch, case: str
) -> None:
    embedder, probes = _revise(monkeypatch)
    if case == "new_key":

        async def no_head(*_: Any, **__: Any) -> None:
            return None

        monkeypatch.setattr("server.memory.store.get_by_key", no_head)
        monkeypatch.setattr("server.memory.store.get_by_key_for_write", no_head)
        pair_read_from(monkeypatch, no_head)
    if case == "proposal":
        # A proposal lands only over a key that holds no fact: a pending proposal here.
        pending = _existing_row().model_copy(
            update={"memory_id": _OWN_ID, "memory_key": "release_day", "status": "proposed"}
        )

        async def proposal_head(*_: Any, **__: Any) -> MemoryRow:
            return pending

        monkeypatch.setattr("server.memory.store.get_by_key", proposal_head)
        pair_read_from(monkeypatch, proposal_head)
    await write_mod.handle_memory_set(
        _input(dry_run=case == "dry_run", proposed=case == "proposal")
    )
    assert embedder.requests and all(len(r) <= 2 for r in embedder.requests)
    assert all("Tuesday" not in text for r in embedder.requests for text in r)
    assert probes == []


@pytest.mark.asyncio
async def test_a_retyped_set_probes_the_type_it_replaced_and_the_new_one(monkeypatch) -> None:
    _, probes = _revise(monkeypatch)
    await write_mod.handle_memory_set(_input(memory_type="preference"))
    (probe,) = probes
    assert (probe.retired_type, probe.successor_type) == ("semantic", "preference")


@pytest.mark.asyncio
@pytest.mark.parametrize("memory_type", ["episodic", "profile"])
async def test_a_set_retyped_to_a_type_with_no_vectors_probes_nothing(
    monkeypatch, memory_type: str
) -> None:
    """A row with no vector is compared with no other: the plain insert embeds nothing,
    the replaced value included, and runs no probe."""
    embedder, probes = _revise(monkeypatch)
    out = await write_mod.handle_memory_set(_input(memory_type=memory_type))
    assert out.memory_id == _OWN_ID and out.version > 0
    assert embedder.requests == [] and probes == []


@pytest.mark.asyncio
async def test_the_probe_reuses_the_write_config(monkeypatch) -> None:
    from server.memory.domain.conflicts import WriteConfig

    cfg = {"threshold": 0.8, "policy": "auto_reinforce", "allowlisted": {}}
    _, probes = _revise(monkeypatch, memory_type="semantic", **cfg)
    await write_mod.handle_memory_set(_input())
    (probe,) = probes
    assert probe.cfg == WriteConfig(memory_type="semantic", **cfg)
