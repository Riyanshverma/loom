"""The upkeep of a clustered document copy (`server/knowledge/app/vector_ivf_maintenance.py`):
the split of an oversized cluster and the assignment of the rows of no cluster, over an
in-memory namespace (`ivf_copy_world`), and the statements they send, on clickhouse-local.

A defect these fail on: a re-centre that moves a cluster no erased row was in, or keeps
the centroid of a cluster with no row left; a new cluster id that is the fresh tier's or
one in use; a split whose reader misses a row at any point, or that leaves a row twice
or under no cluster once it ends, whatever call it stopped at, also beside a cluster
that cannot split; a split beside another lease holder, across a generation that moved,
or begun in a namespace whose build began again earlier in the same pass; a split undone
once its moved-row deletes began, which leaves a key with no row; a moved-row delete
that runs past the pass's budget, or that starts over each pass; a split cluster left at
a mean an erasure took with the rows it copied out, or a split ended before its
moved-row deletes are applied; a split under way left once the namespace's method moved
off the clusters, or clusters a move away from them keeps serving left without upkeep; a cluster a purge took rows from left at a mean with them, or a
re-centre of every cluster that a pass's budget cuts starting over each pass or settling
the record before it ends; a row a purge took while a split or an assignment copied it
written back under another cluster; a fresh tier left unassigned past the target; an
assignment that queues deletes past its bound, or moves a row twice after a pass that
stopped before its delete; a count missing from the `maintenance` row or the gauge, or a
split that keeps the time of the count before; a means statement past its bound of rows;
a row copied or moved without its set, its label columns, its band or its stamps; and
the copy rows of namespaces with no band given partitions beyond the shared buckets, or
those of a banded namespace placed outside its band's partitions.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from server.core import org_registry
from server.core.vectors.index import budget, build, ivf, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index.domain import IndexState
from server.knowledge.app import vector_ivf_maintenance as upkeep
from server.knowledge.domain import vector_copy
from server.knowledge.store import vector_copy as copy_repo
from server.knowledge.store import vector_recentre
from server.settings import settings
from tests.unit import ivf_copy_world as cw
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec

ORG, NS, MODEL, DIM = cw.ORG, cw.NS, cw.MODEL, cw.DIM
TARGET = 50

# --- the centroids ---


def test_a_recentre_moves_only_the_touched_clusters_and_empties_those_left_with_no_row() -> None:
    ids = np.array([1, 2, 3], dtype=np.uint32)
    matrix = np.eye(3, DIM, dtype=np.float32)
    moved = np.zeros(DIM, dtype=np.float32)
    moved[4] = 2.0

    out = ivf.recentred(ids, matrix, {2: moved, 3: None, 9: moved})

    assert out[0].tolist() == matrix[0].tolist()
    assert out[1].tolist() == ivf.unit_rows(moved[None])[0].tolist()
    assert not out[2].any()
    assert ivf.empty_ids(ids, out) == (3,)
    assert matrix[1].tolist() == np.eye(3, DIM)[1].tolist()  # the generation read stays


def test_a_split_finds_one_centre_on_each_side() -> None:
    sample = np.asarray(cw.blob(0, 40, seed=1) + cw.blob(1, 40, seed=2), dtype=np.float16)

    a, b = ivf.split_centres(sample, seed=3, deadline=1e18)

    assert {int(np.argmax(a)), int(np.argmax(b))} == {0, 1}


def test_a_new_cluster_id_is_above_every_id_held_and_never_the_fresh_tier() -> None:
    assert ivf.next_cid({0}) == 1
    assert ivf.next_cid({0, 1, 2, 7}) == 8


# --- the split, over a namespace in memory ---


def _namespace(monkeypatch: pytest.MonkeyPatch) -> cw.World:
    """Generation 1 serves clusters 1 and 2. Cluster 1 holds two blobs of 60 rows, past
    twice the target; cluster 2 one blob of 40. Some rows carry a set and labels."""
    monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", TARGET)
    w = cw.install(monkeypatch, cw.World())
    for i, v in enumerate(cw.blob(0, 60, seed=1) + cw.blob(1, 60, seed=2)):
        labelled = (
            {"set_id": 9, "label_set_id": 7, "reach_removed": ["ns-b"]} if i % 10 == 0 else {}
        )
        w.add(f"doc://a/{i:03d}", v, 1, user="alice" if i % 2 else "bob", **labelled)
    for i, v in enumerate(cw.blob(2, 40, seed=3)):
        w.add(f"doc://b/{i:03d}", v, 2)
    w.serve(1, [1, 2], np.stack([cw.mean_of(w.vectors(1)), cw.mean_of(w.vectors(2))]))
    return w


async def _run_once(states: list[IndexState], started: float) -> dict[str, int]:
    """One upkeep pass after the builds' turns over `states`, every org taking work."""

    async def flights() -> budget.Flights:
        return budget.Flights()

    return await upkeep.run_once(build.AfterPass(states, started, [], flights))


def _pass() -> upkeep._Pass:
    return upkeep._Pass(model=MODEL, started=1e18, slots={})


def _pass_open(monkeypatch: pytest.MonkeyPatch) -> upkeep._Pass:
    p = _pass()
    monkeypatch.setattr(upkeep._Pass, "spent", lambda self: False)
    return p


async def _until_counted(w: cw.World, p: upkeep._Pass, most: int = 8) -> list[str]:
    """Turns, the hold passing between each, until one only counts."""
    seen: list[str] = []
    for _ in range(most):
        try:
            seen.append(await upkeep._turn(p, ORG, NS))
        except cw.Crash:
            seen.append("crash")
        w.age()
        if seen[-1] == "counted":
            return seen
    raise AssertionError(f"no turn only counted: {seen}")


def _settled(w: cw.World) -> None:
    """Each live key once, under a cluster of the serving generation, which is the only
    one stored, and no split left to finish."""
    serving = w.serving()
    assert set(w.gens) == {serving}
    ids = set(map(int, w.gens[serving].ids))
    held = w.cids_of()
    assert set(held) == w.live
    assert all(len(cids) == 1 and cids[0] in ids for cids in held.values()), held
    assert w.slots[cw.UPKEEP]["value"] == ""


