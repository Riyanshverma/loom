"""A user erasure's rewrite of the user as the verifier of memories of any writer, and the
machinery it shares with the rewrite of the user as lock holder and writer
(`test_erasure_principal_scrub.py`): the ClickHouse rows and history
(`memory_principals.scrub`), the Postgres authority's heads and journal rows
(`pg_memory_principals.scrub`), their census keys, their place in the saga, the
pre-copy's removal and the repair of an erasure an older build completed."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import authority_copy, pg
from server.erasure.app import saga_steps
from server.erasure.domain.scopes import MEMORY_ACTS, MEMORY_PRINCIPALS
from server.erasure.store import census as erasure_census
from server.erasure.store import memory_names, steps_memory, steps_pg
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store.predicates import memory_act, resolver_pattern
from server.memory.domain.pg_followers import fence_deliveries_sql
from server.settings import settings
from tests.unit._pg_counts import counting
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.test_erasure_repo import StubCH

SPELLINGS = ["bo", "bo@loom.test"]
CUT = datetime(2026, 3, 1)


def _row(table: str, key: str, verified_by: str, *, org: str = "o", at: str = "2026-02-01") -> str:
    return (
        f"INSERT INTO {table} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, version, verified_by, verified_at, verified_sha256) VALUES "
        f"('{org}', 'team', 'planner', '-', '-', '{key}', 'semantic', 'v', 1, '{verified_by}', "
        f"'{at} 00:00:00', 'sha-{key}')"
    )


def _tables(tmp_path: Any) -> KeptCH:
    """The memory tables, and the token list the writer's memories are judged by."""
    return KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"), ddl("service_accounts"))


def _kept(tmp_path: Any) -> KeptCH:
    kept = _tables(tmp_path)
    rows = [
        ("k1", "human:Bo@Loom.test"),
        ("k2", "process:bo@loom.test"),
        ("k3", "human:user:bo"),
        ("k4", "human:ana@loom.test"),
        ("k5", ""),
        ("k6", "human:bob@loom.test"),
    ]
    for table in steps_memory.PRINCIPAL_TABLES:
        kept.create(
            *(_row(table, key, by) for key, by in rows),
            _row(table, "k1", "human:bo@loom.test", org="o2"),
        )
    return kept


async def _attestations(kept: KeptCH, table: str) -> list[tuple[str, str, str, str, str]]:
    rows = await kept.query_all(
        "SELECT org, memory_key, verified_by, toString(verified_at) AS at, verified_sha256 "
        f"FROM {table} ORDER BY org, memory_key"
    )
    return [
        (r["org"], r["memory_key"], r["verified_by"], r["at"], r["verified_sha256"]) for r in rows
    ]


async def _count(kept: KeptCH, **kw: Any) -> dict[str, int]:
    """The census counts of the user as verifier, per table; every other principal count 0."""
    counts = await steps_memory.count_principals("o", SPELLINGS, ch=kept, **kw)  # type: ignore[arg-type]
    verifiers = {k.removeprefix("verified_by:"): n for k, n in counts.items() if "verified_by" in k}
    assert {k: n for k, n in counts.items() if "verified_by" not in k} == dict.fromkeys(
        set(counts) - {f"verified_by:{t}" for t in verifiers}, 0
    )
    return verifiers


async def _no_proven(*_: Any, **__: Any) -> dict[str, int]:
    """The user wrote no shared proven-query record (`census._proven_residue`)."""
    return {}


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_scrub_writes_erased_for_the_user_as_verifier_on_every_version(
    tmp_path: Any,
) -> None:
    """Fails when an attestation of the user under any spelling or kind of principal keeps
    the name on the row or in its history, when it loses its kind, time or hash, when the
    rewrite reaches another person, another org or a longer name, or when a rerun issues a
    mutation."""
    kept = _kept(tmp_path)
    assert await _count(kept) == dict.fromkeys(steps_memory.PRINCIPAL_TABLES, 3)
    assert await steps_memory.scrub_principals_by_user("o", SPELLINGS, ch=kept) == 6  # type: ignore[arg-type]
    at = "2026-02-01 00:00:00"
    for table in steps_memory.PRINCIPAL_TABLES:
        assert await _attestations(kept, table) == [
            ("o", "k1", "human:<erased>", at, "sha-k1"),
            ("o", "k2", "process:<erased>", at, "sha-k2"),
            ("o", "k3", "human:<erased>", at, "sha-k3"),
            ("o", "k4", "human:ana@loom.test", at, "sha-k4"),
            ("o", "k5", "", at, "sha-k5"),
            ("o", "k6", "human:bob@loom.test", at, "sha-k6"),
            ("o2", "k1", "human:bo@loom.test", at, "sha-k1"),
        ]
    assert await _count(kept) == dict.fromkeys(steps_memory.PRINCIPAL_TABLES, 0)
    assert await steps_memory.scrub_principals_by_user("o", SPELLINGS, ch=kept) == 0  # type: ignore[arg-type]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_bounded_scrub_rewrites_only_attestations_made_before_the_census(
    tmp_path: Any,
) -> None:
    """Fails when the repair of an erasure an older build completed rewrites an attestation
    the user made after its census, or counts one."""
    kept = _tables(tmp_path)
    for table in steps_memory.PRINCIPAL_TABLES:
        kept.create(
            _row(table, "early", "human:bo@loom.test"),
            _row(table, "late", "human:bo@loom.test", at="2026-04-01"),
        )
    assert await _count(kept) == dict.fromkeys(steps_memory.PRINCIPAL_TABLES, 2)
    assert await _count(kept, before=CUT) == dict.fromkeys(steps_memory.PRINCIPAL_TABLES, 1)
    assert await steps_memory.scrub_principals_by_user("o", SPELLINGS, before=CUT, ch=kept) == 2  # type: ignore[arg-type]
    assert await _count(kept, before=CUT) == dict.fromkeys(steps_memory.PRINCIPAL_TABLES, 0)
    for table in steps_memory.PRINCIPAL_TABLES:
        assert [(k, by) for _, k, by, _, _ in await _attestations(kept, table)] == [
            ("early", "human:<erased>"),
            ("late", "human:bo@loom.test"),
        ]


