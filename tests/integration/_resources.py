"""Isolated tenants for the integration suite, their cleanup, and a snapshot of
their memory rows.

`unique_org` mints an org id no other run can hold. The suite purges every
row of every org it minted when the session ends, straight from ClickHouse
across every MergeTree table with an `org` column, then counts again to prove
nothing is left. Only ids of the minted shape are ever purged, so a shared
dev stack keeps every other tenant's rows. `memory_rows` reads a tenant's
memory rows for a check that an op wrote nothing, and `settled_audit_rows` its audit
rows. `minted_identity` gives a test a fresh org and a writer token for it.
`remove_worker_sources` deletes the source registry rows a test wrote for a source
worker, which the restore drills would verify, remove or refuse, and
`worker_history_orgs` names the orgs that hold one. `past_rate_limit`
sends a call again after a rate limit refuses it, the namespace's, the org's or the
credential's, and `past_rate_limit_sync` does so for a blocking client.
`past_admission_contention` sends a write again after a 503 `ADMISSION_CONTENDED`
refuses it as contended. `as_person` runs an in-process handler call as a person's token,
and `as_caller` awaits one as any caller's.
`letters_id` draws a random id of letters alone, for a value the server is to grade no
sensitivity. `auth_on` tells whether the server checks bearers, and
`require_mirrored_sources` skips a case on a server that takes no new mirrored source.
`register_rows` writes namespace registry rows where the server keeps them, and
`seed_namespaces` does so for a sync test seeding an org no server has read. `grant_row`
builds a live grant row for `grant_rows` to write. `in_postgres` runs a Postgres call from
a sync helper.
`from_outside` declares a write's content, or each bulk entry's, as from outside Loom.
"""

from __future__ import annotations

import asyncio
import functools
import os
import re
import secrets
import time
import typing
import uuid
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx
import pytest

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo

_ORG_SHAPE = re.compile(r"^it-[a-z0-9][a-z0-9-]{0,40}-[0-9a-f]{8}$")
_minted: set[str] = set()
# The ten digits of a hexadecimal id as the ten letters after `f`.
_DIGITS_AS_LETTERS = str.maketrans("0123456789", "ghijklmnop")

# Server-side buffers flush every half second or so (namespace write marks
# every 5 s); a row flushed after the purge is retried once past this window.
_LATE_FLUSH_S = 6.0
_MUTATION_WAIT_S = 120.0


async def past_rate_limit(send: Callable[[], Awaitable[httpx.Response]]) -> httpx.Response:
    """The answer to `send()`. A call a rate limit refuses (429) waits the time the
    refusal names and is sent again, twenty sends in all: for a test about something
    other than the pace of its calls. The refusal may be the namespace's, the org's or
    the credential's: a call another gate refuses still draws the credential's bucket
    and, once authorized, the namespace's. Any other answer, a twentieth 429 included,
    is returned as it came."""
    for _ in range(19):
        r = await send()
        if r.status_code != 429:
            return r
        await asyncio.sleep(float(r.json()["detail"].get("retry_after_s") or 1))
    return await send()


def past_rate_limit_sync(send: Callable[[], httpx.Response]) -> httpx.Response:
    """`past_rate_limit` for a test that sends with a blocking client: the same twenty
    sends, the same wait, and the same refusals, the namespace's, the org's or the
    credential's."""
    for _ in range(19):
        r = send()
        if r.status_code != 429:
            return r
        time.sleep(float(r.json()["detail"].get("retry_after_s") or 1))
    return send()


async def past_admission_contention(
    send: Callable[[], Awaitable[httpx.Response]],
) -> httpx.Response:
    """The answer to `send()`. A write refused because a commit or a policy change landed
    in its scope while it was checked (503 `ADMISSION_CONTENDED`, under either storage
    authority) waits the time the refusal names and is sent again, ten sends in all: for
    a test about something other than the contention of its writes, on a write that is
    safe to send again after that refusal. The status and the code decide, not the
    answer's `retryable`, which is false on an op that is not idempotent. Any other
    answer, another 5xx, another code under 503 and a tenth refusal included, is returned
    as it came."""
    for _ in range(9):
        r = await send()
        try:
            detail = r.json()["detail"] if r.status_code == 503 else None
        except (ValueError, KeyError, TypeError):
            detail = None
        if not isinstance(detail, dict) or detail.get("code") != "ADMISSION_CONTENDED":
            return r
        await asyncio.sleep(float(detail.get("retry_after_s") or 1))
    return await send()


