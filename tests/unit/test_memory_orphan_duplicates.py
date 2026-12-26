"""Unit tests for the orphaned-duplicate resolver.

An "orphan duplicate" is a live active-head row stuck at status='duplicate'
whose `duplicate_of` is empty, points at a memory that is gone (tombstoned /
superseded / never stored), or leads back to the row itself. A canonical that is
itself a duplicate leads on to the row that is served, so the row naming it is no
orphan. Nothing in the existing surface re-activates these (conflicts.resolve
handles 'conflicted'; knowledge.dedup_resolve is the knowledge plane; both reject
an empty canonical), so `memory.resolve_orphan_duplicates` flips them back to
'active'.

Three layers are covered:
  * the repository scan SQL shape (predicate + the argMax-nesting alias guard);
  * the handler behaviour against a faked in-memory repo that implements the
    orphan predicate, for cases (a)-(d) in the spec, chains and rings;
  * the scan and `namespace.validate`'s statement over the same rows on
    clickhouse-local: the report names what the repair would re-activate.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.core import label_scope
from server.identity.app import namespace_validate
from server.memory.store import find_orphan_duplicates
from server.memory.store.dedup import OrphanDuplicate
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# --------------------------------------------------------------------------- #
# Repository scan — SQL shape / argMax-nesting guard
# --------------------------------------------------------------------------- #


class StubCH:
    def __init__(self) -> None:
        self.query_all_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_all_returns: list[list[dict[str, Any]]] = []

    async def query_all(self, sql, params=None):
        self.query_all_calls.append((sql, params or {}))
        return self.query_all_returns.pop(0) if self.query_all_returns else []


@pytest.mark.asyncio
async def test_find_orphan_duplicates_scan_predicate_and_alias_safety() -> None:
    ch = StubCH()
    ch.query_all_returns.append([])
    await find_orphan_duplicates("clickhouse", "ns", rings=["id-r"], batch_size=250, ch=ch)
    sql, params = ch.query_all_calls[0]

    # The orphan predicate.
    assert "status = 'duplicate'" in sql
    assert "duplicate_of = ''" in sql
    assert "duplicate_of NOT IN (" in sql
    # The canonical set holds live heads: served, or a duplicate that leads on.
    assert "argMax(tombstoned_at IS NULL, version) = 1" in sql
    assert "argMax(status, version) IN ('active', 'conflicted', 'duplicate')" in sql
    # A ring's rows are named by id.
    assert "memory_id IN {rings:Array(String)}" in sql
    # Head liveness gate on the outer scan.
    assert "HAVING live = 1" in sql

    # argMax-nesting trap: the freshness input is aliased max_version, never
    # `version` — shadowing `version` would turn argMax(x, version) into the
    # illegal argMax(x, max(version)).
    assert "AS max_version" in sql
    assert "max(version) AS version" not in sql
    assert "argMax(status, version)" in sql

    assert params["org"] == "clickhouse"
    assert params["ns"] == "ns"
    assert params["rings"] == ["id-r"]
    assert params["lim"] == 250


# --------------------------------------------------------------------------- #
# Handler — behaviour against a faked repo implementing the orphan predicate
# --------------------------------------------------------------------------- #


class FakeMemoryTable:
    """In-memory stand-in that implements the orphan predicate the SQL encodes.

    Rows are raw version rows; the head per identity key is the max-version row.
    """

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.mark_active_calls: list[tuple[str, list[str]]] = []

    def _heads(self) -> list[dict[str, Any]]:
        by_key: dict[tuple, dict[str, Any]] = {}
        for r in self.rows:
            k = (r["agent"], r["user_id"], r["session_id"], r["memory_key"])
            cur = by_key.get(k)
            if cur is None or r["version"] > cur["version"]:
                by_key[k] = r
        return list(by_key.values())

    def _live(self, org: str, namespace: str) -> dict[str, dict[str, Any]]:
        """The live heads a duplicate may defer to, by memory_id."""
        return {
            h["memory_id"]: h
            for h in self._heads()
            if (h["org"], h["namespace"], h["live"]) == (org, namespace, True)
            and h["status"] in ("active", "conflicted", "duplicate")
        }

    async def chained_duplicates(self, org: str, label: Any, *, ch: Any = None) -> Any:
        [namespace] = label.targets
        dups = {
            mid: h["duplicate_of"]
            for mid, h in self._live(org, namespace).items()
            if h["status"] == "duplicate"
        }
        return {mid: canonical for mid, canonical in dups.items() if canonical in dups}

    async def find_orphan_duplicates(
        self, org: str, namespace: str, *, rings: Any, batch_size: int = 500, ch: Any = None
    ) -> list[OrphanDuplicate]:
        live = self._live(org, namespace)
        out = [
            {"memory_id": mid, "memory_key": h["memory_key"]}
            for mid, h in live.items()
            if h["status"] == "duplicate" and (mid in rings or h["duplicate_of"] not in live)
        ]
        out.sort(key=lambda x: x["memory_id"] not in rings)
        return [OrphanDuplicate.from_row(x) for x in out[: max(batch_size, len(rings))]]

    async def mark_active_by_ids(
        self, org: str, memory_ids: list[str], *, namespace: str, ch: Any = None
    ) -> int:
        self.mark_active_calls.append((org, list(memory_ids)))
        if not memory_ids:
            return 0
        ids = set(memory_ids)
        # Re-emit as a new active head version (models write_versions_by_ids).
        new_version = max((r["version"] for r in self.rows), default=0) + 1
        promotions = [
            {**r, "status": "active", "version": new_version}
            for r in self._heads()
            if r["memory_id"] in ids
        ]
        self.rows.extend(promotions)
        return len(promotions)


def _row(
    memory_key: str, memory_id: str, *, status: str, duplicate_of: str = "", live: bool = True
) -> dict[str, Any]:
    return {
        "org": "clickhouse",
        "namespace": "ns",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": memory_key,
        "memory_id": memory_id,
        "status": status,
        "duplicate_of": duplicate_of,
        "live": live,
        "version": 1,
    }


def _seed() -> FakeMemoryTable:
    return FakeMemoryTable(
        [
            # (a) duplicate with empty duplicate_of -> orphan
            _row("a_empty", "id-a", status="duplicate", duplicate_of=""),
            # (b) duplicate pointing at a LIVE ACTIVE canonical -> real duplicate
            _row("b_dup", "id-b", status="duplicate", duplicate_of="id-canon"),
            _row("b_canon", "id-canon", status="active"),
            # (c1) duplicate pointing at a TOMBSTONED canonical -> orphan
            _row("c_dup", "id-c", status="duplicate", duplicate_of="id-tomb"),
            _row("c_canon", "id-tomb", status="active", live=False),
            # (c2) duplicate pointing at a NONEXISTENT id -> orphan
            _row("c_missing", "id-d", status="duplicate", duplicate_of="id-ghost"),
        ]
    )


def _patch(monkeypatch: pytest.MonkeyPatch, fake: FakeMemoryTable) -> None:
    from server.memory import store as memory_repo
    from server.memory.store import conflicts as conflicts_repo

    monkeypatch.setattr(memory_repo, "chained_duplicates", fake.chained_duplicates)
    monkeypatch.setattr(memory_repo, "find_orphan_duplicates", fake.find_orphan_duplicates)
    monkeypatch.setattr(conflicts_repo, "mark_active_by_ids", fake.mark_active_by_ids)


async def _run(dry_run: bool, limit: int = 500):
    from server.memory.api.models_admin import MemoryResolveOrphanDuplicatesInput
    from server.memory.app.ops import handle_memory_resolve_orphan_duplicates

    return await handle_memory_resolve_orphan_duplicates(
        MemoryResolveOrphanDuplicatesInput(
            org="clickhouse", namespace="ns", dry_run=dry_run, limit=limit
        )
    )


@pytest.mark.asyncio
async def test_orphans_reactivated_real_duplicate_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(a) empty duplicate_of, (c1) tombstoned canonical, (c2) missing canonical
    are all re-activated; (b) a duplicate of a live active canonical is left."""
    fake = _seed()
    _patch(monkeypatch, fake)

    out = await _run(dry_run=False)

    assert set(out.memory_ids) == {"id-a", "id-c", "id-d"}
    assert "id-b" not in out.memory_ids  # real duplicate untouched
    assert out.candidates == 3
    assert out.reactivated == 3
    assert out.dry_run is False
    # The write path was invoked with exactly the orphan ids.
    assert fake.mark_active_calls == [("clickhouse", ["id-a", "id-c", "id-d"])]