async def test_the_scrub_binds_the_spellings_and_never_formats_them() -> None:
    """Fails when a spelling is formatted into the statement, when the spellings are bound
    in another order (a rerun's mutation tag would differ), or when a table is read with
    FINAL, which leaves the history's older versions naming the user."""
    ch = StubCH()
    ch.query_one_returns += [{"n": 2}, {"n": 3}]
    assert await steps_memory.scrub_principals_by_user("o", ["bo@x", "bo", "bo"], ch=ch) == 5  # type: ignore[arg-type]
    counts = [" ".join(sql.split()) for sql, _ in ch.query_one_calls]
    assert [c.split()[5] for c in counts] == list(steps_memory.PRINCIPAL_TABLES)
    assert not any("FINAL" in c for c in counts)
    mutations = [(sql, params) for sql, params in ch.execute_calls if "ALTER TABLE" in sql]
    assert [sql.split()[2] for sql, _ in mutations] == list(steps_memory.PRINCIPAL_TABLES)
    for sql, params in mutations:
        assert "verified_by = if(" in sql and memory_act("verified_by") in sql
        assert "bo@x" not in sql
        assert (params["org"], params["spellings"]) == ("o", ["bo", "bo@x"])
    # The memories the writer and the resolver are found by are read once, from the
    # history, by the same bound spellings, after the tokens the user made.
    [(tokens, by), (read, params)] = ch.read_calls
    assert "FROM loom.service_accounts FINAL" in tokens and by["spellings"] == ["bo", "bo@x"]
    assert "FROM loom.memory_versions" in read and "argMin(actor, version)" in read
    assert "bo@x" not in read and params["spellings"] == ["bo", "bo@x"]
    assert params["resolver"] == resolver_pattern(["bo", "bo@x"]) and params["tokens"] == []


def test_the_census_counts_the_principal_keys_in_a_user_scope_and_reopens_their_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a user census leaves out the memories naming the user as their verifier,
    lock holder or writer, when a namespace census counts them (its memories go whole), or when
    a resumed saga whose census found one does not run the step that rewrites it."""
    keys = list(erasure_census.PRINCIPAL_RESIDUE)
    assert {k.split(":", 1)[0] for k in keys} == set(MEMORY_PRINCIPALS)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert set(keys) <= set(erasure_census.census_tables("user_id"))
    assert erasure_census.step_owners("user_id")["memory_principals.scrub"] == tuple(keys)
    assert not set(keys) & set(erasure_census.census_tables("namespace"))
    assert "memory_principals.scrub" not in erasure_census.step_owners("namespace")
    for hot in MEMORY_PRINCIPALS:
        reopened = erasure_census.steps_to_reopen({f"{hot}:loom.memory_versions": 1}, "user_id")
        assert reopened == {"memory_principals.scrub"}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    pg_keys = list(steps_pg.PG_PRINCIPAL_CENSUS)
    assert erasure_census.step_owners("user_id")["pg_memory_principals.scrub"] == tuple(pg_keys)
    assert not set(pg_keys) & set(steps_pg.pg_census("namespace"))
    hot_pg = {"verified_by:pg:loom.memory_journal": 2}
    assert erasure_census.steps_to_reopen(hot_pg, "user_id") == {"pg_memory_principals.scrub"}


async def test_a_user_census_reads_the_memories_naming_the_user_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a user's census or evidence census reads the memories naming the user
    (`memory_names`) more than once, or counts ClickHouse, Postgres or a pre-copy on other
    memories than those it read; or when ClickHouse's count, given them, reads them again."""
    named = memory_names.Named(writes=[("team", "m1")], own=[("team", "m2")])
    reads: list[Any] = []
    given: dict[str, list[Any]] = {"clickhouse": [], "postgres": [], "pre_copy": []}

    async def named_memories(org: str, spellings: Sequence[str], **kw: Any) -> memory_names.Named:
        reads.append((org, list(spellings), kw))
        return named

    def counted(store: str) -> Any:
        async def count(*_: Any, **kw: Any) -> dict[str, int]:
            given[store].append(kw["named"])
            return {}

        return count

    async def pre_copy(*args: Any, **_: Any) -> dict[str, int]:
        given["pre_copy"].append(args[-1])
        return {}

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(memory_names, "named_memories", named_memories)
    monkeypatch.setattr(erasure_census, "table_residue", counted("clickhouse"))
    monkeypatch.setattr(erasure_census, "pg_residue", counted("postgres"))
    monkeypatch.setattr(erasure_census, "_pre_copy_residue", pre_copy)
    monkeypatch.setattr(erasure_census, "_proven_residue", _no_proven)
    ch: Any = object()
    await erasure_census.residue_census("o", "user_id", "bo", ch=ch, spellings=SPELLINGS)
    evidence = await erasure_census.evidence_census(
        "o", "user_id", "bo", ch=ch, spellings=SPELLINGS
    )
    assert evidence == ({}, {})
    assert reads == [("o", SPELLINGS, {"ch": ch})] * 2
    assert given == dict.fromkeys(given, [named, named])

    # Given them, ClickHouse's count binds those memories and reads no history.
    stub = StubCH()
    counts = await steps_memory.count_principals("o", SPELLINGS, named=named, ch=stub)  # type: ignore[arg-type]
    assert set(counts) == set(erasure_census.PRINCIPAL_RESIDUE) and not stub.read_calls
    by_memory = [sql for sql, _ in stub.query_one_calls if sql.startswith("SELECT count() AS n")]
    assert len(by_memory) == len(steps_memory.PRINCIPAL_TABLES)  # the one writer's memory
    assert reads == [("o", SPELLINGS, {"ch": ch})] * 2