async def test_an_oversized_cluster_splits_and_its_copies_leave_after_the_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _namespace(monkeypatch)
    p = _pass_open(monkeypatch)
    labelled = {k[2] for k, r in w.copy.items() if r["set_id"] == 9}

    assert await upkeep._turn(p, ORG, NS) == "split"
    # switched: the new generation keeps both ids and adds cluster 3; every row the
    # split copied is still in cluster 1 for a reader by generation 1
    assert w.serving() == 2 and w.gens[2].ids.tolist() == [1, 2, 3]
    assert w.slots[cw.UPKEEP]["value"] == upkeep.SPLIT
    assert w.slots[cw.UPKEEP]["detail"]["phase"] == upkeep.SWITCHED
    assert len(w.vectors(1)) == 120 and len(w.vectors(3)) == 60
    # a split of a generation of the means of its rows is one too, and a retrain keeps
    # the ids its rows are filed under
    assert w.slots[cw.GEN]["detail"] == {
        "band": 72,
        "clusters": 3,
        "split": 1,
        "reason": "split",
        "trained_at": cw.SERVED_AT,
        upkeep.OF_MEMBERS: 2,
        methods.FILED_IDS: [1, 3],
    }

    # inside the hold nothing is deleted
    assert await upkeep._turn(p, ORG, NS) == "split_waiting"
    assert len(w.vectors(1)) == 120

    w.age()
    assert await upkeep._turn(p, ORG, NS) == "split_done"
    _settled(w)
    # the cluster split is no longer counted oversized, before the next count
    assert w.slots[cw.UPKEEP]["detail"]["oversized"] == 0
    # one blob a cluster, each centroid the mean of its rows
    for cid in (1, 3):
        axes = {int(np.argmax(v)) for v in w.vectors(cid)}
        assert len(axes) == 1 and len(w.vectors(cid)) == 60
        at = w.gens[2].ids.tolist().index(cid)
        assert np.allclose(w.gens[2].matrix[at], cw.unit(cw.mean_of(w.vectors(cid))), atol=1e-5)
        assert w.gens[2].rows[cid] == 60
    # a moved row keeps its set and its label columns
    for k, r in w.copy.items():
        if k[2] in labelled:
            assert (r["set_id"], r["label_set_id"], r["reach_removed"]) == (9, 7, ["ns-b"])
            assert r["band"] == 72

    w.age()
    assert await upkeep._turn(p, ORG, NS) == "counted"
    assert w.slots[cw.UPKEEP]["detail"] == {
        "fresh_rows": 0,
        "oversized": 0,
        "unsplit": [],
        "counted_at": cw.STAMPED_AT,
    }


async def test_a_split_stopped_at_any_call_is_undone_or_goes_on_and_ends_with_each_row_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader finds every row after each write (`cw.World.check_readers`), whatever
    call the split stopped at, and the namespace settles split."""
    w = _namespace(monkeypatch)
    await _until_counted(w, _pass_open(monkeypatch))
    total = w.calls
    assert total > 20

    for crash_at in range(1, total + 1):
        w = _namespace(monkeypatch)
        w.crash_at = crash_at
        turns = await _until_counted(w, _pass_open(monkeypatch))
        assert "crash" in turns or crash_at > w.calls
        _settled(w)
        assert w.gens[w.serving()].ids.tolist() == [1, 2, 3], (crash_at, turns)
        assert sorted(len(w.vectors(c)) for c in (1, 2, 3)) == [40, 60, 60], (crash_at, turns)


def _one_cannot_split(monkeypatch: pytest.MonkeyPatch) -> cw.World:
    """Generation 1 serves clusters 1 and 2, both past twice the target: cluster 1 holds
    two blobs of 60 rows, cluster 2 110 rows of one vector, which no 2-means splits."""
    monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", TARGET)
    w = cw.install(monkeypatch, cw.World())
    for i, v in enumerate(cw.blob(0, 60, seed=1) + cw.blob(1, 60, seed=2)):
        w.add(f"doc://a/{i:03d}", v, 1)
    same = cw.blob(2, 1, seed=3)[0]
    for i in range(110):
        w.add(f"doc://b/{i:03d}", same, 2)
    w.serve(1, [1, 2], np.stack([cw.mean_of(w.vectors(1)), cw.mean_of(w.vectors(2))]))
    return w


async def test_a_split_beside_a_cluster_that_cannot_split_resumes_the_pairs_it_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whatever call the split stopped at, it ends with cluster 1 split in two and each
    centroid the mean of the rows its id holds: a split resumed after its switch goes on
    with the pairs it kept, not undone for the one it planned and could not split."""
    w = _one_cannot_split(monkeypatch)
    await _until_counted(w, _pass_open(monkeypatch))
    total = w.calls

    for crash_at in range(1, total + 1):
        w = _one_cannot_split(monkeypatch)
        w.crash_at = crash_at
        turns = await _until_counted(w, _pass_open(monkeypatch))
        _settled(w)
        held = w.gens[w.serving()]
        assert held.ids.tolist() == [1, 2, 3], (crash_at, turns)
        assert [len(w.vectors(c)) for c in (1, 2, 3)] == [60, 110, 60], (crash_at, turns)
        for at, cid in enumerate(held.ids.tolist()):
            mean = cw.unit(cw.mean_of(w.vectors(cid)))
            assert np.allclose(held.matrix[at], mean, atol=1e-5), (crash_at, turns, cid)
        # cluster 2 is left out of the count until it grows
        detail = w.slots[cw.UPKEEP]["detail"]
        assert (detail["oversized"], detail["unsplit"]) == (0, [[2, 110]]), (crash_at, turns)


def _four_cannot_split(monkeypatch: pytest.MonkeyPatch) -> cw.World:
    """Generation 1 serves clusters 1 to 5, all past twice the target: clusters 1 to 4
    the largest, each 120 rows of one vector, which no 2-means splits; cluster 5 two
    blobs of 55 rows."""
    monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", TARGET)
    w = cw.install(monkeypatch, cw.World())
    for cid in range(1, 5):
        same = cw.blob(cid, 1, seed=cid)[0]
        for i in range(120):
            w.add(f"doc://{cid}/{i:03d}", same, cid)
    for i, v in enumerate(cw.blob(5, 55, seed=5) + cw.blob(6, 55, seed=6)):
        w.add(f"doc://5/{i:03d}", v, 5)
    ids = [1, 2, 3, 4, 5]
    w.serve(1, ids, np.stack([cw.mean_of(w.vectors(c)) for c in ids]))
    return w