# What a write may declare its content derives from: any one of them is a declaration.
_DECLARATIONS = ("labels", "derived_from", "derived_from_run")


@functools.cache
def _declaring_ops() -> tuple[frozenset[str], frozenset[str]]:
    """The ops that compute a write's label from its request's declaration, and those
    that compute one for each bulk entry from the entry's: from the registry."""
    from server.operations.registry import ALL_OPERATIONS

    writes: set[str] = set()
    bulk: set[str] = set()
    for op in ALL_OPERATIONS:
        if not op.stores_content:
            continue
        fields = op.input_model.model_fields
        if "labels" in fields:
            writes.add(op.name)
            continue
        (entry,) = typing.get_args(fields["entries"].annotation)
        if "labels" in entry.model_fields:
            bulk.add(op.name)
    return frozenset(writes), frozenset(bulk)


def from_outside(op: str, body: dict[str, Any]) -> dict[str, Any]:
    """`body` of `op`, with `labels: []` on the write, or on each bulk entry, that
    declares nothing: content from outside Loom, such as a test's seed. With auth on, a
    bot's write that declares nothing after reading nothing is refused 422
    `derivation_required`; one that declares `labels: []` after reading another namespace
    is too, so a caller sends it only from a token that read nothing else."""

    def declared(item: dict[str, Any]) -> dict[str, Any]:
        return item if any(k in item for k in _DECLARATIONS) else {**item, "labels": []}

    writes, bulk = _declaring_ops()
    if op in writes:
        return declared(body)
    if op in bulk:
        return {**body, "entries": [declared(e) for e in body["entries"]]}
    return body


def unique_org(label: str) -> str:
    """A fresh org id `it-<label>-<8 hex>`, registered for the session purge."""
    org = f"it-{label}-{secrets.token_hex(4)}"
    if not _ORG_SHAPE.match(org):
        raise ValueError(f"org label {label!r} must be lowercase letters, digits and dashes")
    _minted.add(org)
    return org


def minted_identity(mint_test_token: Callable[..., str], label: str) -> dict[str, str]:
    """A fresh org (`unique_org`), a namespace named `label`, and a writer token for every
    namespace of the org, minted with the server's own secret."""
    org = unique_org(label)
    subject = f"{label}@loom.test"
    token = mint_test_token(org=org, namespaces=["*"], subject=subject)
    return {"org": org, "namespace": label, "subject": subject, "token": token}


def minted_orgs() -> frozenset[str]:
    return frozenset(_minted)


def letters_id() -> str:
    """A random id of 32 letters: a hexadecimal id with its digits written as the ten
    letters after `f`, so no run of digits in it reads as a card number."""
    return uuid.uuid4().hex.translate(_DIGITS_AS_LETTERS)


# A read route that answers 401 without a bearer where the server checks bearers.
_AUTH_PROBE = "/v1/me/service_accounts"


async def auth_on(url: str) -> bool:
    """Whether the server at `url` checks bearers: a read route answers 401 without one."""
    async with httpx.AsyncClient(base_url=url, timeout=10.0) as c:
        r = await c.get(_AUTH_PROBE)
    return r.status_code == 401


def auth_on_sync(url: str) -> bool:
    """`auth_on` for a synchronous fixture. Sent straight to the server, never through a
    proxy the environment names, whose answer would not be the server's."""
    return httpx.get(f"{url}{_AUTH_PROBE}", timeout=10.0, trust_env=False).status_code == 401