async def test_an_evidence_census_whose_read_of_the_memories_fails_keeps_what_it_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a user's evidence census raises, or answers a count of the writer or the
    resolver, or reads Postgres or a pre-copy, when its read of the memories naming the user
    fails on an unreachable Postgres authority: ClickHouse's other counts stand, and the
    error is filed under Postgres."""
    down = ConnectionError("the authority is unreachable")
    asked: list[Any] = []

    async def named_memories(*_: Any, **__: Any) -> memory_names.Named:
        raise down

    async def table_residue(*_: Any, **kw: Any) -> dict[str, int]:
        asked.append(kw["named"])
        return {"loom.memory": 2, **dict.fromkeys(erasure_census.PRINCIPAL_RESIDUE, 0)}

    async def unread(*_: Any, **__: Any) -> dict[str, int]:
        raise AssertionError("read without the memories naming the user")

    monkeypatch.setattr(memory_names, "named_memories", named_memories)
    monkeypatch.setattr(erasure_census, "table_residue", table_residue)
    monkeypatch.setattr(erasure_census, "pg_residue", unread)
    monkeypatch.setattr(erasure_census, "_pre_copy_residue", unread)
    monkeypatch.setattr(erasure_census, "_proven_residue", _no_proven)
    out, errors = await erasure_census.evidence_census(
        "o",
        "user_id",
        "bo",
        ch=object(),
        spellings=SPELLINGS,  # type: ignore[arg-type]
    )
    assert errors == {"postgres": down} and asked == [memory_names.Named()]
    acts = {f"{c}:{t}" for c in MEMORY_ACTS for t in steps_memory.PRINCIPAL_TABLES}
    assert out == {"loom.memory": 2, **dict.fromkeys(acts, 0)}


async def test_the_postgres_census_counts_each_row_naming_the_user_as_a_principal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a user's Postgres census leaves out the heads or journal rows of any writer
    that name the user as a principal: their verifier, lock holder, resolver, or the writer
    of a memory other than their own, which it counts by the memories `memory_names` reads
    (none here)."""
    conn = counting(monkeypatch)
    out = await steps_pg._residue_no_user_id_finds(
        conn, "o", SPELLINGS, [], spellings=SPELLINGS, named=memory_names.Named()
    )
    assert {k: out[k] for k in steps_pg.PG_PRINCIPAL_CENSUS} == dict.fromkeys(
        steps_pg.PG_PRINCIPAL_CENSUS, 1
    )
    counted = [(sql, args) for sql, args in conn.asked if "FILTER (WHERE" in sql]
    assert [_counted_table(sql) for sql, _ in counted] == list(steps_pg._PG_MEMORY_ROWS)
    for sql, _ in counted:
        assert all(f"AS n_{c}" in sql for c in MEMORY_PRINCIPALS)
        assert "unnest($4::text[], $5::uuid[])" in sql and "unnest($6::text[], $7::uuid[])" in sql
    assert "(payload->'row')->>'locked_by'" in counted[1][0]
    named = ("o", SPELLINGS, resolver_pattern(SPELLINGS), [], [], [], [])
    assert all(args == named for _, args in counted)


