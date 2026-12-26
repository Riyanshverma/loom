"""A run's rows stop competing at full standing when the run completes
(they are demoted, not reset)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta
from typing import Any

import anyio
import pytest

from server.memory.app import projection_failures as pf
from server.memory.app import run_retention as rr
from server.memory.app.expiry import FailedMirrors
from server.memory.domain import protection
from server.memory.store import protection_gate
from server.memory.store.pg_memory import SourceDeletedError
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.memory_rows import memory_head

T0 = datetime(2026, 9, 12, 18, 0, 0)


def _row(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "memory_id": "m1",
        "memory_key": "k1",
        "memory_type": "semantic",
        "pinned": 0,
        "verified_at": None,
        "status": "active",
        "locked": 0,
    }
    row.update(over)
    return row


def test_select_retains_pinned_verified_promoted_non_facts_and_non_active() -> None:
    rows = [
        _row(memory_id="m1", memory_key="fact"),
        _row(memory_id="m2", memory_key="pinned", pinned=1),
        _row(memory_id="m3", memory_key="verified", verified_at=T0),
        _row(memory_id="m4", memory_key="shared"),
        _row(memory_id="m5", memory_key="obs", memory_type="episodic"),
        _row(memory_id="m6", memory_key="lesson", memory_type="reflection"),
        _row(memory_id="m7", memory_key="old", status="superseded"),
        _row(memory_id="m8", memory_key="contested", status="conflicted"),
        _row(memory_id="", memory_key="noid"),
    ]
    act, retained = rr.select(rows, promoted_keys={"shared"})
    assert [r["memory_id"] for r in act] == ["m1", "m8"]
    assert retained == 7


def test_demoted_confidence_scales_with_floor() -> None:
    assert rr.demoted_confidence(0.8, factor=0.5, floor=0.05) == 0.4
    assert rr.demoted_confidence(0.05, factor=0.5, floor=0.05) == 0.05
    assert rr.demoted_confidence(1.7, factor=0.5, floor=0.05) == 0.85


class _FakeCH:
    def __init__(self, rows: list[dict[str, Any]], shared: list[str]) -> None:
        self.rows, self.shared = rows, shared
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((sql, params or {}))
        if "loom.shared" in sql:
            return [{"memory_key": k} for k in self.shared]
        return self.rows


class _Existing:
    """The live row `write_versions_by_ids` hands the update: identity and confidence."""

    def __init__(self, confidence: float) -> None:
        self.confidence = confidence
        self.org, self.namespace, self.memory_id = "o", "n", "m1"
        self.agent, self.user_id, self.session_id = "a", "-", "-"
        self.memory_key = "fact"
        self.tags = ["review"]
        self.version = 1


def _overrides(update: dict[str, Any]) -> dict[str, Any]:
    """The update's columns but its version, which the webhook event repeats."""
    assert isinstance(update.pop("version"), int)
    return update


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_keep_is_a_no_op_and_touches_nothing(monkeypatch) -> None:
    ch = _FakeCH([_row()], [])
    counts = _run(
        rr.apply(
            org="o",
            namespace="n",
            run_id="r1",
            mode="keep",
            ch=ch,
            demote_factor=0.5,
            demote_floor=0.05,
            expire_days=7,
            source_operation="run.complete",
        )
    )
    assert counts.as_dict() == {"retained": 0, "demoted": 0, "expiring": 0}
    assert ch.calls == []