@pytest.mark.asyncio
async def test_reactivation_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A re-activated row is no longer status='duplicate', so a second pass
    finds nothing and writes nothing."""
    fake = _seed()
    _patch(monkeypatch, fake)

    first = await _run(dry_run=False)
    assert first.reactivated == 3

    second = await _run(dry_run=False)
    assert second.candidates == 0
    assert second.reactivated == 0
    # Second pass still calls mark_active (with an empty list) — a harmless
    # short-circuit — but promotes nothing new.
    assert fake.mark_active_calls[-1] == ("clickhouse", [])


@pytest.mark.asyncio
async def test_dry_run_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """(d) dry_run returns the candidates but never touches the write path."""
    fake = _seed()
    _patch(monkeypatch, fake)

    out = await _run(dry_run=True)

    assert out.dry_run is True
    assert out.candidates == 3
    assert out.reactivated == 0
    assert set(out.memory_ids) == {"id-a", "id-c", "id-d"}
    # No write path invocation at all under dry_run.
    assert fake.mark_active_calls == []


@pytest.mark.parametrize(
    ("last", "orphans"),
    [
        ({"status": "active"}, []),
        ({"status": "conflicted"}, []),
        ({"status": "active", "live": False}, ["id-c"]),
        ({"status": "superseded"}, ["id-c"]),
    ],
    ids=["served", "conflicted", "deleted", "superseded"],
)
async def test_only_the_row_that_names_the_missing_end_of_a_chain_comes_back(
    monkeypatch: pytest.MonkeyPatch, last: dict[str, Any], orphans: list[str]
) -> None:
    """a -> b -> c -> d. Fails when a row whose canonical is itself a duplicate is brought
    back: its text was replaced twice, and the chain still leads to a served row."""
    fake = FakeMemoryTable(
        [
            _row("a", "id-a", status="duplicate", duplicate_of="id-b"),
            _row("b", "id-b", status="duplicate", duplicate_of="id-c"),
            _row("c", "id-c", status="duplicate", duplicate_of="id-d"),
            _row("d", "id-d", **last),
        ]
    )
    _patch(monkeypatch, fake)
    assert (await _run(dry_run=False)).memory_ids == orphans
    # The row brought back is served, so the rows before it lead to one again.
    assert (await _run(dry_run=False)).memory_ids == []


@pytest.mark.parametrize("size", [1, 2, 3])
async def test_a_ring_of_duplicates_comes_back_and_the_rows_leading_into_it_stay(
    monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    """No row of a ring is served and none is gone. Fails when its rows stay hidden, when
    the limit cuts the ring so that the rest of it names a served row, or when a row that
    only leads into the ring comes back with them."""
    ring = [
        _row(f"r{i}", f"id-r{i}", status="duplicate", duplicate_of=f"id-r{(i + 1) % size}")
        for i in range(size)
    ]
    tail = [
        _row("t0", "id-t0", status="duplicate", duplicate_of="id-t1"),
        _row("t1", "id-t1", status="duplicate", duplicate_of="id-r0"),
    ]
    fake = FakeMemoryTable([*tail, *ring])
    _patch(monkeypatch, fake)
    assert (await _run(dry_run=False, limit=1)).memory_ids == [r["memory_id"] for r in ring]
    assert (await _run(dry_run=False, limit=1)).memory_ids == []


# --------------------------------------------------------------------------- #
# The scan and the report's statement over the same rows
# --------------------------------------------------------------------------- #

# key -> (status, the key its `duplicate_of` names, live)
_CHAINS: dict[str, tuple[str, str, bool]] = {
    "moved": ("duplicate", "moved-again", True),
    "moved-again": ("duplicate", "served", True),
    "served": ("active", "", True),
    "far": ("duplicate", "near", True),
    "near": ("duplicate", "deleted", True),
    "deleted": ("active", "", False),
    "of-superseded": ("duplicate", "superseded", True),
    "superseded": ("superseded", "", True),
    "of-conflicted": ("duplicate", "conflicted", True),
    "conflicted": ("conflicted", "", True),
    "of-none": ("duplicate", "", True),
    "pair-1": ("duplicate", "pair-2", True),
    "pair-2": ("duplicate", "pair-1", True),
    "into-pair": ("duplicate", "pair-1", True),
    "trio-1": ("duplicate", "trio-2", True),
    "trio-2": ("duplicate", "trio-3", True),
    "trio-3": ("duplicate", "trio-1", True),
}
_ORPHANS = ["near", "of-none", "of-superseded", "pair-1", "pair-2", "trio-1", "trio-2", "trio-3"]
_IDS = {key: f"00000000-0000-0000-0000-{n:012d}" for n, key in enumerate(_CHAINS, 1)}
# What `pair-2` carries: a removal that lapsed for a caller who does not hold it.
_REMOVAL = "hr#1:public"
_INSERT = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
    "memory_id, version, status, duplicate_of, tombstoned_at, value, reach_removed)"
)


def _chains() -> LocalCH:
    rows = ", ".join(
        f"('clickhouse', 'ns', 'a', '-', '-', '{key}', '{_IDS[key]}', 1, '{status}', "
        f"'{_IDS.get(canonical, '')}', {'NULL' if live else 'now()'}, 'v', "
        f"{[_REMOVAL] if key == 'pair-2' else []})"
        for key, (status, canonical, live) in _CHAINS.items()
    )
    return LocalCH(ddl("memory"), f"{_INSERT} VALUES {rows}")


async def _reported(ch: LocalCH, *keys: str) -> list[dict[str, Any]]:
    """The rows of the `orphan_duplicates` check of a report scoped to `keys`."""
    label = label_scope.every_row("ns")
    params: dict[str, Any] = {"org": "clickhouse", "lim": 50, "keys": list(keys)}
    sql = label_scope.fill(namespace_validate._CHECKS["orphan_duplicates"][2], label, params)
    return await namespace_validate._orphan_duplicates(ch, sql, params, label)


async def _repaired(monkeypatch: pytest.MonkeyPatch, limit: int = 500) -> list[str]:
    """The keys the repair would re-activate."""
    monkeypatch.setattr("server.core.ch.get_client", _chains)
    keys = {mid: key for key, mid in _IDS.items()}
    return sorted(keys[mid] for mid in (await _run(dry_run=True, limit=limit)).memory_ids)


@needs_clickhouse
async def test_the_report_names_the_rows_the_repair_brings_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def reported(*keys: str) -> list[str]:
        rows = await _reported(_chains(), *keys)
        assert all(int(r["total"]) == len(rows) for r in rows)
        return [r["memory_key"] for r in rows]

    assert await _repaired(monkeypatch) == _ORPHANS
    assert await reported() == _ORPHANS
    # The canonical is a key the caller did not name, and it is there all the same.
    assert await reported("moved", "moved-again", "of-conflicted", "into-pair") == []
    assert await reported("far", "near", "pair-1") == ["near", "pair-1"]


@needs_clickhouse
async def test_the_repair_finds_a_ring_through_a_row_its_caller_may_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the links are read under the caller's label scope: `pair-1` then names a
    row the scan holds live and the ring is not seen, so both stay hidden."""

    async def load(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={"ns": (_REMOVAL,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    assert await _repaired(monkeypatch) == _ORPHANS


@needs_clickhouse
@pytest.mark.parametrize("limit", [1, 4, 5])
async def test_a_limit_cuts_between_rings(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    """Fails when a pass takes a part of a ring, or stops short of its limit."""
    taken = set(await _repaired(monkeypatch, limit))
    rings = [{"pair-1", "pair-2"}, {"trio-1", "trio-2", "trio-3"}]
    whole = [ring for ring in rings if ring & taken]
    assert whole
    assert all(ring <= taken for ring in whole)
    assert len(taken) == max(limit, len(whole[0]))


@needs_clickhouse
async def test_the_report_counts_more_ring_rows_than_one_parameter_carries() -> None:
    uuid = "toUUID(concat('00000000-0000-0000-0000-', leftPad(toString({}), 12, '0')))"
    pairs = LocalCH(
        ddl("memory"),
        f"{_INSERT} SELECT 'clickhouse', 'ns', 'a', '-', '-', toString(number), "
        f"{uuid.format('number')}, 1, 'duplicate', toString({uuid.format('bitXor(number, 1)')}), "
        "NULL, 'v', [] FROM numbers(2000)",
    )
    assert int((await _reported(pairs))[0]["total"]) == 2000