def _counted_table(sql: str) -> str:
    """The table a count of `steps_pg._count_principals` reads."""
    return next(t for t in steps_pg._PG_MEMORY_ROWS if f"FROM {t} WHERE org = $1" in sql)


Key = tuple[str, str, str, str, str]
Commit = tuple[str, int]


def _key(memory_key: str) -> Key:
    return ("team", "planner", "-", "-", memory_key)


class _ScrubConn:
    """A dedicated connection that records each statement and answers as an org would whose
    heads `heads` (keys, in key order) name the user, whose journal scan finds the commits
    `found`, and whose first read of the journal past the generations finds `since`, of
    commits made after the scan; each namespace's generation moves on at each read. Each
    commit's delivery answers a lease of its seq in seconds, and one more delivery is held by
    nobody. `fenced` is the latest fence of the org's deliveries, in seconds from now. The
    read of the names longer in bytes than in characters (`pg_spellings.wide_values`)
    answers `wide`, and is kept apart from the statements (`wide_reads`)."""

    def __init__(
        self,
        heads: Sequence[Key] = (),
        found: Sequence[Commit] = (),
        since: Sequence[Commit] = (),
        fenced: float | None = None,
        wide: Sequence[str] = (),
    ) -> None:
        self.heads = list(heads)
        self.found = list(found)
        self.since = list(since)
        self.fenced = fenced
        self.wide = list(wide)
        self.wide_reads: list[tuple[str, tuple[Any, ...]]] = []
        self.generation = 6
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    def _record(self, sql: str, args: tuple[Any, ...]) -> str:
        flat = " ".join(sql.split())
        self.statements.append((flat, args))
        return flat

    async def execute(self, sql: str, *args: Any) -> str:
        flat = self._record(sql, args)
        # A journal rewrite binds its commits' seqs last.
        return f"UPDATE {len(args[-1])}" if flat.startswith("UPDATE loom.memory_journal") else ""

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self._record(sql, args)
        return self.fenced

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if "octet_length(v)" in sql:
            self.wide_reads.append((sql, args))
            return [{"v": v} for v in self.wide]
        flat = self._record(sql, args)
        if sql == steps_pg._ORG_GENERATIONS:
            self.generation += 1
            return [{"scope": "team", "generation": self.generation}]
        if "FROM loom.memory_current" in flat:
            # The page size is bound as `$n`, the last head's key after it.
            n = int(flat.split("LIMIT $")[1].split()[0])
            after = tuple(args[n:])
            page = [k for k in self.heads if k > after][: args[n - 1]]
            return [dict(zip(steps_pg._HEAD_KEY, k, strict=True)) for k in page]
        if "CROSS JOIN LATERAL" in flat:
            rows, self.since = self.since, []
        elif "loom.memory_deliveries" in flat:
            return [{"left_s": float(seq)} for seq in args[2]] + [{"left_s": None}]
        else:
            rows = self.found
        return [{"namespace": ns, "seq": seq} for ns, seq in rows]

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        self.statements.append(("BEGIN", ()))
        yield
        self.statements.append(("COMMIT", ()))


SAGA = "00000000-0000-0000-0000-0000000000e1"


def _scrubbing(
    monkeypatch: pytest.MonkeyPatch, conn: _ScrubConn, *, stop: bool = False
) -> list[list[float]]:
    """Every `pg.dedicated` yields `conn` under the Postgres authority; the leases each
    wait covered, in order, the wait recorded among the statements. With `stop`, the first
    wait raises, as in a process that stopped there."""
    waited: list[list[float]] = []

    @contextlib.asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[_ScrubConn]:
        yield conn

    async def wait_out(leases: list[float]) -> None:
        waited.append(leases)
        conn.statements.append(("WAIT", ()))
        if stop:
            raise asyncio.CancelledError  # the process shutting down

    async def named(*_: Any, **__: Any) -> memory_names.Named:
        return NAMED

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(pg, "wait_out", wait_out)
    monkeypatch.setattr(memory_names, "named_memories", named)
    return waited


# The memories `memory_names` reads for the scrub: one the user wrote of another's.
NAMED = memory_names.Named([("team", "00000000-0000-0000-0000-0000000000a1")], [])


def _args(names: list[str]) -> tuple[Any, ...]:
    """The arguments of the scrub's statements naming the user (`steps_pg._named_args`)."""
    written = (["team"], ["00000000-0000-0000-0000-0000000000a1"])
    return ("o", names, resolver_pattern(names), *written, [], [])