def require_mirrored_sources(url: str, token: str) -> None:
    """Skip unless the server takes new mirrored sources, as `ops.capabilities` answers:
    one with LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED off refuses a new mirrored assignment
    with `mirrored_sources_off`. CI runs the cases that make one on servers with the
    setting on; `make test` runs against one with it off (docs/development/testing.md)."""
    caps = httpx.post(
        f"{url}/v1/ops.capabilities",
        json={},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    )
    assert caps.status_code == 200, caps.text[:300]
    if caps.json().get("mirrored_sources") is not True:
        pytest.skip("needs a server with LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED=true")


def worker_history_orgs(client: Any, orgs: Iterable[str] | None = None) -> dict[str, int]:
    """Raw source registry rows that carry the worker marker, counted by org and read
    without FINAL, as `loom reconcile` reads them after a ClickHouse restore; `orgs`
    narrows the count to those orgs."""
    from server.knowledge.domain.source_bindings import WORKER_HISTORY

    where, parameters = WORKER_HISTORY, {}
    if orgs is not None:
        where += " AND org IN {orgs:Array(String)}"
        parameters["orgs"] = sorted(set(orgs))
    rows = client.query(
        f"SELECT org, count() FROM loom.knowledge_sources WHERE {where} GROUP BY org ORDER BY org",
        parameters=parameters,
    ).result_rows
    return {str(org): int(n) for org, n in rows}


def remove_worker_sources(client: Any, orgs: Iterable[str]) -> None:
    """Delete every raw worker-marked source registry row of `orgs`, then fail unless
    none is left. After a ClickHouse restore `loom reconcile` verifies each against the
    worker accounts in Postgres: it removes a registration whose account is gone and
    refuses a row no account can vouch for. The session purge comes after the restore
    drills of the same run and never reaches an org `unique_org` did not mint."""
    from server.knowledge.domain.source_bindings import WORKER_HISTORY

    named = sorted(set(orgs))
    if not named:
        return
    client.command(
        "DELETE FROM loom.knowledge_sources WHERE org IN {orgs:Array(String)} "
        f"AND {WORKER_HISTORY}",
        parameters={"orgs": named},
        settings={"lightweight_deletes_sync": 2},
    )
    left = worker_history_orgs(client, named)
    if left:
        raise AssertionError(f"worker-marked source rows survived their removal: {left}")


NO_CH_TARGET = (
    "Set LOOM_CH_HOST (with LOOM_CH_PORT, LOOM_CH_USER, LOOM_CH_PASSWORD and "
    "LOOM_CH_DATABASE) to the disposable ClickHouse the server under test writes to; "
    "the integration suite never falls back to localhost, where a shared store may live."
)


def ch_target_configured() -> bool:
    return bool(os.environ.get("LOOM_CH_HOST"))


def ch_target() -> dict[str, Any]:
    """Connection arguments for the explicitly configured store; skips without one."""
    if not ch_target_configured():
        pytest.skip(NO_CH_TARGET)
    from server.settings.catalog import ClickHouseSettings

    port = int(os.environ.get("LOOM_CH_PORT", "8123"))
    return {
        "host": os.environ["LOOM_CH_HOST"],
        "port": port,
        "username": os.environ.get("LOOM_CH_USER", "loom"),
        # The server's own default, so a run that sets no password logs in as the server does.
        "password": os.environ.get(
            "LOOM_CH_PASSWORD", ClickHouseSettings.model_fields["ch_password"].default
        ),
        "database": os.environ.get("LOOM_CH_DATABASE", "loom"),
        "secure": port == 8443 or os.environ.get("LOOM_CH_SECURE", "").lower() == "true",
    }


def ch_client_from_env(**kwargs: Any) -> Any:
    """A ClickHouse client on the store the server under test writes to;
    `kwargs` add to or replace its arguments (another user, say). The only
    place the suite builds one; the unit gate test_integration_suite_targets
    holds every other module to that."""
    import clickhouse_connect

    return clickhouse_connect.get_client(**{**ch_target(), **kwargs})