async def test_clusters_that_cannot_split_give_their_places_to_the_next_until_they_grow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The four largest clusters do not split: the next count leaves them out and splits
    cluster 5, and the status's oversized count clears once it has. A cluster left out
    is tried again once it holds more rows."""
    w = _four_cannot_split(monkeypatch)
    p = _pass_open(monkeypatch)

    assert await upkeep._turn(p, ORG, NS) == "counted"
    detail = w.slots[cw.UPKEEP]["detail"]
    assert detail["unsplit"] == [[c, 120] for c in (1, 2, 3, 4)]
    assert detail["oversized"] == 1 and {k[1] for k in w.copy} == {1, 2, 3, 4, 5}

    w.age()
    assert await upkeep._turn(p, ORG, NS) == "split"
    assert w.slots[cw.UPKEEP]["detail"]["pairs"] == [[5, 6]]
    w.age()
    assert await upkeep._turn(p, ORG, NS) == "split_done"
    _settled(w)
    assert [len(w.vectors(c)) for c in (5, 6)] == [55, 55]
    assert w.slots[cw.UPKEEP]["detail"]["oversized"] == 0

    w.age()
    assert await upkeep._turn(p, ORG, NS) == "counted"
    assert w.slots[cw.UPKEEP]["detail"]["oversized"] == 0
    # cluster 1 grows: it is tried again, and left out at its new size
    w.add("doc://1/more", cw.blob(1, 1, seed=1)[0], 1)
    w.age()
    assert await upkeep._turn(p, ORG, NS) == "counted"
    assert w.slots[cw.UPKEEP]["detail"]["unsplit"] == [[1, 121], [2, 120], [3, 120], [4, 120]]


async def test_a_split_whose_new_cluster_holds_no_live_row_deletes_its_copies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every live row of cluster 1 is nearer its first centre, and only retired ones
    nearer the second: no cluster splits, and no copy is left under the new id."""
    w = _namespace(monkeypatch)
    for i, v in enumerate(cw.blob(3, 5, seed=7)):
        w.add(f"doc://r/{i:03d}", v, 1, retired=True)
    axes = np.eye(4, DIM, dtype=np.float32)
    a, b = cw.unit(axes[0] + axes[1]), axes[3]
    monkeypatch.setattr(ivf, "split_centres", lambda sample, **kw: (a, b))

    assert await upkeep._turn(_pass_open(monkeypatch), ORG, NS) == "counted"
    assert {k[1] for k in w.copy} == {1, 2} and len(w.copy) == 165
    assert w.serving() == 1 and set(w.gens) == {1}
    assert w.slots[cw.UPKEEP]["detail"]["unsplit"] == [[1, 125]]


async def test_a_moved_row_delete_stops_once_the_passs_budget_is_spent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page at a time: the pass that spends its budget names the last key it deleted
    on the `maintenance` row, and the next goes on after it, without waiting out the
    hold again, however little of its budget is left."""
    w = _namespace(monkeypatch)
    p = _pass()
    spent = [False]
    monkeypatch.setattr(upkeep._Pass, "spent", lambda self: spent[0])
    monkeypatch.setattr(upkeep, "MOVED_PAGE_ROWS", 10)
    read_after: list[tuple[int, str, int, int]] = []
    moved_keys = w.moved_keys

    async def recorded(*args: Any, after: tuple[int, str, int, int], **kw: Any) -> Any:
        read_after.append(tuple(after))  # type: ignore[arg-type]
        return await moved_keys(*args, after=after, **kw)

    monkeypatch.setattr(upkeep.copy_repo, "moved_keys", recorded)
    assert await upkeep._turn(p, ORG, NS) == "split"
    w.age()

    spent[0] = True
    for page in range(1, 7):
        assert await upkeep._turn(p, ORG, NS) == "split_waiting"
        assert len(w.vectors(1)) == 120 - 10 * page
        held = w.slots[cw.UPKEEP]
        assert held["value"] == upkeep.SPLIT and held["detail"]["deleted_to"][0] == 1
    # each pass read on from where the one before stopped
    assert len(set(read_after)) == len(read_after) == 6

    spent[0] = False
    assert await upkeep._turn(p, ORG, NS) == "split_done"
    _settled(w)
    assert [len(w.vectors(c)) for c in (1, 2, 3)] == [60, 40, 60]
    assert "deleted_to" not in w.slots[cw.UPKEEP]["detail"]


async def test_a_split_cluster_an_erasure_recentred_inside_the_hold_is_recentred_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inside the hold cluster 1 still holds the rows the split copied to cluster 3, so
    an erasure's re-centre takes its mean with them. Once they leave cluster 1, it is
    re-centred from the rows it holds."""
    w = _namespace(monkeypatch)
    p = _pass_open(monkeypatch)
    assert await upkeep._turn(p, ORG, NS) == "split"

    await upkeep.recentre_and_delete(
        ORG,
        vector_copy.CopyRows("user_id = {uid:String}", {"uid": "bob"}),
        lambda ns, model: w.delete_user(ns, model, "bob"),
    )
    held = w.gens[w.serving()]
    whole = cw.unit(cw.mean_of(w.vectors(1)))
    assert np.allclose(held.matrix[held.ids.tolist().index(1)], whole, atol=1e-5)

    # the moved-row deletes, sent without waiting, are applied before the re-centre
    # that follows them and before the row is cleared, after which an erasure's
    # re-centre finds no row of cluster 3 under cluster 1
    w.lagging = True
    w.age()
    assert await upkeep._turn(p, ORG, NS) == "split_done"
    assert w.pending == []
    _settled(w)
    held = w.gens[w.serving()]
    assert held.ids.tolist() == [1, 2, 3]
    for at, cid in enumerate(held.ids.tolist()):
        mean = cw.unit(cw.mean_of(w.vectors(cid)))
        assert np.allclose(held.matrix[at], mean, atol=1e-5), cid
        assert held.rows[cid] == len(w.vectors(cid))
    assert w.slots[cw.GEN]["detail"]["reason"] == upkeep.SPLIT


