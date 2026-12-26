"""The content directory under the Postgres authority, on a Postgres database and ClickHouse
shard databases of the test's own (LOOM_PG_DSN, LOOM_CH_*): each way a namespace is created
commits its one directory row and released writer leases in the creating transaction, and a
rollback leaves neither; `place` picks a dedicated shard first and refuses another org's,
draws ids that carry the cell's number and never come back, and refuses ids a shard holds;
a released lease row is taken over; a shard's statements reach its database on the
warehouse's inserting member, which a change of the warehouse's row moves; the reader's rule
on `placement` rows (moved, dropping, restoring) and a move's target check; and a process
with no listener hears another's change within the fence."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator

import pytest

from server.core import (
    content_directory,
    content_placement,
    leases,
    namespace_creation,
    naming,
    pg,
    pg_registry,
)
from server.core.content_directory import NamespaceNotPlaced, ShardRefused
from server.core.errors import ErasureRunningError
from server.knowledge.store import pg_knowledge_mirrors
from server.settings import settings
from tests.integration._content_shards import Shards, own_shards
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with own_shards(monkeypatch) as found:
        yield found


async def _place(org: str, namespace: str, shard: int | None = None) -> content_directory.Entry:
    async with pg.transaction() as conn:
        made = await content_directory.place(conn, org, [namespace], shard=shard)
    await content_placement.insert_placement(made)
    return made[0]


async def _sequences(shards: Shards) -> list[tuple[int, bool]]:
    rows = await shards.fetch(
        "SELECT last_value, is_called FROM loom.content_org_ids UNION ALL "
        "SELECT last_value, is_called FROM loom.content_ns_ids"
    )
    return [(int(r[0]), bool(r[1])) for r in rows]


async def _set_sequences(shards: Shards, values: list[tuple[int, bool]]) -> None:
    for name, (value, called) in zip(
        ("loom.content_org_ids", "loom.content_ns_ids"), values, strict=True
    ):
        await shards.fetch("SELECT setval($1::regclass, $2, $3)", name, value, called)


async def test_each_creation_commits_one_row_and_released_leases_and_a_rollback_neither(
    shards: Shards,
) -> None:
    namespace_creation.register(content_placement.place_on_creation)
    org = unique_org("cd-create")
    await pg_registry.write([{"org": org, "namespace": "team"}])
    await pg_registry.autoregister([{"org": org, "namespace": "auto"}])
    await pg_knowledge_mirrors.write(org, {"acl-team": "team"}, deleted=False)
    # A second write of a namespace that has its row makes nothing.
    await pg_registry.write([{"org": org, "namespace": "team", "title": "the team"}])

    async def refuse(conn: object) -> None:
        raise RuntimeError("the registration rolls back")

    with pytest.raises(RuntimeError):
        await pg_registry.write([{"org": org, "namespace": "gone"}], beside=refuse)

    rows = await shards.fetch(
        "SELECT namespace, ns_id, shard, target, state, generation, writer_buckets "
        "FROM loom.content_namespaces WHERE org = $1 ORDER BY namespace",
        org,
    )
    names = ["acl-team", "auto", "team"]
    assert [r["namespace"] for r in rows] == names
    pooled = shards.pooled[0]
    for r in rows:
        assert json.loads(r["shard"]) == [{"first": 0, "last": 0, "shard": pooled}]
        assert (json.loads(r["target"]), r["state"], r["generation"], r["writer_buckets"]) == (
            [],
            "active",
            1,
            1,
        )
    org_id = (await shards.fetch("SELECT org_id FROM loom.content_orgs WHERE org = $1", org))[0][0]
    held = await shards.fetch(
        "SELECT name, holder, renewed_at + make_interval(secs => ttl_s) < now() AS past "
        "FROM loom.leases WHERE starts_with(name, $1) ORDER BY name",
        f"content-writer:{org_id}:",
    )
    assert sorted(r["name"] for r in held) == sorted(
        f"content-writer:{org_id}:{r['ns_id']}:0" for r in rows
    )
    assert {(r["holder"], r["past"]) for r in held} == {("", True)}
    # Each new row's placement row went in once the registration committed.
    client = await content_directory.client(pooled)
    found = await content_placement.rows(client, org_id, [r["ns_id"] for r in rows])
    assert sorted((p.namespace, p.org, p.state, p.generation, p.cell) for p in found.values()) == [
        (n, org, "active", 1, 0) for n in names
    ]


async def test_a_created_name_with_no_row_raises_and_a_name_never_created_answers_empty(
    shards: Shards,
) -> None:
    """With no creation hook, a registry row and a mirror row make no directory row: each
    name raises NamespaceNotPlaced, the mirror's found by its mirror row alone. A name with
    neither answers empty, as does one that only a mirror row of another form names, which
    no mirror has."""
    org = unique_org("cd-unplaced")
    mirror = naming.new_mirror_name()
    await pg_registry.write([{"org": org, "namespace": "team"}])
    await pg_knowledge_mirrors.write(org, {mirror: "team", "acl-team": "team"}, deleted=False)
    registered = await shards.fetch("SELECT namespace FROM loom.namespaces WHERE org = $1", org)
    assert [r["namespace"] for r in registered] == ["team"]
    for name in ("team", mirror):
        with pytest.raises(NamespaceNotPlaced):
            await content_directory.resolve(org, [name])
    found = await content_directory.resolve(org, ["never", "acl-team"])
    assert (dict(found.placed), found.left_out) == ({}, ())


async def test_a_released_lease_row_is_taken_over(shards: Shards) -> None:
    entry = await _place(unique_org("cd-lease"), "team")
    name = entry.lease_names()[0]
    before = (await shards.fetch("SELECT nonce, token FROM loom.leases WHERE name = $1", name))[0]

    async def released(holder: str) -> bool:
        return holder == ""

    lease = leases.RowLease(name, ttl_s=30, holder="writer-1", may_take_over=released)
    assert await lease.attempt()
    try:
        after = (
            await shards.fetch("SELECT holder, nonce, token FROM loom.leases WHERE name = $1", name)
        )[0]
        assert after["holder"] == "writer-1"
        assert (after["nonce"], after["token"] > before["token"]) == (lease.nonce, True)
        assert before["nonce"] != lease.nonce
    finally:
        await lease.release()


async def test_place_takes_the_dedicated_shard_first_and_refuses_another_orgs(
    shards: Shards,
) -> None:
    own = await _place(shards.dedicated_org, "team")
    assert own.shard_ids() == (shards.dedicated,)
    other = unique_org("cd-other")
    assert (await _place(other, "team")).shard_ids() == (shards.pooled[0],)
    with pytest.raises(ShardRefused, match="dedicated to another org"):
        await _place(other, "second", shard=shards.dedicated)
    assert not await shards.fetch(
        "SELECT 1 FROM loom.content_namespaces WHERE org = $1 AND namespace = 'second'", other
    )
    with pytest.raises(ShardRefused, match="another org's"):
        async with content_directory.writing() as w:
            warehouse = (await content_directory.get_shard(shards.dedicated)).warehouse
            await content_directory.register_shard(w, "dedicated", other, warehouse, "x_db", 1)


async def test_ids_carry_the_cells_number_and_are_never_reused(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "cell_number", 3)
    a, b = unique_org("cd-ids-a"), unique_org("cd-ids-b")
    first = [await _place(a, "x"), await _place(a, "y"), await _place(b, "x")]
    for e in first:
        assert e.org_id >> content_directory.ID_BITS == e.ns_id >> content_directory.ID_BITS == 3
    assert first[0].org_id == first[1].org_id != first[2].org_id
    async with content_directory.writing() as w:
        old, new = await content_directory.renumber(w, a, "x")
    issued = {e.ns_id for e in first}
    assert old.ns_id == first[0].ns_id and new.ns_id not in issued
    assert (new.state, new.generation, new.shards) == ("active", 1, old.shards)
    names = await shards.fetch(
        "SELECT name, holder FROM loom.leases WHERE starts_with(name, $1) ORDER BY name",
        f"content-writer:{old.org_id}:",
    )
    assert {r["name"] for r in names} >= {*old.lease_names(), *new.lease_names()}
    async with content_directory.writing() as w:
        await content_directory.forget_leases(w, old.org_id, old.ns_id)
    left = await shards.fetch(
        "SELECT name FROM loom.leases WHERE starts_with(name, $1)",
        f"content-writer:{old.org_id}:{old.ns_id}:",
    )
    assert left == []


async def test_place_refuses_ids_a_shard_already_holds(shards: Shards) -> None:
    shard = shards.pooled[1]
    before = await _sequences(shards)
    held = await _place(unique_org("cd-held"), "x", shard)
    after = await _sequences(shards)
    rewound = unique_org("cd-rewound")
    try:
        await _set_sequences(shards, before)
        with pytest.raises(ShardRefused, match="already holds"):
            await _place(rewound, "x", shard)
    finally:
        await _set_sequences(shards, after)
    for table in ("content_namespaces", "content_orgs"):
        assert not await shards.fetch(f"SELECT 1 FROM loom.{table} WHERE org = $1", rewound)
    # An id-only `dropped` row, names cleared, holds its id as well.
    upcoming = after[1][0] + 1
    client = await content_directory.client(shard)
    gone = content_placement.Placed(999, upcoming, 1, "dropped", 0, "", "")
    await content_placement.insert(client, [gone])
    with pytest.raises(ShardRefused, match="already holds"):
        await _place(held.org, "y", shard)
    # A namespace erasure's fresh id is refused the same way: the refused placement drew
    # `upcoming`, so the erasure draws the id after it.
    next_gone = content_placement.Placed(999, upcoming + 1, 1, "dropped", 0, "", "")
    await content_placement.insert(client, [next_gone])
    with pytest.raises(ShardRefused, match="already holds"):
        async with content_directory.writing() as w:
            await content_directory.renumber(w, held.org, "x")
    assert (await content_directory.read_for_write(held.org, "x")).ns_id == held.ns_id


async def test_two_shards_of_a_warehouse_reach_its_inserting_member_each_in_its_database(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = shards.pooled
    for shard, database in ((a, shards.databases[0]), (b, shards.databases[1])):
        client = await content_directory.client(shard)
        row = await client.query_one("SELECT currentDatabase() AS db")
        assert row["db"] == database
    # Another member marked as inserting, one statement: heard within the fence.
    monkeypatch.setattr(settings, "acl_watermark_poll_seconds", 0.0)
    host, _, port = shards.member.rpartition(":")
    other = f"{'127.0.0.1' if host != '127.0.0.1' else 'localhost'}:{port}"
    warehouse = (await content_directory.get_shard(a)).warehouse
    async with content_directory.writing() as w:
        await w.conn.execute(
            "UPDATE loom.content_warehouses SET services = $2 WHERE warehouse = $1",
            warehouse,
            [
                {"name": shards.member, "inserts": False, "spare": False, "started_at": None},
                {"name": other, "inserts": True, "spare": False, "started_at": None},
            ],
        )
        await w.bump("", content_directory.REGISTRY_KIND)
    for shard in (a, b):
        found = await content_directory.get_shard(shard)
        warehouse = await content_directory.get_warehouse(found.warehouse)
        route = content_directory.route(found, warehouse)
        assert route[:2] == (other.rpartition(":")[0], int(port))
        assert (
            await (await content_directory.client(shard)).query_one(
                "SELECT currentDatabase() AS db"
            )
        )["db"] == found.database


async def test_a_reader_behind_the_shard_reads_again_once_then_refuses(shards: Shards) -> None:
    org = unique_org("cd-moved")
    entry = await _place(org, "team")
    assert (await content_placement.served(org, ["team"])).placed["team"].generation == 1
    client = await content_directory.client(entry.shard_ids()[0])
    # The flip, unheard: the shard and the directory at generation 2, no generation bumped.
    await shards.fetch(
        "UPDATE loom.content_namespaces SET generation = 2 WHERE org = $1 AND namespace = $2",
        org,
        "team",
    )
    await content_placement.insert(client, [content_placement.placed_row(entry, generation=2)])
    assert (await content_placement.served(org, ["team"])).placed["team"].generation == 2
    # Draining at generation 3, which the directory does not name: a 503, never empty.
    await content_placement.insert(
        client, [content_placement.placed_row(entry, "draining", generation=3)]
    )
    with pytest.raises(Exception, match="moved during the read") as refused:
        await content_placement.served(org, ["team"])
    assert getattr(refused.value, "status_code", 0) == 503


async def test_a_dropping_row_outranks_an_active_reinsert_and_the_guard_refuses(
    shards: Shards,
) -> None:
    org = unique_org("cd-dropping")
    entry = await _place(org, "team")
    client = await content_directory.client(entry.shard_ids()[0])
    assert await content_placement.admits(client, entry)
    await content_placement.insert(
        client, [content_placement.placed_row(entry, "dropping", generation=2)]
    )
    # A writer's idempotent re-insert at the old generation, after the erasure's row.
    await content_placement.insert(client, [content_placement.placed_row(entry)])
    found = await content_placement.rows(client, entry.org_id, [entry.ns_id])
    assert (found[entry.ns_id].state, found[entry.ns_id].generation) == ("dropping", 2)
    assert not await content_placement.admits(client, entry)
    served = await content_placement.served(org, ["team"])
    assert (dict(served.placed), served.empty) == ({}, ("team",))
    # The erasure's Postgres step: a fresh id, active and writable, read from the next read.
    async with content_directory.writing() as w:
        _, fresh = await content_directory.renumber(w, org, "team")
    await content_placement.insert_placement([fresh])
    content_directory.clear()
    assert (await content_placement.served(org, ["team"])).placed["team"].ns_id == fresh.ns_id


@pytest.mark.parametrize("state", ["dropping", "restoring"])
async def test_a_dropping_or_restoring_namespace_is_left_out_named_and_refused_to_writers(
    shards: Shards, state: str
) -> None:
    org, stranger = unique_org("cd-left"), unique_org("cd-stranger")
    await _place(org, "team")
    await _place(stranger, "team")
    async with content_directory.writing() as w:
        await content_directory.set_state(w, org, "team", state)
    found = await content_placement.served(org, ["team"])
    assert (dict(found.placed), found.left_out) == ({}, ("team",))
    assert found.coverage() is not None
    # Another org's namespace of the same name is its own, and names nothing of this one.
    other = await content_placement.served(stranger, ["team"])
    assert (list(other.placed), other.left_out) == (["team"], ())
    if state == "dropping":
        with pytest.raises(ErasureRunningError):
            await content_directory.read_for_write(org, "team")
    else:
        with pytest.raises(Exception, match="being restored") as refused:
            await content_directory.read_for_write(org, "team")
        assert getattr(refused.value, "status_code", 0) == 503


async def test_a_restoring_placement_row_leaves_the_namespace_out(shards: Shards) -> None:
    org = unique_org("cd-restoring")
    entry = await _place(org, "team")
    client = await content_directory.client(entry.shard_ids()[0])
    await content_placement.insert(client, [content_placement.placed_row(entry, "restoring")])
    found = await content_placement.served(org, ["team"])
    assert (dict(found.placed), found.left_out) == ({}, ("team",))


async def test_a_move_target_holding_the_ids_elsewhere_is_refused(shards: Shards) -> None:
    org = unique_org("cd-target")
    entry = await _place(org, "team", shards.pooled[0])
    target = shards.pooled[1]
    await content_placement.check_target_shard(target, entry)
    client = await content_directory.client(target)
    left = content_placement.Placed(entry.org_id, entry.ns_id, 1, "dropped", 0, "", "")
    await content_placement.insert(client, [left])
    # The id-only row this namespace left there, naming this cell: admitted.
    await content_placement.check_target_shard(target, entry)
    await content_placement.insert(
        client,
        [content_placement.Placed(entry.org_id, entry.ns_id, 2, "active", 0, "someone", "team")],
    )
    with pytest.raises(ShardRefused, match="under another name"):
        await content_placement.check_target_shard(target, entry)
    with pytest.raises(ShardRefused, match="dedicated to another org"):
        await content_placement.check_target_shard(shards.dedicated, entry)


_READER = """
import asyncio, sys
from server.core import content_directory