def vector_copy_settings(ch_client: Any) -> dict[str, int]:
    """CREATE TABLE AS checks the inherited Quantized codec on the copy too."""
    from server.core.schema.vector_codec_ddl import CODEC_SETTING, CODEC_SETTINGS_SQL, CodecSettings

    codec = CodecSettings.from_rows(ch_client.query(CODEC_SETTINGS_SQL).result_rows)
    return {CODEC_SETTING: 1} if codec.settable(CODEC_SETTING) else {}


async def register_rows(ch: Any, rows: list[dict[str, Any]]) -> None:
    """Namespace registry rows as a server stores them: under the Postgres authority in
    the head, landed in the mirror before this returns, by one pass of the mirror's sender
    in this process (a test's own database has no sender process) or by the server's or
    the suite's sender, which may claim the deliveries first; else in `loom.namespaces`
    through `ch`, a `server.core.ch` client."""
    from server.core import grant_cache, pg, pg_mirrors, pg_registry

    if pg.enabled():
        async with grant_cache.writing() as w:  # a write that does not wait for its sender
            owed = await pg_registry.put(w, rows)
        await pg_mirrors.send_pass(pg_registry.TABLE)
        await pg_registry.land(owed)
    else:
        await ch.insert("loom.namespaces", rows)


def seed_namespaces(ch_client: Any, rows: list[dict[str, Any]]) -> None:
    """Namespace registry rows (one set of columns) where the server keeps them, from a
    sync or an async test: in `loom.namespaces` through the sync client `ch_client`, its
    defaults filling the columns the rows leave out, and under the Postgres authority each
    stored row copied whole to the head. A seed names an org no server has read, so no
    cache holds it and no generation moves; the mirror already holds the same row."""
    ch_client.insert(
        "loom.namespaces", [list(r.values()) for r in rows], column_names=list(rows[0])
    )
    _copy_to_heads(ch_client, {(r["org"], r["namespace"]) for r in rows})


def _copy_to_heads(ch_client: Any, keys: set[tuple[str, str]]) -> None:
    """Under the Postgres authority, the `loom.namespaces` row of each (org, namespace) of
    `keys` as ClickHouse stores it, copied whole to the registry's head over any row it
    holds there."""
    from server.core import pg, pg_registry

    if not pg.enabled():
        return
    stored = ch_client.query(
        f"SELECT {', '.join(pg_registry.NAMES)} FROM loom.namespaces FINAL"
        " WHERE (org, namespace) IN {keys:Array(Tuple(String, String))}",
        parameters={"keys": sorted(keys)},
    ).named_results()
    heads = [list(pg_registry.head_values(r).values()) for r in stored]
    sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in pg_registry.NAMES[2:])
    sql = (
        f"INSERT INTO {pg_registry.TABLE} ({', '.join(pg_registry.NAMES)}) VALUES "
        f"({', '.join(f'${i}' for i in range(1, len(pg_registry.NAMES) + 1))}) "
        f"ON CONFLICT (org, namespace) DO UPDATE SET {sets}"
    )
    in_postgres(lambda conn: conn.executemany(sql, heads))


def in_postgres[T](work: Callable[[Any], Awaitable[T]]) -> T:
    """`work(conn)` on a Postgres connection and a loop of its own, so a sync helper runs
    it from a sync or an async test alike and leaves the pool of the test's loop alone."""
    from concurrent.futures import ThreadPoolExecutor

    async def run() -> T:
        import asyncpg

        from server.settings import settings

        conn = await asyncpg.connect(settings.pg_dsn)
        try:
            return await work(conn)
        finally:
            await conn.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, run()).result()


# The columns a grant seed names, in this order.
GRANT_COLUMNS = ("org", "namespace", "subject", "role", "granted_by", "version")


def grant_row(org: str, namespace: str, subject: str, role: str) -> dict[str, Any]:
    """A live grant of `role` on `namespace` to `subject`, for `grant_rows` to write."""
    return {
        "org": org,
        "namespace": namespace,
        "subject": subject,
        "role": role,
        "granted_at": datetime.now(UTC).replace(microsecond=0, tzinfo=None),
        "granted_by": "it",
        "expires_at": None,
        "reason": "",
        "version": time.time_ns(),
    }