async def test_a_split_ends_over_passes_while_a_recentre_of_every_cluster_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After the switch a writer named a generation not of members, as a build before
    those means would: the split's end moves every cluster of it, a cluster a pass once
    the pass's budget is spent, going on after the last moved key it deleted and the
    last cluster it moved, and ends with each centroid at the mean of the rows its id
    holds."""
    w = _namespace(monkeypatch)
    p = _pass()
    spent = [False]
    monkeypatch.setattr(upkeep._Pass, "spent", lambda self: spent[0])
    assert await upkeep._turn(p, ORG, NS) == "split"
    g = w.serving()
    w.gens[g + 1] = w.gens[g]
    w.slots[cw.GEN] = {"value": str(g + 1), "detail": {"band": 72}, "age_ms": 0}
    w.age()
    monkeypatch.setattr(copy_repo, "MEAN_ROWS", 1)
    deletes: list[int] = []
    delete_moved = w.delete_moved

    async def counted(*args: Any, keys: list[Any], **kw: Any) -> None:
        deletes.append(len(keys))
        await delete_moved(*args, keys=keys, **kw)

    monkeypatch.setattr(upkeep.copy_repo, "delete_moved", counted)
    spent[0] = True

    seen = [await upkeep._turn(p, ORG, NS) for _ in range(4)]

    assert seen == ["split_waiting"] * 3 + ["split_done"]
    # one page, then its last key again on every pass, which waits for every replica
    assert deletes == [60] + [1] * 3
    _settled(w)
    assert "recentred_to" not in w.slots[cw.UPKEEP]["detail"]
    held = w.gens[w.serving()]
    assert held.ids.tolist() == [1, 2, 3]
    for at, cid in enumerate(held.ids.tolist()):
        assert np.allclose(held.matrix[at], cw.unit(cw.mean_of(w.vectors(cid))), atol=1e-5)
    assert w.slots[cw.GEN]["detail"][upkeep.OF_MEMBERS] == w.serving()


async def test_a_split_waits_while_another_holder_keeps_the_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _namespace(monkeypatch)
    w.lease_free = False
    assert await upkeep._turn(_pass_open(monkeypatch), ORG, NS) == "busy"
    assert methods.MAINTENANCE_SLOT not in w.slots and list(w.gens) == [1]


async def test_a_split_across_a_generation_that_moved_is_undone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A writer outside the lease named another generation while the split copied: the
    split deletes its copies and its generation, and reads stay as they were."""
    w = _namespace(monkeypatch)
    write = w.write_generation

    async def and_moved(*args: Any, **kw: Any) -> None:
        await write(*args, **kw)
        if kw["generation"] == 2:
            w.gens[7] = w.gens[1]
            w.slots[cw.GEN] = {"value": "7", "detail": {"band": 72}, "age_ms": 0}

    monkeypatch.setattr(upkeep.vector_centroids, "write_generation", and_moved)
    assert await upkeep._turn(_pass_open(monkeypatch), ORG, NS) == "counted"
    assert w.serving() == 7 and set(w.gens) == {7}
    assert {k[1] for k in w.copy} == {1, 2} and len(w.copy) == 160
    assert w.slots[cw.UPKEEP] == {
        "value": "",
        "detail": {"fresh_rows": 0, "oversized": 1, "unsplit": [], "counted_at": cw.STAMPED_AT},
        "age_ms": 0,
    }


async def test_a_split_whose_generation_row_was_emptied_after_its_deletes_began_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An erasure of the release before empties the `generation` row once a page of the
    moved rows left cluster 1: those keys are held under cluster 3 alone. The split is
    not undone, which would delete their only rows: it ends its deletes and keeps the
    copies, which a read of the copy as one cluster scans."""
    w = _namespace(monkeypatch)
    p = _pass()
    spent = [False]
    monkeypatch.setattr(upkeep._Pass, "spent", lambda self: spent[0])
    monkeypatch.setattr(upkeep, "MOVED_PAGE_ROWS", 10)
    assert await upkeep._turn(p, ORG, NS) == "split"
    w.age()
    spent[0] = True
    assert await upkeep._turn(p, ORG, NS) == "split_waiting"
    assert len(w.vectors(1)) == 110

    w.gens.clear()
    w.slots[cw.GEN] = {"value": "", "detail": {"band": 72}, "age_ms": 0}
    w.age()
    spent[0] = False
    assert await upkeep._turn(p, ORG, NS) == "split_done"

    held = w.cids_of()
    assert set(held) == w.live and all(len(cids) == 1 for cids in held.values())
    assert [len(w.vectors(c)) for c in (1, 2, 3)] == [60, 40, 60]
    assert w.slots[cw.UPKEEP]["value"] == "" and w.gens == {}


async def test_a_count_that_begins_a_split_stamps_its_time_on_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The status reads the fresh tier of the last count since the serve: the count that
    begins a split names its own time, which the split's later writes keep."""
    w = _namespace(monkeypatch)
    w.slots[cw.UPKEEP] = {
        "value": "",
        "detail": {"fresh_rows": 0, "counted_at": cw.SERVED_AT},
        "age_ms": cw.AGED_MS,
    }
    w.clock = "2026-06-02 00:00:00.000"
    counted = w.clock
    p = _pass_open(monkeypatch)

    assert await upkeep._turn(p, ORG, NS) == "split"
    assert w.slots[cw.UPKEEP]["detail"]["counted_at"] == counted
    w.clock = "2026-06-03 00:00:00.000"
    w.age()
    assert await upkeep._turn(p, ORG, NS) == "split_done"
    assert w.slots[cw.UPKEEP]["detail"]["counted_at"] == counted


async def test_the_rows_of_no_cluster_are_assigned_once_they_reach_the_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", TARGET)
    w = cw.install(monkeypatch, cw.World())
    for i, v in enumerate(cw.blob(0, 30, seed=1)):
        w.add(f"doc://a/{i:03d}", v, 1)
    for i, v in enumerate(cw.blob(1, 30, seed=2)):
        w.add(f"doc://b/{i:03d}", v, 2)
    w.serve(1, [1, 2], np.eye(2, DIM, dtype=np.float32))
    fresh = cw.blob(1, TARGET - 1, seed=4)
    for i, v in enumerate(fresh):
        w.add(f"doc://f/{i:03d}", v, 0, set_id=9, label_set_id=7, reach_removed=["ns-b"])
    p = _pass_open(monkeypatch)

    # below the target they stay in the fresh tier, which every read probes
    assert await upkeep._turn(p, ORG, NS) == "counted"
    assert w.slots[cw.UPKEEP]["detail"] == {
        "fresh_rows": TARGET - 1,
        "oversized": 0,
        "unsplit": [],
        "counted_at": cw.STAMPED_AT,
    }
    w.add("doc://f/last", fresh[0], 0)

    w.age()
    assert await upkeep._turn(p, ORG, NS) == "assigned"
    assert w.slots[cw.UPKEEP]["detail"] == {
        "fresh_rows": 0,
        "oversized": 0,
        "unsplit": [],
        "counted_at": cw.STAMPED_AT,
    }
    assert len(w.vectors(2)) == 30 + TARGET and len(w.copy) == 60 + TARGET
    moved = [r for k, r in w.copy.items() if k[2].startswith("doc://f/0")]
    assert {(r["cid"], r["band"], r["set_id"], r["label_set_id"]) for r in moved} == {(2, 72, 9, 7)}
    assert all(r["reach_removed"] == ["ns-b"] for r in moved)