async def test_the_postgres_scrub_locks_as_a_commit_rewrites_and_waits_out_the_publishers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rewrite scans the journal under the heads' lock, which commits on
    those keys wait for; when it takes its locks out of a commit's order (heads by key, then
    deliveries by seq, then markers and late journal rows); when it leaves a delivery
    unfenced, whose holder could renew it and send the row as it was after the wait; when it
    misses a journal row committed after its scan by a commit that read a head before its
    lock; when it leaves the heads or the journal; when it formats a spelling; when it marks
    the step outside its transaction (a Postgres restore's replay would run it again over
    attestations made since); or when it returns before the publishers of the rows as they
    were have stopped: the ClickHouse rewrite after it would miss their copy."""
    conn = _ScrubConn(heads=[_key("k1"), _key("k2")], found=[("team", 7)], since=[("team", 8)])
    waited = _scrubbing(monkeypatch, conn)
    with (
        erasure_mutations.saga_scope(SAGA),
        erasure_mutations.step_scope("pg_memory_principals.scrub"),
    ):
        assert await steps_pg.scrub_pg_principals("o", ["bo@x", "bo", "b\x00"]) == 4
    sql = [s for s, _ in conn.statements]
    bound = [a for _, a in conn.statements]
    # The org's fences, then the generations and the journal, read under no lock and in no
    # transaction.
    assert "max(d.fenced_until)" in sql[0] and bound[0] == ("o",)
    assert sql[1] == steps_pg._ORG_GENERATIONS and bound[1] == ("o",)
    assert sql[2].split()[4] == "loom.memory_journal"
    assert sql[3] == "BEGIN" and sql[-2:] == ["COMMIT", "WAIT"]
    assert not any("FOR UPDATE" in s for s in sql[:3])
    # The heads, locked by key and rewritten in one statement, up to a page of them, each
    # rewritten principal merged into the row.
    args = _args(["bo", "bo@x"])
    assert sql[4].startswith("WITH locked AS (SELECT org, namespace, agent, user_id")
    assert f"{steps_pg._KEY_ORDER} LIMIT $8 FOR UPDATE), done AS (UPDATE" in sql[4]
    assert "SET row = (row) || jsonb_strip_nulls(jsonb_build_object('verified_by'" in sql[4]
    assert bound[4] == (*args, settings.pg_erasure_page_rows)
    # Under that lock, the journal rows numbered past the generations read before the scan,
    # by seq, after the generations it moves the next read past.
    assert sql[5] == steps_pg._ORG_GENERATIONS
    assert "AND namespace = m.scope AND seq > m.since" in sql[6]
    assert "unnest($8::text[], $9::bigint[])" in sql[6]
    assert bound[6] == (*args, ["team"], [7])
    named = [s for s in sql if "= ANY($2::text[])" in s]
    assert named == [sql[2], sql[4], sql[6], sql[10]]
    assert bound[2] == args
    # Then their commits' deliveries, locked by seq and fenced as a redaction fences them:
    # a lane that claimed one before the rewrite cannot renew it under its old token. Then
    # the commits' markers and late rows, by seq.
    fence = fence_deliveries_sql(steps_pg._of_commits("d."), lease_left=pg.LEASE_LEFT_S)
    assert sql[7] == " ".join(fence.split())
    assert "SET lease_token = d.lease_token + 1, held = false" in sql[7]
    assert "FROM loom.memory_unconfirmed u" in sql[8]
    assert "r.delivered_at IS NOT NULL" in sql[9]
    assert bound[7] == bound[8] == bound[9] == ("o", ["team", "team"], [7, 8])
    # Then the commits' journal rows, matched by commit alone, the kind of principal kept:
    # each rewritten principal merged into the row, a NULL one left out.
    assert sql[10].split()[1] == "loom.memory_journal"
    merged = "payload = jsonb_set(payload, '{row}', (payload->'row') || jsonb_strip_nulls("
    assert merged in sql[10] and sql[10].endswith("unnest($8::text[], $9::bigint[]))")
    assert bound[10] == (*args, ["team", "team"], [7, 8])
    assert all("THEN 'process:<erased>' ELSE 'human:<erased>'" in s for s in [sql[4], sql[10]])
    # The step marked in the rewrite's transaction.
    assert sql[11].startswith("UPDATE loom.erasure_ledger SET pg_steps")
    assert bound[11][2] == "pg_memory_principals.scrub" and sql[12] == "COMMIT"
    assert not any("bo@x" in s for s in sql)
    assert waited == [[7.0, 8.0]]

    # Bounded to a census: an act's time, bound after the memories, and the page size and
    # generations after it; the writer's and the resolver's are their memories'
    # (`memory_names`).
    conn = _ScrubConn(heads=[_key("k1")], found=[("team", 7)])
    _scrubbing(monkeypatch, conn)
    await steps_pg.scrub_pg_principals("o", ["bo"], before=CUT)
    reads = [(s, a) for s, a in conn.statements if "= ANY($2::text[])" in s]
    assert len(reads) == 4
    assert all("->>'verified_at')::timestamp < $8" in s for s, _ in reads)
    assert not any("'updated_at')::timestamp" in s for s, _ in reads)
    assert all(a[:8] == (*_args(["bo"]), CUT) for _, a in reads)
    assert "LIMIT $9 FOR UPDATE" in reads[1][0]
    assert "unnest($9::text[], $10::bigint[])" in reads[2][0]
    assert "unnest($9::text[], $10::bigint[])" in reads[-1][0]

    # A user who verified nothing: the reads, which lock no row, and the mark.
    conn = _ScrubConn()
    waited = _scrubbing(monkeypatch, conn)
    with (
        erasure_mutations.saga_scope(SAGA),
        erasure_mutations.step_scope("pg_memory_principals.scrub"),
    ):
        assert await steps_pg.scrub_pg_principals("o", ["bo"]) == 0
    sql = [s for s, _ in conn.statements]
    assert len(sql) == 10 and sql[3] == "BEGIN" and sql[8:] == ["COMMIT", "WAIT"]
    assert sql[7].startswith("UPDATE loom.erasure_ledger SET pg_steps")
    assert not any("FOR UPDATE OF" in s or "lease_token" in s for s in sql)
    assert waited == [[]]

    # Without the Postgres authority, or with no name Postgres can store: nothing.
    conn.statements.clear()
    assert await steps_pg.scrub_pg_principals("o", ["b\x00"]) == 0
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert await steps_pg.scrub_pg_principals("o", ["bo"]) == 0
    assert conn.statements == []


def _pages(statements: Sequence[tuple[str, tuple[Any, ...]]]) -> list[list[tuple[str, Any]]]:
    """The statements of each transaction, in order."""
    pages: list[list[tuple[str, Any]]] = []
    inside = False
    for sql, args in statements:
        if sql in ("BEGIN", "COMMIT"):
            inside = sql == "BEGIN"
            pages += [[]] if inside else []
        elif inside:
            pages[-1].append((sql, args))
    return pages


async def test_the_postgres_scrub_binds_the_spellings_widened_by_one_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rewrite binds the user's spellings alone: in a database of the C
    locale a head `human:JOSÉ@x.io` checked keeps the name for `josé@x.io`, which
    ClickHouse-only's lowerUTF8 rewrites. One read of the memories' names longer in bytes
    than in characters serves the read of the memories naming the user and every page; the
    pattern of a marker stays of the spellings as given (`pg_spellings`)."""
    wide = ["human:JOSÈ@x.io", "human:JOSÉ@x.io"]
    conn = _ScrubConn(heads=[_key("k1")], wide=wide)
    _scrubbing(monkeypatch, conn)
    given: list[Any] = []

    async def named(*_: Any, **kw: Any) -> memory_names.Named:
        given.append(kw["wide"])
        return NAMED

    monkeypatch.setattr(memory_names, "named_memories", named)
    assert await steps_pg.scrub_pg_principals("o", ["josé@x.io"]) == 1
    [(read, read_args)] = conn.wide_reads
    assert read_args == ("o",) and "payload->'row'->>'verified_by'" in read
    assert given == [wide]
    bound = [a for s, a in conn.statements if "= ANY($2::text[])" in s]
    assert len(bound) == 3  # the scan, the heads' page and its read of the journal
    for args in bound:
        assert args[1:3] == (["josÉ@x.io", "josé@x.io"], resolver_pattern(["josé@x.io"]))