async def grant_rows(ch: Any, rows: list[dict[str, Any]]) -> None:
    """Grant rows as a server stores them: under the Postgres authority in the head, in a
    transaction that moves each org's grants generation; else in `loom.namespace_grants`
    through `ch`, a `server.core.ch` client. A seed that names no expiry or no reason is
    written with none: the head's write refuses a row that leaves either out."""
    from server.core import pg, pg_grants

    rows = [{"expires_at": None, "reason": "", **row} for row in rows]
    if pg.enabled():
        await pg_grants.write(rows)
    else:
        await ch.insert("loom.namespace_grants", rows)


async def stored_grants(ch: Any, org: str) -> list[dict[str, Any]]:
    """Every grant row of `org` at its latest version, where a server stores it: the head
    under the Postgres authority, else `loom.namespace_grants` read through `ch`."""
    from server.core import pg, pg_grants

    if pg.enabled():
        columns = ", ".join(pg_grants.NAMES)
        return await pg.fetch_rows(f"SELECT {columns} FROM {pg_grants.TABLE} WHERE org = $1", org)
    sql = (
        "SELECT * FROM loom.namespace_grants FINAL WHERE org = {org:String}"
        " SETTINGS select_sequential_consistency = 1"
    )
    return list(await ch.query_all(sql, params={"org": org}))


async def tree_rows(ch: Any, rows: list[dict[str, Any]]) -> None:
    """Collection tree rows as a server stores them: under the Postgres authority in the
    head, in a transaction that moves each org's collections generation; else in
    `loom.collections` through `ch`, a `server.core.ch` client."""
    from server.core import pg, pg_groups

    if pg.enabled():
        await pg_groups.write_collections(rows)
    else:
        await ch.insert("loom.collections", rows)


async def stored_tree(ch: Any, org: str) -> list[dict[str, Any]]:
    """Every tree row of `org` at its latest version, deleted ones too, where a server
    stores it: the head under the Postgres authority, else `loom.collections`."""
    from server.core import pg

    if pg.enabled():
        return await pg.fetch_rows("SELECT * FROM loom.collections WHERE org = $1", org)
    sql = (
        "SELECT * FROM loom.collections FINAL WHERE org = {org:String}"
        " SETTINGS select_sequential_consistency = 1"
    )
    return list(await ch.query_all(sql, params={"org": org}))


async def stored_groups(ch: Any, org: str) -> list[dict[str, Any]]:
    """Every group of `org` at its latest version with its members, deleted ones too,
    where a server stores it: the head under the Postgres authority, else
    `loom.principal_groups`."""
    from server.core import pg

    if pg.enabled():
        return await pg.fetch_rows(
            "SELECT g.*, ARRAY(SELECT m.member FROM loom.principal_group_members m"
            " WHERE m.org = g.org AND m.group_id = g.group_id ORDER BY m.member) AS members"
            " FROM loom.principal_groups g WHERE g.org = $1",
            org,
        )
    sql = (
        "SELECT * FROM loom.principal_groups FINAL WHERE org = {org:String}"
        " SETTINGS select_sequential_consistency = 1"
    )
    return list(await ch.query_all(sql, params={"org": org}))


async def connected(work: Callable[[], Awaitable[Any]]) -> Any:
    """`work()` with this process's ClickHouse client connected, as a worker's is, on the
    loop `asyncio.run` gives it. Under the Postgres authority the work opens this process's
    Postgres pool on that loop, and the pool is closed before the loop ends. It is kept in a
    registry of its own: `pg.close_pool()` refuses while another loop holds a pool, and a
    test that ran before may have left one on the loop the tests share."""
    import weakref

    from server.core import pg
    from server.core.ch import get_client

    ch = get_client()
    with pytest.MonkeyPatch.context() as own:
        if pg.enabled():
            for registry in ("_pools", "_opening", "_closing"):
                own.setattr(pg, registry, weakref.WeakKeyDictionary())
        await ch.connect()
        try:
            return await work()
        finally:
            await ch.disconnect()
            if pg.enabled():
                await pg.close_pool()
                assert not pg._pools and not pg._closing, "the pool outlives its loop"