async def test_a_row_a_purge_takes_while_a_split_copies_it_leaves_no_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The split's copy read a row of cluster 1 before a purge's delete masked it, and
    committed after: its copy under the new id goes before the means are read, so no row
    and no centroid of the split holds the purged vector."""
    w = _namespace(monkeypatch)
    p = _pass_open(monkeypatch)
    purged: list[str] = []

    async def racing(org: str, namespace: str, *, cid: int, to: int, centres: Any, **_: Any):
        taken = [dict(r) for r in w.copy.values() if r["cid"] == cid and w._nearer_b(r, centres)]
        purged.append(str(taken[0]["source_uri"]))
        await w.purge(purged[0])
        for r in taken:
            w.copy[w._key({**r, "cid": to})] = {**r, "cid": to}

    monkeypatch.setattr(copy_repo, "copy_side_b", racing)

    assert await upkeep._turn(p, ORG, NS) == "split"

    assert all(r["source_uri"] != purged[0] for r in w.copy.values())
    at = w.gens[2].ids.tolist().index(3)
    assert np.allclose(w.gens[2].matrix[at], cw.unit(cw.mean_of(w.vectors(3))), atol=1e-5)
    assert w.gens[2].rows[3] == len(w.vectors(3)) == 59


async def test_a_row_a_purge_takes_while_an_assignment_moves_it_leaves_no_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A purge's delete lands between an assignment batch's read of the fresh tier and
    its insert: the row the batch inserted again for the purged one is deleted."""
    w = _namespace(monkeypatch)
    for i, v in enumerate(cw.blob(2, 5, seed=4)):
        w.add(f"doc://f/{i}", v, 0)
    insert = w.insert_copy_rows

    async def racing(rows: list[dict[str, Any]], *, ch: Any = None) -> None:
        await w.purge("doc://f/0")
        await insert(rows)

    monkeypatch.setattr(copy_repo, "insert_copy_rows", racing)
    value = str(w.slots[cw.GEN]["value"])
    cents = await upkeep.ivf_routers.load_generation(ORG, NS, MODEL, value)
    assert cents is not None

    assert await upkeep.assign(ORG, NS, model=MODEL, cents=cents, spent=lambda: False) == 5

    assert all(k[2] != "doc://f/0" for k in w.copy)
    assert {k[1] for k in w.copy if k[2].startswith("doc://f/")} == {2}


async def test_an_assignment_bounds_its_deletes_and_never_moves_a_row_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deletes of the moved rows lag: a pass begins no batch once
    `copy_repo.REWRITE_DELETES_AHEAD` of them are unapplied, and its last delete waits
    until they are all applied. A pass that stopped after a batch's insert, its delete
    not sent, leaves those rows under both ids: the next reads them again and inserts
    none of them twice."""
    w = _namespace(monkeypatch)
    for i, v in enumerate(cw.blob(2, 10, seed=4)):
        w.add(f"doc://f/{i}", v, 0)
    monkeypatch.setattr(upkeep, "ASSIGN_BATCH_ROWS", 2)
    monkeypatch.setattr(copy_repo, "REWRITE_DELETES_AHEAD", 2)
    w.lagging = True
    cents = await upkeep.ivf_routers.load_generation(ORG, NS, MODEL, str(w.slots[cw.GEN]["value"]))
    assert cents is not None

    def fresh() -> int:
        return sum(1 for k in w.copy if k[1] == 0)

    inserted: list[tuple[Any, ...]] = []  # a row inserted twice is two rows in ClickHouse
    insert = w.insert_copy_rows

    async def counted(rows: list[dict[str, Any]], *, ch: Any = None) -> None:
        inserted.extend(w._key(r) for r in rows)
        await insert(rows)

    monkeypatch.setattr(copy_repo, "insert_copy_rows", counted)

    assert await upkeep.assign(ORG, NS, model=MODEL, cents=cents, spent=lambda: False) == 4
    assert w.pending == [] and fresh() == 6

    sent = w.delete_rewritten

    async def unsent(*args: Any, **kw: Any) -> None:
        raise cw.Crash(0)

    monkeypatch.setattr(copy_repo, "delete_rewritten", unsent)
    with pytest.raises(cw.Crash):
        await upkeep.assign(ORG, NS, model=MODEL, cents=cents, spent=lambda: False)
    monkeypatch.setattr(copy_repo, "delete_rewritten", sent)
    assert fresh() == 6 and len(w.copy) == 160 + 10 + 2

    w.lagging = False
    assert await upkeep.assign(ORG, NS, model=MODEL, cents=cents, spent=lambda: False) == 6
    assert fresh() == 0 and len(w.copy) == 160 + 10
    assert {k[1] for k in w.copy if k[2].startswith("doc://f/")} == {2}
    assert len(inserted) == len(set(inserted)) == 10


async def test_the_clusters_a_purge_took_rows_from_are_recentred_before_the_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A purge deletes rows of cluster 2 outside the clusters lease; the next turn moves
    cluster 2 to the mean of the rows left as a new generation, deletes the one before,
    whose centroid holds the purged vectors, and settles the record."""
    w = _namespace(monkeypatch)
    monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", 1_000)
    p = _pass_open(monkeypatch)
    for i in range(10):
        await w.purge(f"doc://b/{i:03d}")
    kept = w.gens[1].matrix[0].tolist()

    assert await upkeep._turn(p, ORG, NS) == "counted"

    assert w.serving() == 2 and set(w.gens) == {2}
    held = w.gens[2]
    assert held.matrix[0].tolist() == kept
    assert np.allclose(held.matrix[1], cw.unit(cw.mean_of(w.vectors(2))), atol=1e-5)
    assert held.rows[2] == 30
    assert w.slots[cw.GEN]["detail"]["reason"] == "purge"
    assert w.slots[methods.RECENTRE_SLOT]["value"] == ""