async def test_the_postgres_scrub_runs_in_pages_each_committed_and_waited_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a page locks more than `pg_erasure_page_rows` heads or rewrites more
    commits than that, which commits of those heads wait for; when a page locks a head an
    earlier page rewrote, or skips one; when a commit is rewritten twice or left, the one a
    page's read under its heads' lock found among them; when a page's read of the journal
    is bound to a generation other than the one read before the last read, which misses a
    row committed between two pages or reads the journal again from the scan; when a page
    waits for another page's publishers, or none, before the next begins; or when a page
    other than the last marks the step: a Postgres restore to a point between two pages
    would leave the rest unrewritten."""
    monkeypatch.setattr(settings, "pg_erasure_page_rows", 2)
    heads = [_key(k) for k in ("k1", "k2", "k3", "k4")]
    found = [("team", 3), ("team", 5), ("ops", 4), ("team", 7)]
    conn = _ScrubConn(heads=heads, found=found, since=[("team", 9), ("team", 5)])
    waited = _scrubbing(monkeypatch, conn)
    with (
        erasure_mutations.saga_scope(SAGA),
        erasure_mutations.step_scope("pg_memory_principals.scrub"),
    ):
        assert await steps_pg.scrub_pg_principals("o", ["bo"]) == 4 + 5
    sql = [s for s, _ in conn.statements]
    assert sql.count("BEGIN") == 3
    # Each page commits, then waits out the leases its fence read, before the next begins.
    assert [s for s in sql if s in ("BEGIN", "COMMIT", "WAIT")] == ["BEGIN", "COMMIT", "WAIT"] * 3
    assert waited == [[4.0, 3.0], [5.0, 7.0], [9.0]]
    pages = _pages(conn.statements)
    locked = [[a for s, a in page if "FROM loom.memory_current" in s] for page in pages]
    # Two heads a page from the first; the next page from the key of the last one locked;
    # the third finds none left.
    args = _args(["bo"])
    assert locked == [[(*args, 2)], [(*args, 2, *_key("k2"))], [(*args, 2, *_key("k4"))]]
    assert "AND (namespace, agent, user_id, session_id, memory_key) > ($9, $10, $11, $12, $13)" in (
        next(s for s, a in pages[1] if "FROM loom.memory_current" in s)
    )
    # Each page's read of the journal is bound to the generation read before the last read.
    since = [a[len(args) :] for page in pages for s, a in page if "CROSS JOIN LATERAL" in s]
    assert since == [(["team"], [7]), (["team"], [8]), (["team"], [9])]
    # Two commits a page, each once, by (namespace, seq), the one the first read found too.
    fenced = [a[1:] for page in pages for s, a in page if "SET lease_token" in s]
    assert fenced == [(["ops", "team"], [4, 3]), (["team", "team"], [5, 7]), (["team"], [9])]
    marks = [[s for s, _ in page if "SET pg_steps" in s] for page in pages]
    assert [len(m) for m in marks] == [0, 0, 1]
    assert pages[2][-1][0].startswith("UPDATE loom.erasure_ledger SET pg_steps")


async def test_a_rerun_after_an_earlier_run_stopped_between_pages_waits_out_its_publishers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a run of the step after an earlier one committed a page and stopped before
    its wait (the process died) returns without waiting: it finds that page's rows
    rewritten, so no commit gives it their leases, and the ClickHouse rewrite after it
    would run while a publisher that read a row before that commit can still land it
    naming the user. The earlier run marked nothing, as only the last page marks the step:
    the fences its page left on the org's deliveries say so, read before the first page
    and waited out with it, in a saga or out of one."""
    monkeypatch.setattr(settings, "pg_erasure_page_rows", 1)
    conn = _ScrubConn(heads=[_key("k1"), _key("k2")], found=[("team", 3), ("team", 4)])
    _scrubbing(monkeypatch, conn, stop=True)
    with (
        erasure_mutations.saga_scope(SAGA),
        erasure_mutations.step_scope("pg_memory_principals.scrub"),
        pytest.raises(asyncio.CancelledError),
    ):
        await steps_pg.scrub_pg_principals("o", ["bo"])
    sql = [s for s, _ in conn.statements]
    assert sql.count("BEGIN") == 1 and sql[-1] == "WAIT"
    assert not any("SET pg_steps" in s for s in sql)

    # The run again: the first page's rows are rewritten, its fence's lease is left.
    conn = _ScrubConn(heads=[_key("k2")], found=[("team", 4)], fenced=30.0)
    waited = _scrubbing(monkeypatch, conn)
    with (
        erasure_mutations.saga_scope(SAGA),
        erasure_mutations.step_scope("pg_memory_principals.scrub"),
    ):
        assert await steps_pg.scrub_pg_principals("o", ["bo"]) == 2
    sql = [s for s, _ in conn.statements]
    assert "max(d.fenced_until) - now()) FROM loom.memory_deliveries d WHERE d.org = $1" in sql[0]
    assert not sql[0].endswith("FOR UPDATE OF d") and sql.index("BEGIN") > 0
    assert waited == [[30.0, 4.0], []]

    # Out of a saga too; no fence in the org, no wait for one.
    conn = _ScrubConn(heads=[_key("k1")], found=[("team", 3)], fenced=None)
    waited = _scrubbing(monkeypatch, conn)
    await steps_pg.scrub_pg_principals("o", ["bo"])
    assert "max(d.fenced_until)" in conn.statements[0][0]
    assert not any("erasure_ledger" in s for s, _ in conn.statements)
    assert waited == [[3.0], []]