def test_demote_writes_scaled_confidence_and_mirrors_it(monkeypatch) -> None:
    from server.memory import store as memory_repo
    from server.memory.app import apply as memory_apply

    written: list[tuple[list[str], dict[str, Any]]] = []
    versions: list[int] = []
    mirrored: list[tuple[str, dict[str, Any]]] = []

    async def fake_write(
        org: str, ids: list[str], update: Any, *, namespace: str, ch: Any = None, **_: Any
    ) -> int:
        changed = update(_Existing(0.8))
        versions.append(changed["version"])
        written.append((ids, _overrides(changed)))
        return len(ids)

    async def fake_mirror(row: Any, *, failed: FailedMirrors, **overrides: Any) -> None:
        # The mirror is a versioned re-emit with the changed columns.
        mirrored.append({**overrides, "key": row.memory_key, "for": failed.source_operation})

    monkeypatch.setattr(memory_repo, "write_versions_by_ids", fake_write)
    monkeypatch.setattr(memory_apply, "mirror", fake_mirror)
    ch = _FakeCH(
        [
            _row(memory_id="m1", memory_key="fact"),
            _row(memory_id="m2", memory_key="locked", locked=1),
            _row(memory_id="m3", memory_key="shared"),
        ],
        shared=["shared"],
    )
    counts = _run(
        rr.apply(
            org="o",
            namespace="n",
            run_id="r1",
            mode="demote",
            ch=ch,
            now=T0,
            demote_factor=0.5,
            demote_floor=0.05,
            expire_days=7,
            source_operation="run.complete",
        )
    )
    assert counts.as_dict() == {"retained": 2, "demoted": 1, "expiring": 0}
    assert written == [(["m1"], {"confidence": 0.4})]
    # at the memory row's version: a later write's search row is left as it is
    assert mirrored == [
        {"confidence": 0.4, "version": versions[0], "key": "fact", "for": "run.complete"}
    ]
    # The run's rows are selected by run_id; the shared check saw only unlocked keys.
    sql, params = ch.calls[0]
    assert "run_id = {rid:String}" in sql and params["rid"] == "r1"
    assert ch.calls[1][1]["keys"] == ["fact", "shared"]


def test_expire_sets_expiry_and_demote_post_action(monkeypatch) -> None:
    from server.memory import store as memory_repo
    from server.memory.app import apply as memory_apply

    written: list[dict[str, Any]] = []
    versions: list[int] = []
    mirrored: list[tuple[str, dict[str, Any]]] = []

    async def fake_write(
        org: str, ids: list[str], update: Any, *, namespace: str, ch: Any = None, **_: Any
    ) -> int:
        changed = update(_Existing(0.8))
        versions.append(changed["version"])
        written.append(_overrides(changed))
        return len(ids)

    async def fake_mirror(row: Any, *, failed: FailedMirrors, **overrides: Any) -> None:
        mirrored.append({**overrides, "for": failed.source_operation})

    monkeypatch.setattr(memory_repo, "write_versions_by_ids", fake_write)
    monkeypatch.setattr(memory_apply, "mirror", fake_mirror)
    ch = _FakeCH([_row(memory_id="m1", memory_key="fact")], shared=[])
    counts = _run(
        rr.apply(
            org="o",
            namespace="n",
            run_id="r1",
            mode="expire",
            ch=ch,
            now=T0,
            demote_factor=0.5,
            demote_floor=0.05,
            expire_days=7,
            source_operation="run.complete",
        )
    )
    assert counts.as_dict() == {"retained": 0, "demoted": 0, "expiring": 1}
    assert written == [
        {
            "expires_at": T0 + timedelta(days=7),
            "on_expire": "demote",
            "expire_reason": "run r1 completed (retain=expire)",
        }
    ]
    assert mirrored == [
        {"expires_at": T0 + timedelta(days=7), "version": versions[0], "for": "run.complete"}
    ]


def test_apply_is_fail_open() -> None:
    class _Boom:
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            raise RuntimeError("keeper session expired")

    counts = _run(
        rr.apply(
            org="o",
            namespace="n",
            run_id="r1",
            mode="demote",
            ch=_Boom(),
            demote_factor=0.5,
            demote_floor=0.05,
            expire_days=7,
            source_operation="run.complete",
        )
    )
    assert counts.as_dict() == {"retained": 0, "demoted": 0, "expiring": 0}


# ------------------------------------------------- the rows one write added to the run


def _uuid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_read_narrowed_to_ids_returns_those_rows_of_the_run_alone() -> None:
    """The retention read on the production table. Fails when a read that names ids
    returns another row of the run (the close revised that one), a row of another run
    that carries a named id, or a tombstoned row."""
    rows = [
        # memory_key, run_id, tombstoned_at
        ("early", "r1", "NULL"),
        ("late", "r1", "NULL"),
        ("elsewhere", "r2", "NULL"),
        ("gone", "r1", "now()"),
    ]
    ids = {key: _uuid(n) for n, (key, _, _) in enumerate(rows, 1)}
    values = ", ".join(
        f"('o', 'n', 'a', '{key}', 'semantic', 'v', 1, '{ids[key]}', '{run}', {gone})"
        for key, run, gone in rows
    )
    ch = LocalCH(
        ddl("memory"),
        "INSERT INTO loom.memory (org, namespace, agent, memory_key, memory_type, value, "
        f"version, memory_id, run_id, tombstoned_at) VALUES {values}",
    )

    def keys(memory_ids: list[str] | None) -> list[str]:
        read = rr.load_run_rows(
            ch, org="o", namespace="n", run_id="r1", limit=10, memory_ids=memory_ids
        )
        return [r["memory_key"] for r in _run(read)]

    assert keys(None) == ["early", "late"]
    assert keys([ids["late"], ids["elsewhere"], ids["gone"]]) == ["late"]
    assert keys([]) == []