async def test_a_recentre_of_every_cluster_goes_on_over_turns_before_the_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A purge took a row of cluster 2 of a generation a build before the means of the
    members served, so its re-centre moves every cluster. A turn whose budget is spent
    after one cluster writes that one and leaves the record and the count to the next;
    the record is settled once each cluster sits at the mean of the rows it holds."""
    w = _namespace(monkeypatch)
    del w.slots[cw.GEN]["detail"][upkeep.OF_MEMBERS]
    monkeypatch.setattr(copy_repo, "MEAN_ROWS", 1)
    monkeypatch.setattr(upkeep._Pass, "spent", lambda self: True)
    await w.purge("doc://b/000")
    p = _pass()

    assert await upkeep._turn(p, ORG, NS) == "recentring"
    assert set((await vector_recentre.due_in(ORG, NS)).clusters) == {2}
    assert set(w.gens) == {w.serving()}
    assert await upkeep._turn(p, ORG, NS) == "counted"

    assert (await vector_recentre.due_in(ORG, NS)).clusters == {}
    held = w.gens[w.serving()]
    assert set(w.gens) == {w.serving()} and held.ids.tolist() == [1, 2]
    for at, cid in enumerate(held.ids.tolist()):
        assert np.allclose(held.matrix[at], cw.unit(cw.mean_of(w.vectors(cid))), atol=1e-5)
    assert w.slots[cw.GEN]["detail"][upkeep.OF_MEMBERS] == w.serving()


async def test_recorded_clusters_are_settled_as_the_turns_move_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A purge took rows of both clusters of a generation of members. A turn whose
    budget is spent after one cluster moves it and settles its record alone; the next
    moves the other, settles it and counts."""
    w = _namespace(monkeypatch)
    monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", 1_000)
    monkeypatch.setattr(copy_repo, "MEAN_ROWS", 1)
    monkeypatch.setattr(upkeep._Pass, "spent", lambda self: True)
    await w.purge("doc://a/000")
    await w.purge("doc://b/000")
    kept = w.gens[1].matrix[1].tolist()
    p = _pass()

    assert await upkeep._turn(p, ORG, NS) == "recentring"
    assert set((await vector_recentre.due_in(ORG, NS)).clusters) == {2}
    held = w.gens[w.serving()]
    assert np.allclose(held.matrix[0], cw.unit(cw.mean_of(w.vectors(1))), atol=1e-5)
    assert held.matrix[1].tolist() == kept

    assert await upkeep._turn(p, ORG, NS) == "counted"
    assert (await vector_recentre.due_in(ORG, NS)).clusters == {}
    held = w.gens[w.serving()]
    assert set(w.gens) == {w.serving()} and w.slots[cw.GEN]["detail"]["reason"] == "purge"
    for at, cid in enumerate(held.ids.tolist()):
        assert np.allclose(held.matrix[at], cw.unit(cw.mean_of(w.vectors(cid))), atol=1e-5)


async def test_a_split_under_way_ends_after_the_method_moved_off_the_clusters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The namespace moved to `exact` while its split waited out the hold: the pass still
    deletes the rows copied from the cluster they left, so none stays under both ids."""
    w = _namespace(monkeypatch)
    monkeypatch.setattr(upkeep, "get_embedder", lambda: SimpleNamespace(model_name=MODEL))
    monkeypatch.setattr(org_registry, "work_refused", _nothing_refused)
    monkeypatch.setattr(budget, "switched_off", lambda: False)
    assert await upkeep._turn(_pass_open(monkeypatch), ORG, NS) == "split"
    w.age()
    exact = vi.index_state({"org": ORG, "namespace": NS, "method": "exact", "build": vi.READY})

    assert await _run_once([exact], time.monotonic()) == {"maintenance.split_done": 1}
    _settled(w)
    assert [len(w.vectors(c)) for c in (1, 2, 3)] == [60, 40, 60]
    # with no split under way, a namespace of no clusters is passed over
    assert await _run_once([exact], time.monotonic()) == {}


async def test_a_pass_counts_each_settled_namespace_into_its_row_and_the_gauge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _namespace(monkeypatch)
    w.slots[methods.COPY_SLOT] = {"value": vi.READY, "detail": {}, "age_ms": 0}

    async def nothing_refused() -> list[str]:
        return []

    class _Embedder:
        model_name = MODEL

    monkeypatch.setattr(org_registry, "work_refused", nothing_refused)
    monkeypatch.setattr(upkeep, "get_embedder", lambda: _Embedder())
    monkeypatch.setattr(budget, "switched_off", lambda: False)
    budget.reset_levels()

    def state(method: str, build: str = vi.READY) -> IndexState:
        return vi.index_state({"org": ORG, "namespace": NS, "method": method, "build": build})

    # a build under way owns the clusters, and a method of no clusters has none
    assert await _run_once([state(vi.IVF, vi.CLUSTERING)], 0.0) == {}
    assert await _run_once([state("exact")], 0.0) == {}
    assert methods.MAINTENANCE_SLOT not in w.slots

    # an hnsw namespace with a copy and a serving generation is counted, and
    # its oversized cluster split
    w.state = state(vi.HNSW)
    assert await _run_once([state(vi.HNSW)], time.monotonic()) == {"maintenance.split": 1}
    assert budget.fresh_rows() == {"documents": 0}
    # a split under way goes on whatever its build's state, once the hold passed
    w.age()
    w.state = state(vi.IVF, vi.CLUSTERING)
    assert await _run_once([state(vi.IVF, vi.CLUSTERING)], time.monotonic()) == {
        "maintenance.split_done": 1
    }
    # counted an hour ago at most: not due, and the gauge reads its last count
    w.slots[cw.UPKEEP]["detail"]["fresh_rows"] = 7
    assert await _run_once([state(vi.HNSW)], time.monotonic()) == {}
    assert budget.fresh_rows() == {"documents": 7}


async def test_a_move_away_from_ivf_keeps_the_clusters_it_serves_upkept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move from `ivf` to a scan keeps the clusters serving until its check passes, and
    until the next set once it failed, while the writers file rows into them: the upkeep
    counts and splits them, though no `ivf` build owns the namespace. Once the move is
    ready no search reads them, and the upkeep passes the namespace over."""
    w = _namespace(monkeypatch)
    monkeypatch.setattr(upkeep, "get_embedder", lambda: SimpleNamespace(model_name=MODEL))
    monkeypatch.setattr(org_registry, "work_refused", _nothing_refused)
    monkeypatch.setattr(budget, "switched_off", lambda: False)

    def moved(build: str, serving: str) -> IndexState:
        row = {"org": ORG, "namespace": NS, "method": vi.CODES_FIRST, "build": build}
        detail = {"method": vi.CODES_FIRST, vi.SERVING: serving}
        return vi.index_state({**row, "build_detail": json.dumps(detail)})

    w.state = moved(vi.READY, vi.CODES_FIRST)
    assert await _run_once([w.state], time.monotonic()) == {}
    assert methods.MAINTENANCE_SLOT not in w.slots

    w.state = moved(vi.FAILED, vi.IVF)
    assert await _run_once([w.state], time.monotonic()) == {"maintenance.split": 1}