def memory_rows(client: Any, org: str) -> list[tuple[Any, ...]]:
    """Each of the org's loom.memory rows at its latest version (FINAL), as its identity
    and the fields a write changes, for a "wrote nothing" check that compares two of
    these. A merge leaves it as it was, and so does the entity extractor, which
    rewrites only `version` and `entities`."""
    return [
        tuple(r)
        for r in client.query(
            "SELECT namespace, agent, user_id, session_id, memory_key, memory_id,"
            " content_sha256, status, pinned, tags, tombstoned_at, expires_at, on_expire,"
            " actor, source_class, reinforcement_count, updated_at"
            " FROM loom.memory FINAL WHERE org = {org:String}"
            " ORDER BY namespace, agent, user_id, session_id, memory_key",
            parameters={"org": org},
        ).result_rows
    ]


def _audit_rows(client: Any, org: str) -> list[tuple[str, str]]:
    """The org's loom.audit_log rows as `(event_type, request_id)`, in order, for a "wrote
    nothing" check that compares two of these."""
    rows = client.query(
        "SELECT event_type, request_id FROM loom.audit_log WHERE org = {org:String}"
        " ORDER BY event_type, request_id",
        parameters={"org": org},
    ).result_rows
    return [(str(e), str(r)) for e, r in rows]


async def settled_audit_rows(client: Any, org: str) -> list[tuple[str, str]]:
    """`_audit_rows` once two reads a second apart agree: a row lands after the answer of
    the call that wrote it."""
    from tests.integration._eventually import eventually

    async def settled() -> tuple[list[tuple[str, str]]] | None:
        first = _audit_rows(client, org)
        await asyncio.sleep(1)
        return (first,) if first == _audit_rows(client, org) else None

    (rows,) = await eventually(settled, max_wait=30, description="the audit rows settle")
    return rows


_REFRESH_TARGET = r"\bREFRESH\b[^(]*?\bTO\s+`?\w+`?\.`?(\w+)"
_REFRESH_APPEND = r"\bREFRESH\b[^(]*\bAPPEND\b"


def _org_tables(client: Any, database: str) -> list[str]:
    rows = client.query(
        """
        SELECT DISTINCT t.name
        FROM system.tables AS t
        INNER JOIN system.columns AS c ON c.database = t.database AND c.table = t.name
        WHERE t.database = %(db)s AND c.name = 'org' AND t.engine LIKE '%%MergeTree%%'
          AND t.name NOT IN (
            -- a table a refreshable view replaces whole: a mutation on it never
            -- finishes, and its rows are rebuilt from the tables purged here
            SELECT extract(v.create_table_query, %(target)s)
            FROM system.tables AS v
            WHERE v.database = %(db)s AND v.engine = 'MaterializedView'
              AND match(v.create_table_query, %(target)s)
              AND NOT match(v.create_table_query, %(append)s)
          )
        ORDER BY t.name
        """,
        parameters={"db": database, "target": _REFRESH_TARGET, "append": _REFRESH_APPEND},
    ).result_rows
    return [str(r[0]) for r in rows]


def residue(client: Any, database: str, orgs: frozenset[str]) -> dict[str, int]:
    """Rows still held for `orgs`, by table."""
    left: dict[str, int] = {}
    for table in _org_tables(client, database):
        n = client.query(
            f"SELECT count() FROM `{database}`.`{table}` WHERE org IN %(orgs)s",
            parameters={"orgs": sorted(orgs)},
        ).result_rows[0][0]
        if n:
            left[table] = int(n)
    return left