def test_apply_with_no_ids_reads_nothing() -> None:
    """Fails when a write that inserted no row costs the run's read, or falls through
    to every row of the run."""
    ch = _FakeCH([_row()], [])
    counts = _run(
        rr.apply(
            org="o",
            namespace="n",
            run_id="r1",
            mode="demote",
            ch=ch,
            demote_factor=0.5,
            demote_floor=0.05,
            expire_days=7,
            source_operation="run.complete",
            memory_ids=[],
        )
    )
    assert counts.as_dict() == {"retained": 0, "demoted": 0, "expiring": 0}
    assert ch.calls == []


# ---------------------------------------------------------------- the embeddings mirror


def _head(n: int, **cols: Any) -> Any:
    """The live head `write_versions_by_ids` reads for memory id `n`, under key `k<n>`."""
    return memory_head(
        org="o",
        namespace="n",
        agent="a",
        session_id="s1",
        memory_id=f"00000000-0000-0000-0000-{n:012d}",
        memory_key=f"k{n}",
        **cols,
    )


class _Store:
    """The store under `apply` and the real `mirror`: the heads by id, the columns
    written to each key's memory row, and each key's embeddings re-emit (refused for
    the keys in `refuses`)."""

    def __init__(self, heads: list[Any], refuses: frozenset[str] = frozenset()) -> None:
        self.heads = {str(h.memory_id): h for h in heads}
        self.refuses = refuses
        self.written: dict[str, dict[str, Any]] = {}
        self.versions: dict[str, int] = {}  # the version each key's memory row was written at
        self.reemitted: dict[tuple[str, ...], dict[str, Any]] = {}

    def run_rows(self) -> list[dict[str, Any]]:
        """What the retention read returns for these heads."""
        return [_row(memory_id=mid, memory_key=h.memory_key) for mid, h in self.heads.items()]

    async def write_versions_by_ids(
        self, org: str, ids: list[str], update: Any, *, namespace: str, ch: Any = None, **_: Any
    ) -> int:
        for mid in ids:
            changed = update(self.heads[mid])
            self.versions[self.heads[mid].memory_key] = changed["version"]
            self.written[self.heads[mid].memory_key] = _overrides(changed)
        return len(ids)

    async def reemit_embedding_rows_for_keys(
        self, items: list[tuple[tuple[str, ...], dict[str, Any]]], **_: Any
    ) -> int:
        for identity, overrides in items:
            if identity[-1] in self.refuses:
                raise RuntimeError("the insert was refused")
            self.reemitted[identity] = overrides
        return len(items)


def _retain(monkeypatch: pytest.MonkeyPatch, store: _Store, mode: str) -> rr.Counts:
    """`apply` in `mode` over the store's heads, at T0, with the real `mirror`."""
    from server.memory import store as memory_repo

    monkeypatch.setattr(memory_repo, "write_versions_by_ids", store.write_versions_by_ids)
    monkeypatch.setattr(
        memory_repo, "reemit_embedding_rows_for_keys", store.reemit_embedding_rows_for_keys
    )
    counts: rr.Counts = _run(_apply(store, mode))
    return counts


async def _apply(store: _Store, mode: str) -> rr.Counts:
    return await rr.apply(
        org="o",
        namespace="n",
        run_id="r1",
        mode=mode,
        ch=_FakeCH(store.run_rows(), shared=[]),
        now=T0,
        demote_factor=0.5,
        demote_floor=0.05,
        expire_days=7,
        source_operation="run.complete",
    )


def _identity(key: str) -> tuple[str, ...]:
    return ("o", "n", "a", "-", "s1", key)


async def _nothing(*_: Any, **__: Any) -> None:
    return None