async def main(org, namespace):
    first = await content_directory.resolve(org, [namespace])
    print(len(first.placed), flush=True)
    sys.stdin.readline()
    second = await content_directory.resolve(org, [namespace])
    print(",".join(second.left_out), flush=True)

asyncio.run(main(*sys.argv[1:]))
"""


async def test_a_process_with_no_listener_hears_a_change_within_the_fence(
    shards: Shards,
) -> None:
    org = unique_org("cd-peer")
    await _place(org, "team")
    env = {
        **os.environ,
        "LOOM_PG_DSN": shards.dsn,
        "LOOM_STORAGE_AUTHORITY": "postgres",
        "LOOM_ACL_WATERMARK_POLL_SECONDS": "0.5",
    }
    peer = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _READER,
        org,
        "team",
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    assert peer.stdin is not None and peer.stdout is not None
    try:
        assert (await asyncio.wait_for(peer.stdout.readline(), 60)).strip() == b"1"
        async with content_directory.writing() as w:
            await content_directory.set_state(w, org, "team", "restoring")
        await asyncio.sleep(1.0)  # past the poll interval, within the stale bound
        peer.stdin.write(b"\n")
        await peer.stdin.drain()
        assert (await asyncio.wait_for(peer.stdout.readline(), 60)).strip() == b"team"
    finally:
        if peer.returncode is None:
            peer.kill()
        await peer.wait()