async def test_a_build_begun_again_earlier_in_the_pass_keeps_its_clusters_from_a_split(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pass read the `ivf` build `ready`; its turn earlier in the same pass began it
    again. The upkeep reads the build again under the lease and leaves the namespace,
    whose oversized cluster would split, to the build."""
    w = _namespace(monkeypatch)
    monkeypatch.setattr(upkeep, "get_embedder", lambda: SimpleNamespace(model_name=MODEL))
    monkeypatch.setattr(org_registry, "work_refused", _nothing_refused)
    monkeypatch.setattr(budget, "switched_off", lambda: False)
    w.state = vi.index_state(
        {"org": ORG, "namespace": NS, "method": vi.IVF, "build": vi.CLUSTERING}
    )
    began = [vi.index_state({"org": ORG, "namespace": NS, "method": vi.IVF, "build": vi.READY})]

    assert await _run_once(began, time.monotonic()) == {"maintenance.unsettled": 1}
    assert methods.MAINTENANCE_SLOT not in w.slots and set(w.gens) == {1}
    assert w.vectors(1) and not w.vectors(3)


async def _nothing_refused() -> list[str]:
    return []


def test_the_means_are_read_in_batches_of_bounded_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(copy_repo, "MEAN_ROWS", 100)
    rows = {1: 40, 2: 60, 3: 30, 4: 250, 5: 10, 6: 0}

    # a batch closes before the cluster that would take it past the bound; a cluster
    # past it alone is read alone, and one with no count adds no rows
    assert copy_repo.mean_batches([1, 2, 3, 4, 5, 6, 7], rows) == [[1, 2], [3], [4], [5, 6, 7]]
    assert copy_repo.mean_batches([], rows) == []
    # a first cluster with no row, or with no count, opens the first batch
    assert copy_repo.mean_batches([6, 1], rows) == [[6, 1]]
    assert copy_repo.mean_batches([7], rows) == [[7]]


# --- the statements, on clickhouse-local ---

local = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

_COPY_DDL = ddl_less_vector_codec("chunk_ivf")


def _row(uri: str, cid: int, vector: list[float], **over: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": NS,
        "embedding_model": MODEL,
        "set_id": 0,
        "cid": cid,
        "band": 72,
        "source_uri": uri,
        "chunk_idx": 0,
        "doc_version": 1,
        "hidden": 0,
        "agent": "writer",
        "user_id": "alice",
        "session_id": "s1",
        "label_set_id": 0,
        "reach_removed": [],
        "embed_input_sha256": "",
        "embedding": vector,
        "created_at": "2026-01-02 03:04:05",
        "retention_days": 30,
        "org_retention_days": 90,
        "warm_days": 7,
        **over,
    }


A = [1.0, 0.0, 0.0, 0.0]
B = [0.0, 1.0, 0.0, 0.0]
CENTRES = (np.asarray(A, dtype=np.float32), np.asarray(B, dtype=np.float32))


@pytest.fixture
def ch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    client = KeptCH(tmp_path, _COPY_DDL, ddl("chunk_supersessions"))
    monkeypatch.setattr(copy_repo, "_default_client", lambda: client)
    return client


async def _rows(ch: KeptCH) -> list[dict[str, Any]]:
    return await ch.query_all(
        "SELECT cid, band, part_key, set_id, source_uri, hidden, user_id, label_set_id, "
        "reach_removed, created_at, retention_days, org_retention_days, warm_days "
        "FROM loom.chunk_ivf ORDER BY cid, source_uri"
    )


@local
async def test_the_rows_copied_to_the_new_cluster_keep_their_set_labels_band_and_stamps(
    ch: KeptCH,
) -> None:
    await ch.insert(
        "loom.chunk_ivf",
        [
            _row("doc://a", 1, A),
            _row(
                "doc://b",
                1,
                [0.1, 1.0, 0.0, 0.0],
                set_id=9,
                label_set_id=7,
                reach_removed=["ns-b"],
                hidden=1,
                user_id="bob",
            ),
        ],
    )

    await copy_repo.copy_side_b(ORG, NS, model=MODEL, cid=1, to=5, centres=CENTRES)

    rows = await _rows(ch)
    assert [(r["cid"], r["source_uri"]) for r in rows] == [
        (1, "doc://a"),
        (1, "doc://b"),
        (5, "doc://b"),
    ]
    copied, source = rows[2], rows[1]
    assert {k: v for k, v in copied.items() if k not in ("cid", "part_key")} == {
        k: v for k, v in source.items() if k not in ("cid", "part_key")
    }
    assert (copied["set_id"], copied["label_set_id"], copied["reach_removed"]) == (9, 7, ["ns-b"])
    # the partition the band and the new id place it in, as a writer's row would be
    assert copied["part_key"] == 72 + 5 % 8

    means = await copy_repo.split_means(ORG, NS, model=MODEL, cid=1, to=5, centres=CENTRES)
    assert {c: n for c, (n, _) in means.items()} == {1: 1, 5: 1}
    assert np.allclose(means[1][1], A, atol=1e-2)


@local
async def test_the_moved_rows_leave_the_former_cluster_by_literal_key(ch: KeptCH) -> None:
    """A row a writer put in the former cluster after the copy stays, though it is
    nearer the new centre."""
    await ch.insert(
        "loom.chunk_ivf",
        [_row("doc://a", 1, A), _row("doc://b", 1, B), _row("doc://c", 1, B, set_id=9)],
    )
    await copy_repo.copy_side_b(ORG, NS, model=MODEL, cid=1, to=5, centres=CENTRES)
    await ch.insert("loom.chunk_ivf", [_row("doc://late", 1, B)])

    first = await copy_repo.moved_keys(ORG, NS, model=MODEL, to=5, after=(0, "", 0, 0), rows=1)
    assert first == [(0, "doc://b", 0, 1)]
    rest = await copy_repo.moved_keys(ORG, NS, model=MODEL, to=5, after=first[-1], rows=10)
    assert rest == [(9, "doc://c", 0, 1)]
    await copy_repo.delete_moved(ORG, NS, model=MODEL, cid=1, keys=first + rest)

    rows = await _rows(ch)
    assert [(r["cid"], r["source_uri"]) for r in rows] == [
        (1, "doc://a"),
        (1, "doc://late"),
        (5, "doc://b"),
        (5, "doc://c"),
    ]
    sample = await copy_repo.split_sample(ORG, NS, model=MODEL, cid=5, rows=10)
    assert sample.shape == (2, 4)

    await copy_repo.delete_copies(ORG, NS, model=MODEL, cid=5)
    assert {r["cid"] for r in await _rows(ch)} == {1}


@local
async def test_the_means_leave_out_the_erased_rows_and_the_fresh_tier_is_never_touched(
    ch: KeptCH,
) -> None:
    await ch.insert(
        "loom.chunk_ivf",
        [
            _row("doc://a", 1, [2.0, 0.0, 0.0, 0.0]),
            _row("doc://b", 1, [0.0, 3.0, 0.0, 0.0], user_id="bob"),
            _row("doc://c", 2, B, user_id="bob"),
            _row("doc://d", 0, A, user_id="bob"),
            _row("doc://e", 3, A, namespace="other", user_id="bob"),
        ],
    )
    where, params = "user_id = {uid:String}", {"uid": "bob"}

    assert await copy_repo.erased_namespaces(ORG, where=where, params=params) == [
        (NS, MODEL),
        ("other", MODEL),
    ]
    assert await copy_repo.touched_clusters(ORG, NS, model=MODEL, where=where, params=params) == [
        1,
        2,
    ]
    left = await copy_repo.survivor_means(
        ORG, NS, model=MODEL, cids=[1, 2], where=where, params=params, rows={1: 2, 2: 1}
    )
    # cluster 2 keeps no row; cluster 1 the mean of its unit rows left
    assert list(left) == [1]
    assert left[1][0] == 1 and np.allclose(left[1][1], A)


@local
@pytest.mark.copy_rows
async def test_a_fresh_tier_row_assigned_keeps_its_set_and_labels(ch: KeptCH) -> None:
    await ch.insert(
        "loom.chunk_ivf",
        [_row("doc://f", 0, B, band=0, set_id=9, label_set_id=7, reach_removed=["ns-b"])],
    )
    cents = ivf.Centroids(
        generation=1,
        matrix=np.stack(CENTRES),
        ids=np.array([1, 2], dtype=np.uint32),
        sizes={},
        band=72,
    )

    assert await upkeep.assign(ORG, NS, model=MODEL, cents=cents, spent=lambda: False) == 1

    [row] = await _rows(ch)
    assert (row["cid"], row["band"], row["part_key"]) == (2, 72, 72 + 2 % 8)
    # (the client's insert stamps its retention, which clickhouse-local leaves out)
    assert (row["set_id"], row["label_set_id"], row["reach_removed"]) == (9, 7, ["ns-b"])


class _BlockCH(KeptCH):
    """KeptCH whose insert sends a batch as one block, read from a file, as the
    server's client sends it: one insert, whatever partitions its rows fall in."""

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: Any = None, **_: Any
    ) -> None:
        block = self.path / "block.jsonl"
        block.write_text("\n".join(json.dumps(r, default=str) for r in rows))
        await self.execute(
            f"INSERT INTO {table} ({', '.join(rows[0])}) FROM INFILE '{block}' FORMAT JSONEachRow"
        )