def test_demote_reemits_each_revised_keys_embeddings_at_the_demoted_confidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the mirror is handed a row without what it reads: nothing is
    re-emitted, so search keeps ranking the run's rows at the confidence they had."""
    store = _Store([_head(1, confidence=0.8), _head(2, confidence=0.3)])
    counts = _retain(monkeypatch, store, "demote")
    assert store.written == {"k1": {"confidence": 0.4}, "k2": {"confidence": 0.15}}
    # at the memory row's version: a later write's search row is left as it is
    assert store.reemitted == {
        _identity("k1"): {"confidence": 0.4, "version": store.versions["k1"]},
        _identity("k2"): {"confidence": 0.15, "version": store.versions["k2"]},
    }
    assert counts.as_dict() == {"retained": 0, "demoted": 2, "expiring": 0}


def test_expire_reemits_each_revised_keys_embeddings_with_the_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the mirror does not run: the embeddings rows keep no expiry, so
    search serves the run's rows past it, until the sweep's pass."""
    store = _Store([_head(1), _head(2)])
    counts = _retain(monkeypatch, store, "expire")
    expiry = T0 + timedelta(days=7)
    assert {k: w["expires_at"] for k, w in store.written.items()} == {"k1": expiry, "k2": expiry}
    assert store.reemitted == {
        _identity("k1"): {"expires_at": expiry, "version": store.versions["k1"]},
        _identity("k2"): {"expires_at": expiry, "version": store.versions["k2"]},
    }
    assert counts.as_dict() == {"retained": 0, "demoted": 0, "expiring": 2}


def test_a_high_row_is_revised_and_counted_and_nothing_is_reemitted_for_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 'high' head keeps no vector. Fails when its mirror runs (a copy of a vector it
    must not have) or when the row is left out of the write or the count."""
    store = _Store([_head(1, confidence=0.8), _head(2, confidence=0.8, sensitivity="high")])
    counts = _retain(monkeypatch, store, "demote")
    assert store.written == {"k1": {"confidence": 0.4}, "k2": {"confidence": 0.4}}
    assert store.reemitted == {
        _identity("k1"): {"confidence": 0.4, "version": store.versions["k1"]}
    }
    assert counts.demoted == 2


@pytest.mark.parametrize("mode", ["demote", "expire"])
def test_a_head_its_writer_stamped_ahead_of_this_clock_is_revised_above_it(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Fails when the revision takes a bare drawn version: under a head whose writer's
    clock ran ahead it lands below the head and loses to it, while the count says the
    row changed."""
    from server.memory import store as memory_repo

    ahead = memory_repo.next_version() + 10**15  # about 12 days ahead
    store = _Store([_head(1, confidence=0.8, version=ahead)])
    counts = _retain(monkeypatch, store, mode)
    assert store.versions["k1"] > ahead
    assert counts.as_dict()["demoted" if mode == "demote" else "expiring"] == 1


@pytest.mark.parametrize(("mode", "counted"), [("demote", "demoted"), ("expire", "expiring")])
def test_one_keys_refused_reemit_keeps_the_count_and_the_other_keys_mirrors(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, mode: str, counted: str
) -> None:
    """Fails when one key's mirror failure stops the loop (the later keys keep their
    old embeddings rows) or zeroes the count of memory rows already revised."""
    monkeypatch.setattr(pf, "insert_projection_failures", _nothing)
    store = _Store([_head(1), _head(2), _head(3)], refuses=frozenset({"k2"}))
    mirror_log = "server.memory.app.apply"
    with caplog.at_level(logging.WARNING, logger=mirror_log):
        counts = _retain(monkeypatch, store, mode)
    assert sorted(store.written) == ["k1", "k2", "k3"]
    assert sorted(store.reemitted) == [_identity("k1"), _identity("k3")]
    assert getattr(counts, counted) == 3
    # The failed key is named in the log, once.
    (warning,) = [r.getMessage() for r in caplog.records if r.name == mirror_log]
    assert "embeddings mirror failed for k2" in warning


@pytest.mark.parametrize("mode", ["demote", "expire"])
def test_a_refused_mirror_is_recorded_for_the_repair(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Search reads the vector row's own expiry and confidence: the keys whose mirror was
    refused are recorded as demotes, which the repair replays by copying each head, in
    one failure for the run's rows rather than one waited insert per key."""
    recorded: list[list[dict[str, Any]]] = []

    async def record(rows: Any, **_: Any) -> None:
        recorded.append(rows)

    monkeypatch.setattr(pf, "insert_projection_failures", record)
    store = _Store([_head(1), _head(2), _head(3)], refuses=frozenset({"k1", "k3"}))
    _retain(monkeypatch, store, mode)
    [[failure]] = recorded
    assert (failure["projection"], failure["source_operation"], failure["memory_keys"]) == (
        pf.EXPIRY_MIRROR,
        "run.complete",
        ["k1", "k3"],
    )
    assert json.loads(failure["payload"])["items"] == [
        [list(_identity(k)), store.versions[k], "demote"] for k in ("k1", "k3")
    ]