async def test_a_reconcile_counts_the_acts_made_after_the_erasure_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `loom reconcile` on a promoted node runs the principals step again over a
    check, a lock or a write made under the user's spellings after the erasure completed,
    rather than refusing: the step must find those rows by the spellings, so the replay
    asks for them, and count each table's rows naming the user since that time."""
    after = datetime(2026, 3, 1, tzinfo=UTC)
    assert "pg_memory_principals.scrub" in steps_pg.SPELLING_STEPS
    conn = counting(monkeypatch)
    step = {"pg_memory_principals.scrub"}
    count = await steps_pg.pg_written_after("o", "user_id", "u", after, step, spellings=SPELLINGS)
    assert count == len(steps_pg.PG_PRINCIPAL_CENSUS)
    assert [_counted_table(sql) for sql, _ in conn.asked] == list(steps_pg._PG_MEMORY_ROWS)
    for at in (*MEMORY_ACTS.values(), "updated_at"):
        assert all(f"->>'{at}')::timestamp > $8" in sql for sql, _ in conn.asked), at
    named = ("o", SPELLINGS, resolver_pattern(SPELLINGS), [], [], [], [], CUT)
    assert all(args == named for _, args in conn.asked)
    # A namespace's memories go whole, and without the user's spellings nothing is read.
    conn.asked.clear()
    assert await steps_pg.pg_written_after("o", "namespace", ["team"], after, step) == 0
    assert await steps_pg.pg_written_after("o", "user_id", "u", after, step) == 0
    assert conn.asked == []