def _chunk(namespace: str, uri: str) -> dict[str, Any]:
    """A chunk row of the namespace as a write stores it."""
    return {
        "org": ORG,
        "namespace": namespace,
        "embedding_model": MODEL,
        "source_uri": uri,
        "chunk_idx": 0,
        "doc_version": 1,
        "hidden": 0,
        "agent": "writer",
        "user_id": "alice",
        "session_id": "s1",
        "embed_input_sha256": "",
        "embedding": A,
        "embedding_dim": len(A),
        "created_at": "2026-01-02 03:04:05",
    }


@local
@pytest.mark.copy_rows
async def test_small_namespaces_share_the_64_buckets_and_a_band_keeps_its_8_partitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy rows a chunk write builds, a batch an insert: those of 10,000 namespaces
    with no band, three rows each in the fresh tier, fall in at most the 64 shared
    buckets, and a banded namespace's rows, whatever their clusters, in the 8 partitions
    from its band."""
    client = _BlockCH(tmp_path, _COPY_DDL)
    monkeypatch.setattr(copy_repo, "_default_client", lambda: client)
    small = [_chunk(f"ns-{i:05d}", f"doc://{j}") for i in range(10_000) for j in range(3)]
    await copy_repo.insert_copy_rows(vector_copy.copy_rows(small))
    banded = [_chunk(NS, f"doc://b/{j:02d}") for j in range(20)]
    assigned = {(ORG, NS, MODEL): ivf.Assigned(cids=range(1, 21), band=72)}
    await copy_repo.insert_copy_rows(vector_copy.copy_rows(banded, assigned))

    held = await client.query_all(
        "SELECT namespace = {ns:String} AS banded, uniqExact(namespace) AS namespaces, "
        "groupUniqArray(part_key) AS keys FROM loom.chunk_ivf GROUP BY banded ORDER BY banded",
        {"ns": NS},
    )
    [shared, own] = [(r["namespaces"], sorted(r["keys"])) for r in held]
    assert shared[0] == 10_000 and len(shared[1]) <= ivf.SHARED_BUCKETS
    assert all(k < ivf.SHARED_BUCKETS for k in shared[1])
    assert own == (1, list(range(72, 72 + ivf.BAND_PARTITIONS)))
    parts = await client.query_one(
        "SELECT uniqExact(partition_id) AS n FROM system.parts "
        "WHERE database = 'loom' AND table = 'chunk_ivf' AND active"
    )
    assert parts["n"] == len(shared[1]) + ivf.BAND_PARTITIONS