def purge(client: Any, database: str, orgs: frozenset[str]) -> dict[str, int]:
    """Delete every row of `orgs`; return the residue after a few late-flush retries."""
    foreign = sorted(o for o in orgs if not _ORG_SHAPE.match(o))
    if foreign:
        raise ValueError(f"refusing to purge orgs the suite did not mint: {foreign}")
    if not orgs:
        return {}
    _delete(client, database, _org_tables(client, database), orgs)
    left = residue(client, database, orgs)
    # A response's follow-up work can still be writing when the run ends, so
    # one retry isn't always past the last flush.
    for _ in range(3):
        if not left:
            break
        time.sleep(_LATE_FLUSH_S)
        _delete(client, database, sorted(left), orgs)
        left = residue(client, database, orgs)
    return left


def _delete(client: Any, database: str, tables: list[str], orgs: frozenset[str]) -> None:
    """One asynchronous DELETE mutation per table, then wait for all of them:
    issued one by one with mutations_sync they cost about three times as long."""
    started = client.query("SELECT now()").result_rows[0][0]
    for table in tables:
        client.command(
            f"ALTER TABLE `{database}`.`{table}` DELETE WHERE org IN %(orgs)s",
            parameters={"orgs": sorted(orgs)},
        )
    deadline = time.monotonic() + _MUTATION_WAIT_S
    while True:
        pending = client.query(
            """
            SELECT table, latest_fail_reason FROM system.mutations
            WHERE database = %(db)s AND NOT is_done AND create_time >= %(started)s
              AND command LIKE '%%DELETE WHERE org IN%%'
            """,
            parameters={"db": database, "started": started},
        ).result_rows
        if not pending:
            return
        failed = {str(t): str(why) for t, why in pending if why}
        if failed or time.monotonic() > deadline:
            raise AssertionError(f"purge mutations did not finish: {failed or pending}")
        time.sleep(0.1)


# Tables an org's deletion keeps (counters and deletion evidence, no content); a test org's
# rows in them are purged too.
_PG_KEPT_PURGED = ("loom.scope_generations", "loom.erased_memories", "loom.erased_documents")


def _pg_tables() -> tuple[str, ...]:
    """The Postgres tables `purge_pg` empties: those an org's deletion empties, in its order
    (children before parents), its audit outbox and `_PG_KEPT_PURGED`. A test org's row
    left in one outlives the session, and the drills that run after it read the whole
    database: a restore's republication reads the journal (`restore_backlog`), and a live
    mirror row sets the mirror latch again (`latch_boot.reassert_after_restore`)."""
    from server.erasure.store import org_scope

    batches = (b.table for b in org_scope.PG_ORG_BATCHES)
    return (*batches, org_scope.PG_ORG_PUBLISHED, *_PG_KEPT_PURGED)


async def purge_pg(dsn: str, orgs: frozenset[str]) -> dict[str, int]:
    """Delete every Postgres row of `orgs` (a server of the Postgres authority); return
    what is left."""
    import asyncpg

    foreign = sorted(o for o in orgs if not _ORG_SHAPE.match(o))
    if foreign:
        raise ValueError(f"refusing to purge orgs the suite did not mint: {foreign}")
    conn = await asyncpg.connect(dsn)
    try:
        if not await conn.fetchval("SELECT to_regclass('loom.memory_current') IS NOT NULL"):
            return {}
        left: dict[str, int] = {}
        for table in _pg_tables():
            await conn.execute(f"DELETE FROM {table} WHERE org = ANY($1::text[])", sorted(orgs))
            n = await conn.fetchval(
                f"SELECT count(*) FROM {table} WHERE org = ANY($1::text[])", sorted(orgs)
            )
            if n:
                left["pg:" + table] = int(n)
        return left
    finally:
        await conn.close()