def test_the_postgres_rewrite_runs_first_and_both_follow_the_review_records() -> None:
    """Fails when the ClickHouse rewrite runs before the Postgres one, whose publishers it
    must outlast, when either runs before the review records are scrubbed, when the
    Postgres step runs without the Postgres authority, or when a Postgres restore's replay
    leaves it out."""
    names = [n for n, _ in saga_steps.USER_STEPS]
    reviews = names.index("decision_reviews.scrub")
    assert names[reviews + 1 : reviews + 3] == [
        "pg_memory_principals.scrub",
        "memory_principals.scrub",
    ]
    assert "pg_memory_principals.scrub" in saga_steps.PG_ONLY_STEPS
    assert "memory_principals.scrub" not in saga_steps.PG_AUTHORITY_STEPS


async def test_the_saga_steps_scrub_under_every_spelling_of_the_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a step rewrites under the user id alone: an attestation, a lock and a
    write name the person as their token spelled them."""
    seen: list[tuple[str, str, list[str]]] = []

    async def spellings(org: str, user_id: str) -> list[str]:
        return [user_id.lower(), "bo"]

    async def pg_scrub(org: str, folded: list[str]) -> int:
        seen.append(("pg", org, folded))
        return 1

    async def ch_scrub(org: str, folded: list[str]) -> int:
        seen.append(("ch", org, folded))
        return 2

    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    monkeypatch.setattr(saga_steps.pg_steps, "scrub_pg_principals", pg_scrub)
    monkeypatch.setattr(saga_steps.memory_steps, "scrub_principals_by_user", ch_scrub)
    assert await saga_steps._step_scrub_pg_principals_by_user("o", "Bo@Loom.test") == 1
    assert await saga_steps._step_scrub_principals_by_user("o", "Bo@Loom.test") == 2
    assert seen == [("pg", "o", ["bo@loom.test", "bo"]), ("ch", "o", ["bo@loom.test", "bo"])]


def test_the_pre_copy_finds_each_table_s_rows_naming_the_user_by_its_own_predicate() -> None:
    """Checks the predicates alone (the integration suite runs the removal). Fails when a
    `loom authority migrate` pre-copy keeps another writer's memory head that names the
    user as a principal, whose fingerprint covers none of them, so no later pass would copy
    the rewrite; or when a table is tested for a key its rows cannot hold."""
    people = steps_pg.pg_people()
    assert people["knowledge_heads"] == steps_pg.pg_document_person("$3")
    assert all(f"->>'{c}'" in people["memory_current"] for c in MEMORY_PRINCIPALS)
    assert set(people) <= set(authority_copy.SCOPE_TABLES)
    assert set(steps_pg.pg_encoded_people()) == {"knowledge_heads"}
    for table, named in people.items():
        assert authority_copy._of_user(table, people) == f"(user_id = $2 OR {named})"
    assert authority_copy._of_user("knowledge_datasets", people) == "user_id = $2"


@pytest.mark.parametrize("resume", [True, False])
async def test_completed_since_rewrites_the_acts_naming_the_user_before_the_census(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], resume: bool
) -> None:
    """A user saga a build with no `memory_principals.scrub` completed left the user as the
    verifier, lock holder, resolver or writer of memories: with `resume` the acts made
    before the census are rewritten under the saga's steps, Postgres first, then counted
    again; without it they are only counted. A namespace's memories went whole."""
    from server.cli import hygiene

    counts = iter([(1, 1), (1, 0)])
    steps: list[Any] = []

    async def counted(org: str, folded: list[str], *, before: datetime, ch: Any) -> dict[str, int]:
        assert (org, list(folded), before) == ("o", SPELLINGS, CUT)
        return dict(
            zip(("locked_by:loom.memory", "actor:loom.memory_versions"), next(counts), strict=True)
        )

    async def scrubbed(org: str, folded: list[str], *, before: Any = None, ch: Any = None) -> int:
        steps.append(("ch", org, before, erasure_mutations.current_saga()))
        return 2

    async def pg_scrubbed(org: str, folded: list[str], *, before: Any = None) -> int:
        steps.append(("pg", org, before, erasure_mutations.current_saga()))
        return 1

    monkeypatch.setattr(steps_memory, "count_principals", counted)
    monkeypatch.setattr(steps_memory, "scrub_principals_by_user", scrubbed)
    monkeypatch.setattr(steps_pg, "scrub_pg_principals", pg_scrubbed)
    row = {"org": "o", "id": "c1"}
    left = await hygiene._principals_left(object(), row, "user", SPELLINGS, CUT, resume=resume)
    out = capsys.readouterr().out
    what = "memories naming the user as verifier, lock holder, resolver or writer before the census"
    if resume:
        assert left == 1
        assert steps == [
            ("pg", "o", CUT, ("c1", "pg_memory_principals.scrub")),
            ("ch", "o", CUT, ("c1", "memory_principals.scrub")),
        ]
        assert f"{what}: rewrote 2; left 1" in out
    else:
        assert (left, steps) == (2, [])
        assert f"{what}: 2" in out
    assert erasure_mutations.current_saga() == ("", "")
    done = list(steps)
    assert await hygiene._principals_left(object(), row, "namespace", [], CUT, resume=True) == 0
    assert steps == done