@pytest.mark.parametrize("mode", ["demote", "expire"])
def test_a_retention_cancelled_mid_mirror_still_records_the_refused_mirrors(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """A retention cancelled while it mirrors its rows still records the mirrors refused
    before: anyio cancels again at each await, so the record runs to its end outside the
    cancelled call rather than at an insert the cancel stops."""
    from server.memory import store as memory_repo

    recorded: list[list[dict[str, Any]]] = []

    async def record(rows: Any, **_: Any) -> None:
        await asyncio.sleep(0.01)  # the insert waits on the server
        recorded.append(rows)

    store = _Store([_head(1), _head(2), _head(3)], refuses=frozenset({"k1"}))
    scopes: list[anyio.CancelScope] = []

    async def reemit(items: list[tuple[tuple[str, ...], dict[str, Any]]], **kw: Any) -> int:
        if items[0][0][-1] == "k2":
            scopes[0].cancel()  # the caller goes away while k2's mirror is in flight
            await asyncio.sleep(1)
        return await store.reemit_embedding_rows_for_keys(items, **kw)

    async def cancelled() -> bool:
        with anyio.CancelScope() as scope:
            scopes.append(scope)
            await _apply(store, mode)
        return scope.cancelled_caught

    monkeypatch.setattr(pf, "insert_projection_failures", record)
    monkeypatch.setattr(memory_repo, "write_versions_by_ids", store.write_versions_by_ids)
    monkeypatch.setattr(memory_repo, "reemit_embedding_rows_for_keys", reemit)
    assert _run(cancelled())
    assert sorted(store.written) == ["k1", "k2", "k3"] and store.reemitted == {}
    [[failure]] = recorded
    assert (failure["source_operation"], failure["memory_keys"]) == ("run.complete", ["k1"])
    assert json.loads(failure["payload"])["items"] == [
        [list(_identity("k1")), store.versions["k1"], "demote"]
    ]


@pytest.mark.parametrize(("mode", "counted"), [("demote", "demoted"), ("expire", "expiring")])
def test_the_count_is_the_rows_written_whatever_the_mirror_does(
    monkeypatch: pytest.MonkeyPatch, mode: str, counted: str
) -> None:
    """The count is set when the memory write returns. Fails when an error the mirror
    does not catch itself leaves the answer at 0 for rows that were revised."""
    from server.memory.app import apply as memory_apply

    async def broken_mirror(row: Any, **overrides: Any) -> None:
        raise AttributeError("the mirror read a field its row lacks")

    monkeypatch.setattr(memory_apply, "mirror", broken_mirror)
    store = _Store([_head(1), _head(2)])
    counts = _retain(monkeypatch, store, mode)
    assert sorted(store.written) == ["k1", "k2"]
    assert getattr(counts, counted) == 2


@pytest.mark.parametrize(("mode", "counted"), [("demote", "demoted"), ("expire", "expiring")])
def test_a_row_verified_since_the_run_was_read_is_retained_and_the_rest_are_revised(
    monkeypatch: pytest.MonkeyPatch, mode: str, counted: str
) -> None:
    """The commit refuses the batch for it, and the next pass leaves it as the first would
    have left a row read verified. Each pass reads current: a lagging replica would hand the
    next one the row the commit refused."""
    store = _Store([_head(1, confidence=0.8), _head(2, confidence=0.8)])
    write, tries = store.write_versions_by_ids, []

    async def verified_meanwhile(
        org: str, ids: list[str], update: Any, *, skip: Any, **kw: Any
    ) -> int:
        assert kw["strong"]
        kept = [mid for mid in ids if not skip(store.heads[mid])]
        tries.append(len(kept))
        if len(tries) == 1:
            for mid in kept:
                update(store.heads[mid])
            store.heads[ids[0]] = _head(1, confidence=0.8, verified_by="human:ann", verified_at=T0)
            raise protection.refusal(store.heads[ids[0]], "verification", "expire")
        return await write(org, kept, update, **kw)

    async def nothing_beside(_keys: Any, **_: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(store, "write_versions_by_ids", verified_meanwhile)
    monkeypatch.setattr(protection_gate, "memory_rows_by_identity_keys", nothing_beside)
    counts = _retain(monkeypatch, store, mode)
    assert tries == [2, 1]
    assert (list(store.written), list(store.reemitted)) == (["k2"], [_identity("k2")])
    assert (counts.retained, getattr(counts, counted)) == (1, 1)


@pytest.mark.parametrize(("mode", "counted"), [("demote", "demoted"), ("expire", "expiring")])
def test_a_row_deleted_since_the_run_was_read_leaves_the_rest_revised(
    monkeypatch: pytest.MonkeyPatch, mode: str, counted: str
) -> None:
    """Fails when one row deleted while the retention runs leaves every other fact of the run
    as it was: the insert refuses the batch whole."""
    store = _Store([_head(1, confidence=0.8), _head(2, confidence=0.8)])
    write, tries = store.write_versions_by_ids, 0

    async def deleted_meanwhile(org: str, ids: list[str], update: Any, **kw: Any) -> int:
        nonlocal tries
        tries += 1
        live = [mid for mid in ids if mid in store.heads]
        if tries == 1:
            for mid in live:
                update(store.heads[mid])
            del store.heads[ids[0]]
            raise SourceDeletedError("the memory was deleted while it was read")
        return await write(org, live, update, **kw)

    monkeypatch.setattr(store, "write_versions_by_ids", deleted_meanwhile)
    counts = _retain(monkeypatch, store, mode)
    assert tries == 2
    assert (list(store.written), list(store.reemitted)) == (["k2"], [_identity("k2")])
    assert getattr(counts, counted) == 1


def test_run_complete_threads_retain_and_the_server_default(monkeypatch) -> None:
    """The handler passes the call's `retain` (else the settings default) and
    reports the counts; the ledger row itself is written either way."""
    from unittest.mock import patch

    from server.memory import store as memory_repo
    from server.memory.app import run_retention
    from server.settings import settings
    from server.tasks.api.models_run import RunCompleteInput
    from server.tasks.app import run as h

    seen: list[str] = []

    async def fake_apply(**kw: Any) -> run_retention.Counts:
        seen.append(kw["mode"])
        return run_retention.Counts(retained=2, demoted=1)

    async def record(**kw: Any) -> None:
        return None

    class _CH:
        def __init__(self) -> None:
            self.inserted: list[Any] = []

        async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
            return {
                "org": "o",
                "namespace": "n",
                "agent": "claude",
                "user_id": "-",
                "session_id": "-",
                "run_id": "r1",
                "goal": "g",
                "user_request": "",
                "expected_outcome": "",
                "environment": "",
                "model": "",
                "consumer": "",
                "status": "active",
                "started_at": T0,
                "completed_at": None,
                "duration_ms": 0,
                "final_response": "",
                "confidence": 0.0,
                "memories_used": [],
                "memories_written": [],
                "metadata": "{}",
            }

        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            return []

        async def insert(self, table: str, rows: Any, settings: Any = None) -> None:
            self.inserted.append((table, rows))

    monkeypatch.setattr(run_retention, "apply", fake_apply)
    monkeypatch.setattr(memory_repo, "record_usage_event", record)
    monkeypatch.setattr(settings, "memory_run_complete_retain", "expire")
    with patch.object(h, "get_client", return_value=_CH()):
        out = _run(
            h.handle_run_complete(
                RunCompleteInput(
                    org="o", namespace="n", run_id="r1", status="completed", retain="demote"
                )
            )
        )
        assert (out.retain, out.retained, out.demoted, out.expiring) == ("demote", 2, 1, 0)
        out2 = _run(
            h.handle_run_complete(
                RunCompleteInput(org="o", namespace="n", run_id="r1", status="completed")
            )
        )
        assert out2.retain == "expire"
    assert seen == ["demote", "expire"]
