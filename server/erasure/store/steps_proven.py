"""The shared proven-query records a user wrote (`server.live.domain.proven`): rows of
agent, user and session `-`, which no step that matches a user id finds, found by the
principal their actor names on the versions the live plane wrote (`PROVEN_QUERY_ACTOR`)
in ClickHouse's current rows and history, a tombstoned version too, and under the
Postgres authority in its heads and journal. The user saga's
`memory.proven_query_by_actor` purges them by key, and its census counts what is left of
them per table (`PROVEN_RESIDUE`, `PG_PROVEN_RESIDUE`): both from one read of both stores
(`proven_records`), so the census counts what the step purges.

A key another writer also wrote a version at (a revision, a pin, a delete), in either
store, is not the user's alone: the step leaves it, so no other writer's version is
deleted, and `memory_principals.scrub` rewrites the user's name on it as on any memory
another principal revised. Each store's history holds every version it has of a key, so
the two tell them together: ClickHouse's past the journal's horizon, the journal's before
its versions reach ClickHouse.

No sort key orders the rows by their actor: each ClickHouse statement reads the org's
rows of a table, which the `actor_subject_bloom` index narrows to the granules holding
the user. The Postgres statements run once per user erasure over the org's shared rows,
after one read of the values of the org's memory writers that a fold under "C" can leave a
capital in (`pg_spellings.wide_values`), which scans every identity's rows.
"""

from __future__ import annotations

import contextlib
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.core import pg
from server.core.ch import decision_reads, sequential_reads
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.erasure.store import pg_spellings
from server.erasure.store.mutations import count_deadline
from server.erasure.store.predicates import (
    PROVEN_QUERY_ACTOR,
    pg_names_user,
    pg_proven_query_actor,
)
from server.memory.domain.trust import ACTOR_SUBJECT

PROVEN_TABLES: Final = ("loom.memory", "loom.memory_versions")
# The census keys of the records left, one per table, and the step that purges them.
PROVEN_PREFIX: Final = "proven_query:"
PROVEN_RESIDUE: Final = tuple(f"{PROVEN_PREFIX}{t}" for t in PROVEN_TABLES)
PROVEN_STEP: Final = "memory.proven_query_by_actor"

# A record by its (namespace, memory_key).
Key = tuple[str, str]

# The user's versions in each table, counted by key.
_ROWS: Final = {
    t: f"SELECT namespace, memory_key, count() AS n FROM {t}"
    f" WHERE org = {{org:String}} AND {PROVEN_QUERY_ACTOR} GROUP BY namespace, memory_key"
    for t in PROVEN_TABLES
}
# Of the keys bound, those whose history holds a version another writer wrote.
_SHARED: Final = (
    "SELECT DISTINCT namespace, memory_key FROM loom.memory_versions"
    " WHERE org = {org:String} AND agent = '-' AND user_id = '-' AND session_id = '-'"
    " AND (namespace, memory_key) IN {keys:Array(Tuple(String, String))}"
    f" AND {ACTOR_SUBJECT} NOT IN {{spellings:Array(String)}}"
)
# The user's versions in the authority's heads and journal, counted by key, each table
# named `pg:<table>` as its census key is, the user's storable spellings bound as `$2`.
_PG_ROWS: Final = {
    f"pg:{t}": f"SELECT namespace, memory_key, count(*) AS n FROM {t}"
    f" WHERE org = $1 AND {pred} GROUP BY namespace, memory_key"
    for t, pred in (
        ("loom.memory_current", pg_proven_query_actor("row", "row->>'actor'", "$2")),
        ("loom.memory_journal", pg_proven_query_actor("(payload->'row')", "actor", "$2")),
    )
}
PG_PROVEN_RESIDUE: Final = tuple(f"{PROVEN_PREFIX}{t}" for t in _PG_ROWS)
# Of the keys bound as `$3` (namespaces) and `$4` (keys), those whose journal holds a
# version another writer wrote.
_PG_SHARED: Final = (
    "SELECT DISTINCT namespace, memory_key FROM loom.memory_journal"
    " WHERE org = $1 AND user_id = '-' AND agent = '-' AND session_id = '-'"
    " AND (namespace, memory_key) IN (SELECT * FROM unnest($3::text[], $4::text[]))"
    f" AND NOT ({pg_names_user('actor', '$2')})"
)