@contextmanager
def as_person(subject: str, org: str, namespace: str) -> Iterator[None]:
    """In-process calls in this block act as a writer token for person `subject`: the name
    a `human:` decision is recorded under comes from the token. With no caller, a
    single-user server only this machine reaches takes one only from the user's own HTTP
    call (`server.auth.single_user`), which an in-process call is not."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject=subject,
            org=org,
            namespaces=(namespace,),
            roles=(Role.WRITER,),
            is_service_account=False,
        )
    )
    try:
        yield
    finally:
        set_current_auth(before)


async def as_caller[T](caller: AuthInfo, call: Callable[[], Awaitable[T]]) -> T:
    """`call()` awaited in process as `caller`, whose token it acts under."""
    from server.auth.context import current_auth_var

    token = current_auth_var.set(caller)
    try:
        return await call()
    finally:
        current_auth_var.reset(token)


def decided_nothing_for_a_writer(r: httpx.Response, code: str = "not_writer") -> bool:
    """Whether `memory.proposal_decide` decided nothing for a caller with no reach of the
    keys it sent: refused whole with 403 where sign-in is on, and each key answered
    `code` where it is off, since every namespace is then the caller's own and a writer
    there decides the session memories it wrote. Read from this process's settings, as
    `decides_as_single_user` is."""
    from server.settings import settings

    if settings.auth_actually_required():
        return r.status_code == 403 and r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    results = (r.json().get("results") or []) if r.status_code == 200 else []
    return bool(results) and all(not x["decided"] and x["code"] == code for x in results)


def decides_as_single_user(base_url: str) -> bool:
    """Whether an HTTP call with no token to `base_url` is the single user's own decision
    (`server.auth.single_user.single_user_person`): a single-user server only this machine
    reaches, called at a loopback address. Read from this process's settings and its
    LOOM_LISTEN_HOST and FORWARDED_ALLOW_IPS, which are the server's only when the suite
    runs in the environment the server was launched with, as CI's jobs run both. The
    server says it only in its dashboard page (`window.__LOOM_SINGLE_USER`), which needs
    a built frontend that these jobs do not build. Against a server launched with
    another environment the answer can be wrong."""
    from urllib.parse import urlsplit

    from server.auth.single_user import reachable_only_locally
    from server.core.hosts import is_loopback_host
    from server.settings import settings

    return (
        settings.effective_identity_provider() == "single-user"
        and reachable_only_locally()
        and is_loopback_host(urlsplit(base_url).hostname or "")
    )


def require_independent_review(client: Any, org: str, namespace: str) -> None:
    """Store `review_policy = 'independent'` for a namespace, as a person's turn-on stores
    it on a server that requires sign-in; a server without sign-in, as CI's main pass
    runs, refuses the turn-on itself. Its readers see it as `_store_rule` says."""
    _store_rule(client, org, namespace, "review_policy", "independent")


def protect_from_agents(client: Any, org: str, namespace: str, *, on: bool = True) -> None:
    """Store `memory_protection = 'people'` for a namespace, or '' (not `on`): only a person
    changes the memories a person pinned or verified. Its readers see it as `_store_rule`
    says."""
    _store_rule(client, org, namespace, "memory_protection", "people" if on else "")


def _store_rule(client: Any, org: str, namespace: str, column: str, value: str) -> None:
    """Store a namespace's rule on its registry row. A namespace with no record gets one that
    holds the rule and nothing else, so no grant is made. Under the Postgres authority the
    stored row goes to the registry's head too, which the commit's read of the rules reads
    uncached (`server.memory.store.review_gate.read`). `client` is the sync `ch_client`."""
    params = {"org": org, "ns": namespace, "value": value}
    where = "WHERE org = {org:String} AND namespace = {ns:String}"
    [(registered,)] = client.query(
        f"SELECT count() FROM loom.namespaces FINAL {where}", parameters=params
    ).result_rows
    if registered:
        client.command(
            f"INSERT INTO loom.namespaces SELECT * REPLACE ({{value:String}} AS {column}, "
            f"updated_at + INTERVAL 1 SECOND AS updated_at) FROM loom.namespaces FINAL {where}",
            parameters=params,
        )
    else:
        client.command(
            f"INSERT INTO loom.namespaces (org, namespace, owner_email, {column}) "
            "VALUES ({org:String}, {ns:String}, '', {value:String})",
            parameters=params,
        )
    stored = client.query(
        f"SELECT toString({column}) FROM loom.namespaces FINAL {where}", parameters=params
    ).result_rows
    assert stored == [(value,)], stored
    _copy_to_heads(client, {(org, namespace)})
