"""The content directory's fault cases (cases.py), run in a child under the cell's own
environment (child.py `directory`) against the run's shard containers. Each case answers
the invariant it judges and the problems it found, which the runner reports as
violations.

stale-directory-after-flip  a reader whose cached directory row is a generation behind the
                            shard's `placement` row re-reads the directory and answers from
                            the new generation; two generations behind, it refuses (503)
directory-read-fails        a directory read cut mid-request refuses the read (503); nothing
                            is answered from a shard
two-cells-one-shard         two orgs placed from two cells with the same sequence values on
                            one pooled shard get distinct ids, and neither reads the other's
rewound-sequence            `place` refuses the ids a rewound sequence issues again

Each child names its orgs apart (`_org`), so a case runs again on the same stores.
"""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from server.core import ch, content_directory, content_placement, pg
from server.core.content_directory import Entry, ShardRefused
from server.core.schema import content_migrate
from server.settings import settings
from tests.integration._fault_proxy import FaultProxy

DATABASE = "fg_directory"
DEDICATED_ORG = "fg-dir-dedicated"
_SEQUENCES = ("loom.content_org_ids", "loom.content_ns_ids")
_RUN = secrets.token_hex(4)


def _org(label: str) -> str:
    """An org of this child's own."""
    return f"fg-dir-{label}-{_RUN}"


async def _shards(ports: Mapping[str, int]) -> dict[str, int]:
    """Each shard container's shard id: one warehouse each, registered once, its shard
    pooled but for the container named `dedicated`, with the content migrations applied."""
    ids: dict[str, int] = {}
    for name, port in sorted(ports.items()):
        warehouse = f"fg-{name}"
        shard = await pg.fetchval(
            "SELECT shard FROM loom.content_shards WHERE warehouse = $1", warehouse
        )
        if shard is None:
            dedicated = name == "dedicated"
            async with content_directory.writing() as w:
                await content_directory.register_warehouse(w, warehouse, f"127.0.0.1:{port}")
                shard = await content_directory.register_shard(
                    w,
                    "dedicated" if dedicated else "pooled",
                    DEDICATED_ORG if dedicated else "",
                    warehouse,
                    DATABASE,
                    1 << 40,
                )
        await content_migrate.apply_shard(int(shard))
        ids[name] = int(shard)
    return ids


async def _place(org: str, namespace: str, shard: int | None = None) -> Entry:
    """`namespace` of `org` placed, with its `placement` row."""
    async with pg.transaction() as conn:
        made = await content_directory.place(conn, org, [namespace], shard=shard)
    await content_placement.insert_placement(made)
    if made:
        return made[0]
    return (await content_directory.resolve(org, [namespace])).placed[namespace]


async def _sequences() -> list[tuple[int, bool]]:
    found = []
    for name in _SEQUENCES:
        row = await pg.fetchrow(f"SELECT last_value, is_called FROM {name}")
        found.append((int(row["last_value"]), bool(row["is_called"])))
    return found


async def _set_sequences(values: list[tuple[int, bool]]) -> None:
    for name, (value, called) in zip(_SEQUENCES, values, strict=True):
        await pg.fetchval("SELECT setval($1::regclass, $2, $3)", name, value, called)


def _low(fleet: int) -> int:
    return fleet & ((1 << content_directory.ID_BITS) - 1)


async def stale_directory_after_flip(shards: Mapping[str, int]) -> list[str]:
    org, ns = _org("stale"), "ns-1"
    problems: list[str] = []
    entry = await _place(org, ns, shards["pooled-1"])
    if ns not in (await content_placement.served(org, [ns])).placed:
        problems.append("a namespace just placed was not served")
    # The flip, simulated: the shard's row and the directory row at the next generation,
    # with no generation bumped, so this process's cached row stays a generation behind.
    flipped = entry.generation + 1
    await pg.execute(
        "UPDATE loom.content_namespaces SET generation = $3 WHERE org = $1 AND namespace = $2",
        org,
        ns,
        flipped,
    )
    shard = await content_directory.client(shards["pooled-1"])
    await content_placement.insert(shard, [content_placement.placed_row(entry, generation=flipped)])
    got = (await content_placement.served(org, [ns])).placed.get(ns)
    if got is None or got.generation != flipped:
        problems.append(f"a read through a stale row answered {got} after the flip")
    # Two generations behind the shard: one re-read cannot catch up, so the read refuses.
    await content_placement.insert(
        shard, [content_placement.placed_row(entry, generation=flipped + 1)]
    )
    try:
        answer = await content_placement.served(org, [ns])
        problems.append(f"a read two generations behind answered {sorted(answer.placed)}")
    except Exception as e:  # noqa: BLE001 — anything but the 503 is a problem
        if getattr(e, "status_code", 0) != 503:
            problems.append(f"a read two generations behind failed with {type(e).__name__}")
    return problems