@dataclass(frozen=True, slots=True)
class ProvenRecords:
    """The versions of the records a user wrote, counted by key per table (an authority
    table as `pg:<table>`), and the keys among them another writer also wrote a version
    at, in either store, which the step leaves."""

    rows: Mapping[str, Mapping[Key, int]]
    shared: frozenset[Key]

    def own(self) -> set[Key]:
        """The keys the step purges: the user's records no other writer shares."""
        return set().union(*self.rows.values()) - self.shared

    def residue(self) -> dict[str, int]:
        """The versions at those keys in each table, by census key (`PROVEN_RESIDUE`,
        `PG_PROVEN_RESIDUE`)."""
        return {
            f"{PROVEN_PREFIX}{table}": sum(n for k, n in by_key.items() if k not in self.shared)
            for table, by_key in self.rows.items()
        }


async def proven_records(
    org: str, spellings: Sequence[str], *, ch: _CHClient | None = None
) -> ProvenRecords:
    """The records the user (`spellings`, lower-cased) wrote, as the step purges them and
    the census counts them: their versions in ClickHouse (`proven_query_rows`) and, under
    the Postgres authority, in its heads and journal, read on a session of their own with
    no statement timeout by the spellings widened by the writers' values (`pg_spellings`);
    then the keys either store shows another writer at, each key asked of ClickHouse only
    when the journal did not answer it (`shared_keys`). Postgres holds no row of an org or
    of a user it cannot store a name of."""
    rows = await proven_query_rows(org, spellings, ch=ch)
    keys: set[Key] = set().union(*rows.values())
    shared: set[Key] = set()
    names = [s for s in spellings if not pg.unstorable(s)]
    if pg.enabled() and names and not pg.unstorable(org):
        async with pg.dedicated(session_class="long") as conn:
            # Postgres's statements match a writer folded under "C" (`pg_spellings`).
            wide = await pg_spellings.wide_values(conn, org, pg_spellings.MEMORY_WRITERS)
            names = pg_spellings.widened(names, wide)
            for table, sql in _PG_ROWS.items():
                rows[table] = _counted(await conn.fetch(sql, org, names))
                keys.update(rows[table])
            shared = await _pg_shared(conn, org, names, keys)
    shared |= await shared_keys(org, spellings, keys - shared, ch=ch)
    return ProvenRecords(rows, frozenset(shared))


async def proven_query_rows(
    org: str, spellings: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, dict[Key, int]]:
    """The versions of the records the user (`spellings`, lower-cased) wrote, counted by
    key, in each table of `PROVEN_TABLES` (`_read`): sequential consistency finds a
    record written just before the erasure."""
    out: dict[str, dict[Key, int]] = {t: {} for t in PROVEN_TABLES}
    if not spellings:
        return out
    client = ch or _default_client()
    params = {"org": org, "spellings": list(spellings)}
    with _read():
        for table, sql in _ROWS.items():
            out[table] = _counted(await client.query_all(sql, params))
    return out


async def shared_keys(
    org: str, spellings: Sequence[str], keys: Collection[Key], *, ch: _CHClient | None = None
) -> set[Key]:
    """Of `keys`, those whose history holds a version a writer other than the user wrote,
    read as `proven_query_rows` reads, the keys bound a slice at a time."""
    if not keys or not spellings:
        return set()
    client = ch or _default_client()
    params = {"org": org, "spellings": list(spellings), "keys": sorted(keys)}
    with _read():
        rows = await query_all_sliced(client, _SHARED, params, "keys")
    return {(str(r["namespace"]), str(r["memory_key"])) for r in rows}


async def _pg_shared(conn: Any, org: str, names: list[str], keys: Collection[Key]) -> set[Key]:
    """Of `keys`, those whose journal holds a version a writer other than the user
    (`names`, the storable spellings) wrote; a key Postgres cannot store holds none."""
    bound = sorted(k for k in keys if not any(map(pg.unstorable, k)))
    if not bound:
        return set()
    rows = await conn.fetch(_PG_SHARED, org, names, [ns for ns, _ in bound], [k for _, k in bound])
    return {(str(r["namespace"]), str(r["memory_key"])) for r in rows}


def _counted(rows: Iterable[Mapping[str, Any]]) -> dict[Key, int]:
    """Each row's (namespace, memory_key) and its count `n`."""
    return {(str(r["namespace"]), str(r["memory_key"])): int(r["n"]) for r in rows}


@contextlib.contextmanager
def _read() -> Iterator[None]:
    """How every ClickHouse read runs: decision statements whose answer decides what an
    erasure removes, with sequential consistency, under a user-scope count's deadline."""
    with sequential_reads(), decision_reads(), count_deadline("user_id"):
        yield