async def directory_read_fails(shards: Mapping[str, int]) -> list[str]:
    org, ns = _org("fails"), "ns-1"
    problems: list[str] = []
    await _place(org, ns, shards["pooled-1"])
    dsn = settings.pg_dsn
    address = urlsplit(dsn)
    proxy = FaultProxy(address.hostname or "127.0.0.1", address.port or 5432)
    await proxy.start()
    try:
        netloc = address.netloc.rpartition("@")[0] + f"@127.0.0.1:{proxy.port}"
        settings.pg_dsn = urlunsplit(address._replace(netloc=netloc))
        await pg.close_pool()
        content_directory.clear()
        proxy.match, proxy.mode = b"content_namespaces", "cut"
        try:
            answer = await content_placement.served(org, [ns])
            problems.append(f"a read whose directory read failed answered {sorted(answer.placed)}")
        except Exception as e:  # noqa: BLE001 — anything but the 503 is a problem
            if getattr(e, "status_code", 0) != 503:
                problems.append(f"a failed directory read raised {type(e).__name__}, not a 503")
        if proxy.cuts == 0:
            problems.append("setup: the proxy cut no directory read")
    finally:
        proxy.mode = "pass"
        settings.pg_dsn = dsn
        await pg.close_pool()
        await proxy.stop()
    return problems


async def _as_cell(cell: int, place: Callable[[], Awaitable[Entry]]) -> Entry:
    kept = settings.cell_number
    settings.cell_number = cell
    try:
        return await place()
    finally:
        settings.cell_number = kept


async def _reads_only_its_own(entry: Entry, other: Entry, shard: Any) -> list[str]:
    problems: list[str] = []
    got = (await content_placement.served(entry.org, [entry.namespace])).placed.get(entry.namespace)
    if got is None or (got.org_id, got.ns_id) != (entry.org_id, entry.ns_id):
        problems.append(f"{entry.org} resolved {got}")
    if await content_placement.rows(shard, entry.org_id, [other.ns_id]):
        problems.append(f"{entry.org}'s org id reads a row of {other.org}'s namespace id")
    return problems


async def two_cells_one_shard(shards: Mapping[str, int]) -> list[str]:
    ns = "ns-1"
    problems: list[str] = []
    before = await _sequences()
    # No shard named: `place` picks a pooled one, never the dedicated shard.
    a = await _as_cell(1, lambda: _place(_org("cell-a"), ns))
    await _set_sequences(before)
    b = await _as_cell(2, lambda: _place(_org("cell-b"), ns))
    if a.shard_ids() != b.shard_ids():
        problems.append("setup: the two orgs were placed on different shards")
    if shards["dedicated"] in (*a.shard_ids(), *b.shard_ids()):
        problems.append("a namespace was placed on another org's dedicated shard")
    if (_low(a.org_id), _low(a.ns_id)) != (_low(b.org_id), _low(b.ns_id)):
        problems.append("setup: the two cells drew different sequence values")
    if a.org_id == b.org_id or a.ns_id == b.ns_id:
        problems.append(f"two cells issued one id: {a.org_id}/{a.ns_id}, {b.org_id}/{b.ns_id}")
    shard = await content_directory.client(a.shard_ids()[0])
    problems += await _reads_only_its_own(a, b, shard)
    problems += await _reads_only_its_own(b, a, shard)
    return problems


async def rewound_sequence(shards: Mapping[str, int]) -> list[str]:
    ns = "ns-1"
    problems: list[str] = []
    shard = shards["pooled-2"]
    before = await _sequences()
    c = await _place(_org("rewound-c"), ns, shard)
    after = await _sequences()
    try:
        # Both sequences rewound: a new org draws the org id and the namespace id again.
        await _set_sequences(before)
        try:
            await _place(_org("rewound-d"), ns, shard)
            problems.append("a rewound sequence issued a held org id and namespace id again")
        except ShardRefused:
            pass
        # The namespace sequence alone: a new org with a fresh org id draws a held ns_id.
        await _set_sequences([after[0], before[1]])
        try:
            await _place(_org("rewound-e"), ns, shard)
            problems.append("a rewound sequence issued a held namespace id again")
        except ShardRefused:
            pass
    finally:
        await _set_sequences(after)
    for org in (_org("rewound-d"), _org("rewound-e")):
        if await pg.fetchval("SELECT count(*) FROM loom.content_namespaces WHERE org = $1", org):
            problems.append(f"a refused placement left {org}'s directory row")
    got = (await content_placement.served(c.org, [ns])).placed.get(ns)
    if got is None or (got.org_id, got.ns_id) != (c.org_id, c.ns_id):
        problems.append(f"{c.org} resolved {got}")
    return problems


# Case -> (the invariant it judges, its run).
CASES: Mapping[str, tuple[str, Callable[[Mapping[str, int]], Awaitable[list[str]]]]] = {
    "stale-directory-after-flip": ("I1", stale_directory_after_flip),
    "directory-read-fails": ("I1", directory_read_fails),
    "two-cells-one-shard": ("I3", two_cells_one_shard),
    "rewound-sequence": ("I3", rewound_sequence),
}


async def run(payload: Mapping[str, Any]) -> dict[str, Any]:
    """child.py's `directory`: the case `payload["case"]` on the shards
    `payload["shards"]` names (container name -> port)."""
    invariant, case = CASES[str(payload["case"])]
    try:
        shards = await _shards({str(k): int(v) for k, v in payload["shards"].items()})
        return {"invariant": invariant, "problems": await case(shards)}
    finally:
        await ch.disconnect_content_shard_clients()
        await pg.close_pool()
