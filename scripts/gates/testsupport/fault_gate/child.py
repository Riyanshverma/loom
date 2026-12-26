"""The fault gate's in-process work, run as a child under the cell's own environment, so it
reads the settings, the stores and the content keys the servers do:

    python -m scripts.gates.testsupport.fault_gate.child <command> <in.json> <out.json>

facts     the worker plan that holds every pass deadline at 900 s, D once it applies, and
          the window a cell attach waits for processes that ran with LOOM_CELL unset
meetings  write the planned meeting transcripts as a recording source's sync pass does
snapshot  read the stores for the gate's orgs (oracle.Snapshot as JSON): Postgres and
          ClickHouse under the Postgres authority, ClickHouse alone otherwise; at a hosted
          rung the stores are compared by partition sums, the Postgres heads of the keys in
          `keys` are read by key, and the scan reads only the erasures' scopes
plant     the self-check's defects planted in the stores
directory a content directory case on the run's shards (directory_cases.py)

Each payload says whether the deployment has two stores (`two_stores`, the Postgres
authority). Only `plant`, `meetings` and `directory` write. `directory` works on orgs of its
own, never the gate's (`fg-dir-*`): it registers the run's shards and their warehouses,
places namespaces, rewinds the content id sequences and inserts `placement` rows. Every
other command reads the gate's orgs alone.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg
import clickhouse_connect
from clickhouse_connect.driver.exceptions import DatabaseError

from scripts.gates.testsupport.fault_gate import oracle, schedule

# A row's time column, for a find written after an erasure completed.
_TIME_COLUMNS = ("committed_at", "created_at", "updated_at", "written_at")
# The identity tuple, a document's address, and the other columns that name a session or its
# namespace in a table a session saga empties (scopes.session_columns).
_SCOPE_COLUMNS = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "source_uri",
    "thread_id",
    "asked_session",
    "session_namespace",
)
# The memory key of the self-check's sealed plant.
SEALED_PLANT = "planted-sealed"
# The tables of the heads R compares, and the seconds a replica may take to sync each.
_HEAD_TABLES = ("loom.memory", "loom.memory_embeddings", "loom.documents")
_SYNC_S = 60


def facts(_: Mapping[str, Any]) -> dict[str, Any]:
    from server.cli.cell_attach_beats import widened_window_s
    from server.settings import settings
    from server.workers import registry

    plan = schedule.worker_plan(registry, settings)
    for name, value in plan.settings.items():
        setattr(settings, name, value)
    # org_delete.stop_bound_s before any pass: the registry's deadlines alone.
    d_s = max(
        (registry.pass_deadline_seconds(n) for n in registry.enabled_worker_names()), default=0.0
    )
    return {
        "settings": plan.settings,
        "lowered": plan.lowered,
        "off": plan.off,
        "d_s": d_s,
        "window_s": widened_window_s(),
    }


async def meetings(payload: Mapping[str, Any]) -> list[str]:
    """Each planned meeting written as a recording source's sync pass writes it; their
    addresses in order."""
    from server.code.app.index.repo_registry import read_registry_or_exit
    from server.knowledge.domain.discussion import Participant
    from tests.integration import _speakers
    from tests.integration._stores import stores

    uris = []
    async with stores():
        await read_registry_or_exit("fault gate meetings")
        for m in payload["meetings"]:
            src = _speakers.source(m["org"], m["namespace"], m["source"], "recording")
            people = [
                Participant(name, email, f"zoom-{n}") for n, (name, email) in enumerate(m["people"])
            ]
            uris.append(await _speakers.meeting(src, m["title"], m["lines"], people))
    return uris


# -- the store scan -------------------------------------------------------------------------


class Scan:
    """What the scan collects as it reads rows. At a hosted rung (`rung`) the content scan
    reads only the rows of the erasures' scopes, in the tables the census names for their
    scope types."""

    def __init__(self, payload: Mapping[str, Any]) -> None:
        self.orgs: list[str] = list(payload["orgs"])
        self.deleted: set[str] = set(payload.get("deleted", ()))
        self.watched: set[str] = set(payload.get("watched", ()))
        self.scopes: list[dict[str, Any]] = list(payload.get("erasures", ()))
        self.rung = bool(payload.get("rung"))
        # At a rung, the memory keys whose Postgres heads I1 reads (oracle.unfound).
        self.keys: list[oracle.Ident] = [tuple(k) for k in payload.get("keys", ())]
        self.scan_orgs = sorted({e["org"] for e in self.scopes}) if self.rung else self.orgs
        self.snap = oracle.Snapshot()

    def scoped(self, table: str) -> list[dict[str, Any]]:
        """At a rung, the erasures whose scope type's census names `table`."""
        from server.erasure.store.census import census_tables

        return [e for e in self.scopes if table in census_tables(e["scope_type"])]

    def row(self, store: str, table: str, data: Mapping[str, Any]) -> None:
        text = json.dumps(data, default=str)
        found = oracle.sentinels(text)
        self.snap.present |= found
        scope = {c: str(data[c]) for c in _SCOPE_COLUMNS if c in data and data[c] is not None}
        if scope.get("org") in self.deleted:
            name = f"org:{scope['org']}"
            tables = self.snap.residue.setdefault(name, {})
            where = oracle.place(store, table)
            tables[where] = tables.get(where, 0) + 1
        for s in found:
            if s in self.watched or oracle.sentinel_org(s) in self.deleted:
                self.snap.finds.append(oracle.Find(store, table, s, scope, _written_at(data)))

    def in_scope(self, row: Mapping[str, Any]) -> bool:
        """Whether a vector row lies in an erasure's scope, the only vectors judged."""
        for e in self.scopes:
            if str(row.get("org")) != e["org"]:
                continue
            if e["scope_type"] == "user_id" and str(row.get("user_id")) == e["value"]:
                return True
            if e["scope_type"] in ("namespace", "namespace_list"):
                names = (
                    json.loads(e["value"]) if e["scope_type"] == "namespace_list" else [e["value"]]
                )
                if str(row.get("namespace")) in names:
                    return True
        return False


def _written_at(data: Mapping[str, Any]) -> float:
    """A row's first time column as epoch seconds; a time with no zone is UTC, as both
    stores keep it."""
    for column in _TIME_COLUMNS:
        value = data.get(column)
        if isinstance(value, str) and value:
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                continue
        if isinstance(value, datetime):
            return (value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp()
    return 0.0


async def _pg_scan(conn: Any, scan: Scan) -> None:
    """Every Postgres table of the census: the sealed ones opened under their content keys,
    the rest read as JSON text, where a sealed field fails the scan as unreadable."""
    from server import boot
    from server.erasure.store.steps_pg import PG_CENSUS

    sealed = {f"loom.{t.table}": t for t in boot.sealed_tables()}
    for name in sorted(PG_CENSUS):
        table = name.removeprefix("pg:")
        columns = await _pg_columns(conn, table)
        if not columns:
            continue
        where = (
            "t.org = ANY($1::text[])" if "org" in columns else "to_jsonb(t)::text LIKE '%fg:fg-%'"
        )
        args: list[Any] = [scan.orgs] if "org" in columns else []
        if scan.rung:
            scopes = scan.scoped(name)
            if not scopes:
                continue
            if "org" in columns:
                where, args = _pg_scope(scopes, columns)
        if table in sealed:
            await _pg_sealed(conn, scan, sealed[table], where, args)
            continue
        for r in await conn.fetch(
            f"SELECT to_jsonb(t)::text AS j FROM {table} t WHERE {where}", *args
        ):
            data = json.loads(r["j"])
            if '"enc":' in r["j"]:
                scan.snap.unreadable.append(f"pg:{table} {_ident(data)}")
            scan.row("pg", f"pg:{table}", data)
            if table == "loom.memory_vector_stage" and scan.in_scope(data):
                scan.snap.vectors.append(
                    oracle.VectorRow(
                        "pg",
                        f"pg:{table}",
                        _scope(data),
                        str(data.get("memory_id", "")),
                        int(data.get("version") or 0),
                    )
                )


async def _pg_columns(conn: Any, table: str) -> set[str]:
    schema, name = table.split(".", 1)
    rows = await conn.fetch(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = $1 AND table_name = $2",
        schema,
        name,
    )
    return {r["column_name"] for r in rows}


async def _pg_sealed(conn: Any, scan: Scan, t: Any, where: str, args: list[Any]) -> None:
    """A sealed table's rows, each opened under its content key. A row whose key is gone
    counts as erased, so it is read for its scope columns alone."""
    from server.core import idempotency, seal
    from server.knowledge.domain import sealed_documents
    from server.memory.domain import sealed_memory

    if t.table == "idempotency":
        rows = await conn.fetch(
            f"SELECT to_jsonb(t) AS r, t.{t.column} AS s FROM loom.{t.table} t WHERE {where}", *args
        )
        claims = [(str(_j(r["r"])["org"]), str(_j(r["r"])["key_hash"])) for r in rows]
        # The answer keys as the server reads them, with no key made where one is missing.
        keys = await idempotency._answer_keys(conn, sorted(set(claims)))
        pairs: list[tuple[Any, Any]] = [(r, keys.get(c)) for r, c in zip(rows, claims, strict=True)]
    else:
        if t.key_ref is sealed_memory.key_ref:
            key = sealed_memory.key_sql("t")
        elif t.key_ref is sealed_documents.key_ref:
            key = sealed_documents.key_sql("t")
        else:
            scan.snap.unreadable.append(f"pg:loom.{t.table}: a sealed table the gate cannot open")
            return
        rows = await conn.fetch(
            f"SELECT to_jsonb(t) AS r, {t.column} AS s, {key} AS k"
            f" FROM loom.{t.table} t WHERE {where}",
            *args,
        )
        pairs = [(r, r["k"]) for r in rows]
    for r, content_key in pairs:
        data = _j(r["r"])
        stored = _j(r["s"])
        if isinstance(stored, dict) and seal.SEALED in stored and content_key is not None:
            data["opened"] = seal.open_fields(stored, bytes(content_key))
        scan.row("pg", f"pg:loom.{t.table}", data)


def _j(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _scope(data: Mapping[str, Any]) -> dict[str, str]:
    return {c: str(data[c]) for c in _SCOPE_COLUMNS if data.get(c) is not None}


def _ident(data: Mapping[str, Any]) -> str:
    return "/".join(str(data.get(c, "")) for c in _SCOPE_COLUMNS if c in data)


def _ch(port: int) -> Any:
    """A replica, Lite's engine or a hosted service, with the deployment's login, in TLS
    as Loom decides it (LOOM_CH_SECURE, or port 8443 when unset)."""
    from server.core.ch_target import ch_secure

    return clickhouse_connect.get_client(
        host=os.environ.get("LOOM_CH_HOST", "127.0.0.1"),
        port=port,
        username=os.environ["LOOM_CH_USER"],
        password=os.environ["LOOM_CH_PASSWORD"],
        database="loom",
        secure=ch_secure(),
    )


def _conditions(e: Mapping[str, Any], columns: Iterable[str]) -> list[tuple[str, Any]]:
    """An erasure's scope as (column, value or list of values) pairs, on the columns a table
    has; the org alone where the table has none of the scope's."""
    have = set(columns)
    pairs: list[tuple[str, Any]] = [("org", e["org"])]
    kind, value = e["scope_type"], e["value"]
    if kind == "user_id" and "user_id" in have:
        pairs.append(("user_id", value))
    elif kind == "namespace" and "namespace" in have:
        pairs.append(("namespace", value))
    elif kind == "namespace_list" and "namespace" in have:
        pairs.append(("namespace", list(json.loads(value))))
    elif kind == "session" and {"namespace", "session_id"} <= have:
        scope = json.loads(value)
        pairs += [("namespace", scope["namespace"]), ("session_id", scope["session_id"])]
    elif kind == "speaker" and "source_uri" in have and e.get("meetings"):
        pairs.append(("source_uri", list(e["meetings"])))
    return pairs


def _pg_scope(scopes: list[dict[str, Any]], columns: Iterable[str]) -> tuple[str, list[Any]]:
    args: list[Any] = []
    ors = []
    for e in scopes:
        ands = []
        for column, value in _conditions(e, columns):
            args.append(value)
            if isinstance(value, list):
                ands.append(f"t.{column} = ANY(${len(args)}::text[])")
            else:
                ands.append(f"t.{column} = ${len(args)}")
        ors.append("(" + " AND ".join(ands) + ")")
    return " OR ".join(ors), args


def _ch_scope(scopes: list[dict[str, Any]], columns: Iterable[str]) -> tuple[str, dict[str, Any]]:
    params: dict[str, Any] = {}
    ors = []
    for e in scopes:
        ands = []
        for column, value in _conditions(e, columns):
            name = f"p{len(params)}"
            params[name] = value
            kind = "Array(String)" if isinstance(value, list) else "String"
            op = "IN" if isinstance(value, list) else "="
            ands.append(f"`{column}` {op} {{{name}:{kind}}}")
        ors.append("(" + " AND ".join(ands) + ")")
    return " OR ".join(ors), params


def _text_columns(client: Any, table: str) -> tuple[list[str], list[str]]:
    """The columns a sentinel or a scope can sit in (every column but numbers, dates and
    vectors, which a scan as text would only make slow), and the time columns that say when
    a row was written."""
    db, name = table.split(".", 1)
    rows = client.query(
        "SELECT name, type FROM system.columns WHERE database = {db:String} AND table = {t:String}",
        parameters={"db": db, "t": name},
    ).result_rows
    text = [
        n
        for n, kind in rows
        if "String" in kind or "JSON" in kind or "Map(" in kind or "Enum" in kind or "UUID" in kind
    ]
    return text, [n for n, _ in rows if n in _TIME_COLUMNS]


def _ch_scan(port: int, replica: int, scan: Scan) -> None:
    from server.erasure.store.census import content_tables

    client = _ch(port)
    try:
        for table in sorted(t for t in content_tables() if not t.startswith("pg:")):
            scopes = scan.scoped(table) if scan.rung else []
            if scan.rung and not scopes:
                continue
            columns, times = _text_columns(client, table)
            if not columns:
                continue
            listed = ", ".join(f"`{c}`" for c in columns + times)
            row = f"formatRowNoNewline('JSONEachRow', {listed})"
            params: dict[str, Any] = {"orgs": scan.orgs}
            if "org" in columns and scopes:
                where, params = _ch_scope(scopes, columns)
                sql = f"SELECT {row} FROM {table} WHERE {where}"
            elif "org" in columns:
                sql = f"SELECT {row} FROM {table} WHERE org IN {{orgs:Array(String)}}"
            else:
                sql = f"SELECT {row} AS j FROM {table} WHERE position(j, 'fg:fg-') > 0"
            with client.query_row_block_stream(sql, parameters=params) as stream:
                for block in stream:
                    for (line,) in block:
                        scan.row(f"ch{replica}", table, json.loads(line))
        _ch_vectors(client, replica, scan)
    finally:
        client.close()


def _ch_vectors(client: Any, replica: int, scan: Scan) -> None:
    sql = (
        "SELECT org, namespace, agent, user_id, session_id, memory_key, version "
        "FROM loom.memory_embeddings WHERE org IN {orgs:Array(String)}"
    )
    with client.query_row_block_stream(sql, parameters={"orgs": scan.scan_orgs}) as stream:
        for block in stream:
            for org, ns, agent, user, session, key, version in block:
                row = {
                    "org": org,
                    "namespace": ns,
                    "agent": agent,
                    "user_id": user,
                    "session_id": session,
                }
                if scan.in_scope(row):
                    row["memory_key"] = key
                    scan.snap.vectors.append(
                        oracle.VectorRow(
                            f"ch{replica}", "loom.memory_embeddings", row, "", int(version)
                        )
                    )


_PARTS = "(org, namespace) IN {parts:Array(Tuple(String, String))}"


def _heads(
    port: int, orgs: list[str], parts: Parts | None = None
) -> tuple[dict[Any, Any], dict[Any, Any], dict[Any, Any]]:
    """One replica's memory heads, search documents and document heads, FINAL: every one
    of `orgs`, or at a rung those of the partitions whose sums differ (`parts`)."""
    params: dict[str, Any] = {"orgs": orgs}
    memory = docs_where = "org IN {orgs:Array(String)}"
    if parts is not None:
        if not parts.memory and not parts.documents:
            return {}, {}, {}
        memory, docs_where = _PARTS, _PARTS.replace("parts", "doc_parts")
        # A partition list never empty, so ClickHouse reads it as the type declared.
        params = {
            "parts": sorted(parts.memory) or [("", "")],
            "doc_parts": sorted(parts.documents) or [("", "")],
        }
    client = _ch(port)
    try:
        heads = {
            tuple(r[:6]): (str(r[6]), int(r[7]), bool(r[8]))
            for r in client.query(
                "SELECT org, namespace, agent, user_id, session_id, memory_key,"
                " toString(memory_id),"
                " version, status = 'tombstoned' OR tombstoned_at IS NOT NULL"
                f" FROM loom.memory FINAL WHERE {memory}",
                parameters=params,
            ).result_rows
        }
        embeddings = {
            tuple(r[:6]): (int(r[6]), int(r[7]))
            for r in client.query(
                "SELECT org, namespace, agent, user_id, session_id, memory_key, max(version),"
                " argMax(embedding_dim, version) FROM loom.memory_embeddings FINAL"
                f" WHERE {memory} GROUP BY 1, 2, 3, 4, 5, 6",
                parameters=params,
            ).result_rows
        }
        docs = {
            (r[0], r[1], r[2]): int(r[3])
            for r in client.query(
                "SELECT org, namespace, source_uri, max(version) FROM loom.documents FINAL"
                f" WHERE {docs_where} GROUP BY 1, 2, 3",
                parameters=params,
            ).result_rows
        }
    finally:
        client.close()
    return heads, embeddings, docs


def _sync(port: int) -> None:
    """The replica at `port` synced: each table `_heads` reads holds every entry of its
    log. A table not synced within _SYNC_S, such as one whose queue the self-check's plant
    stopped, is read as it is, and the comparison names what it lacks."""
    from server.core.ch_errors import TIMEOUT_EXCEEDED_CODE, error_code

    client = _ch(port)
    try:
        for table in _HEAD_TABLES:
            try:
                client.command(
                    f"SYSTEM SYNC REPLICA {table}", settings={"receive_timeout": _SYNC_S}
                )
            except DatabaseError as e:
                if error_code(e) != TIMEOUT_EXCEEDED_CODE:
                    raise
    finally:
        client.close()


def _read_heads(
    snap: oracle.Snapshot,
    ports: list[int],
    orgs: list[str],
    parts: Parts | None = None,
    *,
    sync: bool = False,
) -> None:
    """Each replica's heads into `snap`, read back to back; with `sync`, each replica past
    the first synced before its read, so it holds every row the first held."""
    for n, port in enumerate(ports):
        if sync and n:
            _sync(port)
        heads, embeddings, docs = _heads(port, orgs, parts)
        snap.ch_heads.append(heads)
        snap.ch_embeddings.append(embeddings)
        snap.ch_docs.append(docs)


# -- partition sums at a hosted rung --------------------------------------------------------

# A head's text, the same in both stores: the rest of its key, its memory_id, its version
# and whether it is tombstoned. Each store sums the first 64 bits of the text's MD5 over a
# partition (org, namespace) modulo 2^64, beside the count: Postgres has no cityHash64,
# and both have MD5. A live head's search document has the text of its key and version:
# Postgres's from the head, ClickHouse's from the newest search document with a vector of
# each live memory row, so the sums differ where a document is missing, older or empty.
_PG_MEMORY_TEXT = (
    "concat_ws(E'\\x1f', agent, user_id, session_id, memory_key, memory_id::text,"
    " version::text, CASE WHEN coalesce(row->>'status' = 'tombstoned'"
    " OR row->>'tombstoned_at' IS NOT NULL, false) THEN '1' ELSE '0' END)"
)
_CH_MEMORY_TEXT = (
    "concat(agent, '\\x1f', user_id, '\\x1f', session_id, '\\x1f', memory_key, '\\x1f',"
    " toString(memory_id), '\\x1f', toString(version), '\\x1f',"
    " if(status = 'tombstoned' OR tombstoned_at IS NOT NULL, '1', '0'))"
)
_PG_SEARCH_TEXT = "concat_ws(E'\\x1f', agent, user_id, session_id, memory_key, version::text)"
_CH_SEARCH_TEXT = (
    "concat(agent, '\\x1f', user_id, '\\x1f', session_id, '\\x1f', memory_key, '\\x1f',"
    " if(dim > 0, toString(v), ''))"
)
_PG_LIVE = "NOT coalesce(row->>'status' = 'tombstoned' OR row->>'tombstoned_at' IS NOT NULL, false)"
_PG_DOCUMENT_TEXT = "concat_ws(E'\\x1f', source_uri, version::text)"
_CH_DOCUMENT_TEXT = "concat(source_uri, '\\x1f', toString(v))"
_MOD = 1 << 64


def _pg_sum(text: str) -> str:
    signed = f"('x' || substr(md5({text}), 1, 16))::bit(64)::bigint::numeric"
    return f"(sum(({signed} + {_MOD}) % {_MOD}) % {_MOD})::text"


def _ch_sum(text: str) -> str:
    return f"sumWithOverflow(reinterpretAsUInt64(reverse(substring(MD5({text}), 1, 8))))"


class Parts:
    """The partitions whose sums differ between the stores, each with what differs: the
    memory heads, the live heads' search documents or the document heads. R reads the
    first two kinds' partitions key by key in loom.memory and its search documents, the
    third's in loom.documents."""

    def __init__(self) -> None:
        self.differ: set[tuple[str, str, str]] = set()

    @property
    def memory(self) -> set[tuple[str, str]]:
        return {(o, n) for kind, o, n in self.differ if kind != "documents"}

    @property
    def documents(self) -> set[tuple[str, str]]:
        return {(o, n) for kind, o, n in self.differ if kind == "documents"}


async def _pg_sums(conn: Any, orgs: list[str]) -> dict[tuple[str, str, str], tuple[int, int]]:
    out: dict[tuple[str, str, str], tuple[int, int]] = {}
    for kind, sql in (
        (
            "memory",
            f"SELECT org, namespace, count(*) AS n, {_pg_sum(_PG_MEMORY_TEXT)} AS h"
            " FROM loom.memory_current WHERE org = ANY($1::text[]) GROUP BY 1, 2",
        ),
        (
            "search documents",
            f"SELECT org, namespace, count(*) AS n, {_pg_sum(_PG_SEARCH_TEXT)} AS h"
            f" FROM loom.memory_current WHERE org = ANY($1::text[]) AND {_PG_LIVE}"
            " GROUP BY 1, 2",
        ),
        (
            "documents",
            "SELECT org, namespace, count(*) AS n,"
            f" {_pg_sum(_PG_DOCUMENT_TEXT)} AS h"
            " FROM loom.knowledge_heads WHERE org = ANY($1::text[]) GROUP BY 1, 2",
        ),
    ):
        for r in await conn.fetch(sql, orgs):
            out[(kind, r["org"], r["namespace"])] = (int(r["n"]), int(r["h"]))
    return out


def _ch_sums(port: int, orgs: list[str]) -> dict[tuple[str, str, str], tuple[int, int]]:
    client = _ch(port)
    out: dict[tuple[str, str, str], tuple[int, int]] = {}
    try:
        for kind, sql in (
            (
                "memory",
                f"SELECT org, namespace, count(), {_ch_sum(_CH_MEMORY_TEXT)}"
                " FROM loom.memory FINAL WHERE org IN {orgs:Array(String)} GROUP BY 1, 2",
            ),
            (
                "search documents",
                f"SELECT org, namespace, count(), {_ch_sum(_CH_SEARCH_TEXT)}"
                " FROM (SELECT org, namespace, agent, user_id, session_id, memory_key"
                " FROM loom.memory FINAL WHERE org IN {orgs:Array(String)}"
                " AND NOT (status = 'tombstoned' OR tombstoned_at IS NOT NULL)) AS m"
                " LEFT JOIN (SELECT org, namespace, agent, user_id, session_id, memory_key,"
                " max(version) AS v, argMax(embedding_dim, version) AS dim"
                " FROM loom.memory_embeddings FINAL WHERE org IN {orgs:Array(String)}"
                " GROUP BY 1, 2, 3, 4, 5, 6) AS e"
                " USING (org, namespace, agent, user_id, session_id, memory_key)"
                " GROUP BY org, namespace",
            ),
            (
                "documents",
                "SELECT org, namespace, count(),"
                f" {_ch_sum(_CH_DOCUMENT_TEXT)}"
                " FROM (SELECT org, namespace, source_uri, max(version) AS v"
                " FROM loom.documents FINAL WHERE org IN {orgs:Array(String)}"
                " GROUP BY 1, 2, 3) GROUP BY 1, 2",
            ),
        ):
            for org, ns, n, h in client.query(sql, parameters={"orgs": orgs}).result_rows:
                out[(kind, org, ns)] = (int(n), int(h))
    finally:
        client.close()
    return out


async def _differing(conn: Any, ports: Iterable[int], orgs: list[str]) -> Parts:
    """Each store's count and sum per partition of the gate's orgs; the partitions where
    any replica's differ from Postgres's."""
    pg_sums = await _pg_sums(conn, orgs)
    parts = Parts()
    for port in ports:
        ch_sums = _ch_sums(port, orgs)
        parts.differ |= {
            k for k in pg_sums.keys() | ch_sums.keys() if pg_sums.get(k) != ch_sums.get(k)
        }
    return parts


async def _memory_heads(
    conn: Any, where: str, args: list[Any]
) -> dict[oracle.Ident, tuple[str, int, bool]]:
    rows = await conn.fetch(
        "SELECT org, namespace, agent, user_id, session_id, memory_key, memory_id::text AS id,"
        " version, (row->>'status' = 'tombstoned' OR row->>'tombstoned_at' IS NOT NULL) AS gone"
        f" FROM loom.memory_current WHERE {where}",
        *args,
    )
    key = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
    return {tuple(r[c] for c in key): (r["id"], int(r["version"]), bool(r["gone"])) for r in rows}


async def _pg_heads(conn: Any, scan: Scan, parts: Parts | None = None) -> None:
    """The Postgres heads of the gate's orgs, or at a rung of the partitions in `parts` and,
    by key, of the keys in `scan.keys`."""
    where, args = "org = ANY($1::text[])", [scan.orgs]
    doc_args = args
    if parts is not None:
        where = "(org, namespace) IN (SELECT * FROM unnest($1::text[], $2::text[]))"
        args = [[o for o, _ in sorted(parts.memory)], [n for _, n in sorted(parts.memory)]]
        doc_args = [
            [o for o, _ in sorted(parts.documents)],
            [n for _, n in sorted(parts.documents)],
        ]
    scan.snap.pg_heads = await _memory_heads(conn, where, args)
    if scan.keys:
        scan.snap.key_heads = await _memory_heads(
            conn,
            "(org, namespace, agent, user_id, session_id, memory_key) IN (SELECT * FROM"
            " unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::text[], $6::text[]))",
            [list(column) for column in zip(*scan.keys, strict=True)],
        )
    for r in await conn.fetch(
        f"SELECT org, namespace, source_uri, version FROM loom.knowledge_heads WHERE {where}",
        *doc_args,
    ):
        scan.snap.pg_docs[(r["org"], r["namespace"], r["source_uri"])] = int(r["version"])
    scan.snap.markers = int(
        await conn.fetchval(
            "SELECT count(*) FROM loom.memory_unconfirmed WHERE org = ANY($1::text[])", scan.orgs
        )
    )


async def _mirrors(conn: Any, ports: Iterable[int], scan: Scan) -> None:
    """Each security mirror's head rows against its ClickHouse table on every replica,
    compared on the columns both hold that are not times."""
    from server.core import pg_code_repos, pg_registry

    for mirror, columns in (
        (pg_registry.MIRROR, pg_registry.COLUMNS),
        (pg_code_repos.MIRROR, pg_code_repos.COLUMNS),
    ):
        names = [c for c, kind in columns if "Date" not in kind and "Float" not in kind]
        pg_rows = await conn.fetch(
            f"SELECT org, namespace FROM {mirror.table} WHERE org = ANY($1::text[])", scan.orgs
        )
        keys: list[tuple[str, ...]] = sorted({(r["org"], r["namespace"]) for r in pg_rows})
        want = _keyed(await mirror.read(conn, keys) if keys else [], names)
        for replica, port in enumerate(ports, start=1):
            client = _ch(port)
            try:
                listed = ", ".join(f"`{c}`" for c in names)
                got_rows = client.query(
                    f"SELECT {listed} FROM {mirror.table} FINAL"
                    " WHERE org IN {orgs:Array(String)}",
                    parameters={"orgs": scan.orgs},
                ).named_results()
                got = _keyed(list(got_rows), names)
            finally:
                client.close()
            for key in sorted(want.keys() | got.keys()):
                if want.get(key) != got.get(key):
                    scan.snap.mirror_mismatches.append(
                        f"{mirror.table} {'/'.join(key)} on replica {replica}: "
                        f"Postgres {want.get(key)}, ClickHouse {got.get(key)}"
                    )


def _keyed(rows: Iterable[Mapping[str, Any]], names: list[str]) -> dict[tuple[str, str], list[str]]:
    out: dict[tuple[str, str], list[str]] = {}
    for r in rows:
        out.setdefault((str(r["org"]), str(r["namespace"])), []).append(
            json.dumps([_plain(r.get(c)) for c in names], default=str)
        )
    return {k: sorted(v) for k, v in out.items()}


def _plain(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return sorted(str(v) for v in value)
    if isinstance(value, bool):
        return int(value)
    return value


async def _residue(scan: Scan) -> None:
    """The census of each quiet scope, as a saga's verify counts it."""
    from server.erasure.store import census
    from tests.integration._stores import stores

    async with stores() as ch:
        for e in scan.scopes:
            if e.get("contended") or e["scope_type"] == "speaker":
                continue
            counts = await census.residue_census(e["org"], e["scope_type"], e["value"], ch=ch)
            scan.snap.residue[str(e["id"])] = {t: n for t, n in counts.items() if n}


async def snapshot(payload: Mapping[str, Any]) -> dict[str, Any]:
    from server.erasure.store.census import census_tables
    from server.settings import settings

    scan = Scan(payload)
    ports = payload["ch_ports"]
    # With one store the scan reads ClickHouse alone.
    two_stores = payload["two_stores"]
    parts: Parts | None = None
    if two_stores:
        conn = await asyncpg.connect(settings.pg_dsn)
        try:
            if scan.rung:
                parts = await _differing(conn, ports, scan.orgs)
                scan.snap.keyed = sorted(f"{kind} {org}/{ns}" for kind, org, ns in parts.differ)
            await _pg_heads(conn, scan, parts)
            await _pg_scan(conn, scan)
            await _mirrors(conn, ports, scan)
        finally:
            await conn.close()
    # Each replica's heads, for R: against Postgres's under its authority (one hosted
    # service at a rung), against each other's on two replicas with one store, read again
    # while they differ. With one store I1 reads replica 1's heads too, on Lite as well.
    if two_stores:
        _read_heads(scan.snap, ports, scan.orgs, parts)
    else:
        oracle.settle(scan.snap, lambda snap: _read_heads(snap, ports, scan.orgs, sync=True))
    for replica, port in enumerate(ports, start=1):
        _ch_scan(port, replica, scan)
    await _residue(scan)
    scan.snap.census = {
        s: census_tables(s)
        for s in ("user_id", "namespace", "namespace_list", "session", "speaker")
    }
    return dump(scan.snap)


def dump(snap: oracle.Snapshot) -> dict[str, Any]:
    """A Snapshot as JSON: tuple keys joined by NUL, sets as sorted lists."""

    def keyed(d: Mapping[Any, Any]) -> dict[str, Any]:
        return {"\0".join(k): v for k, v in d.items()}

    return {
        "pg_heads": keyed(snap.pg_heads),
        "ch_heads": [keyed(d) for d in snap.ch_heads],
        "ch_embeddings": [keyed(d) for d in snap.ch_embeddings],
        "pg_docs": keyed(snap.pg_docs),
        "ch_docs": [keyed(d) for d in snap.ch_docs],
        "mirror_mismatches": snap.mirror_mismatches,
        "present": sorted(snap.present),
        "finds": [f.__dict__ for f in snap.finds],
        "vectors": [v.__dict__ for v in snap.vectors],
        "unreadable": snap.unreadable,
        "residue": snap.residue,
        "census": snap.census,
        "markers": snap.markers,
        "keyed": snap.keyed,
        "key_heads": keyed(snap.key_heads),
    }


def load(data: Mapping[str, Any]) -> oracle.Snapshot:
    def keyed(d: Mapping[str, Any], value: Any = tuple) -> dict[Any, Any]:
        return {tuple(k.split("\0")): value(v) for k, v in d.items()}

    return oracle.Snapshot(
        pg_heads=keyed(data["pg_heads"]),
        ch_heads=[keyed(d) for d in data["ch_heads"]],
        ch_embeddings=[keyed(d) for d in data["ch_embeddings"]],
        pg_docs=keyed(data["pg_docs"], int),
        ch_docs=[keyed(d, int) for d in data["ch_docs"]],
        mirror_mismatches=list(data["mirror_mismatches"]),
        present=set(data["present"]),
        finds=[oracle.Find(**f) for f in data["finds"]],
        vectors=[oracle.VectorRow(**v) for v in data["vectors"]],
        unreadable=list(data["unreadable"]),
        residue=dict(data["residue"]),
        census=dict(data["census"]),
        markers=int(data["markers"]),
        keyed=list(data.get("keyed", ())),
        key_heads=keyed(data["key_heads"]),
    )


# -- the self-check's plants ----------------------------------------------------------------


def _delete_rows(client: Any, ident: list[str], wait: int = 2) -> None:
    """One memory key's rows deleted from ClickHouse, waited for on every replica (`wait`
    2) or on the one `client` reaches (1)."""
    where = (
        " AND ".join(f"{c} = {{{c}:String}}" for c in _SCOPE_COLUMNS[:5])
        + " AND memory_key = {memory_key:String}"
    )
    params = dict(zip((*_SCOPE_COLUMNS[:5], "memory_key"), ident, strict=True))
    client.command(
        f"DELETE FROM loom.memory WHERE {where}",
        parameters=params,
        settings={"lightweight_deletes_sync": wait},
    )


async def _plant_postgres(lost: list[str], scope: Mapping[str, str]) -> None:
    """The lost head moved, sealed, into the erased scope and the covered sentinel in
    loom.working_memory (`plant`)."""
    from server.memory.domain import sealed_memory
    from server.settings import settings

    head = "(org, namespace, agent, user_id, session_id, memory_key) = ($1, $2, $3, $4, $5, $6)"
    conn = await asyncpg.connect(settings.pg_dsn)
    try:
        async with conn.transaction():
            r = await conn.fetchrow(
                f"SELECT t.row AS s, {sealed_memory.key_sql('t')} AS k"
                f" FROM loom.memory_current t WHERE {head}",
                *lost,
            )
            key = bytes(r["k"])
            row = sealed_memory.open_row(_j(r["s"]), key) | {"value": scope["text"]}
            await conn.execute(
                "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id,"
                " memory_key, memory_id, version, seq, content_sha256, row)"
                " SELECT org, namespace, agent, $7, session_id, $8, memory_id, version, seq,"
                f" content_sha256, $9::jsonb FROM loom.memory_current WHERE {head}",
                *lost,
                scope["user_id"],
                SEALED_PLANT,
                json.dumps(sealed_memory.seal_row(row, key)),
            )
            await conn.execute(f"DELETE FROM loom.memory_current WHERE {head}", *lost)
        await conn.execute(
            "INSERT INTO loom.working_memory (org, namespace, agent, user_id, session_id,"
            " run_id, block_key, content, char_limit, created_at, updated_at, version)"
            " VALUES ($1, $2, 'fg', $3, '-', '-', 'planted', $4, 16384, now(), now(), 1)",
            scope["org"],
            scope["namespace"],
            scope["user_id"],
            scope["text"],
        )
    finally:
        await conn.close()


async def plant(payload: Mapping[str, Any]) -> None:
    """The defects the oracle must name, written behind Loom's back. Under the Postgres
    authority: a Postgres head moved off its key (I1, and R for the ClickHouse rows left
    without it) into the erased scope, its value the covered sentinel sealed under the
    memory's content key as a writer seals it (I2 in a sealed table); the covered sentinel
    in loom.working_memory (I2 in a plain Postgres table); and one key's ClickHouse rows
    deleted (R). Under ClickHouse alone, one key's rows deleted (I1), on replica 1 alone
    where there are two (R): replica 2 stops applying loom.memory's log first. In each, the
    covered sentinel in ClickHouse's loom.memory (I2)."""
    lost, scope, ports = payload["lost"], payload["scope"], payload["ch_ports"]
    two_stores = payload["two_stores"]
    if two_stores:
        await _plant_postgres(lost, scope)
    client = _ch(ports[0])
    try:
        if two_stores:
            _delete_rows(client, payload["unsent"])
        elif len(ports) > 1:
            other = _ch(ports[1])
            try:
                other.command("SYSTEM STOP REPLICATION QUEUES loom.memory")
            finally:
                other.close()
            _delete_rows(client, lost, wait=1)
        else:
            _delete_rows(client, lost)
        client.insert(
            "loom.memory",
            [
                [
                    scope["org"],
                    scope["namespace"],
                    "fg",
                    scope["user_id"],
                    "-",
                    "planted",
                    scope["text"],
                ]
            ],
            column_names=[
                "org",
                "namespace",
                "agent",
                "user_id",
                "session_id",
                "memory_key",
                "value",
            ],
        )
    finally:
        client.close()


async def directory(payload: Mapping[str, Any]) -> dict[str, Any]:
    from scripts.gates.testsupport.fault_gate import directory_cases

    return await directory_cases.run(payload)


COMMANDS = {
    "facts": facts,
    "meetings": meetings,
    "snapshot": snapshot,
    "plant": plant,
    "directory": directory,
}


def main(argv: list[str]) -> int:
    from server.wiring import wire

    wire()  # as every Loom entry point does before it writes
    command, src, dst = argv
    payload = json.loads(Path(src).read_text())
    result = COMMANDS[command](payload)
    if asyncio.iscoroutine(result):
        result = asyncio.run(result)
    Path(dst).write_text(json.dumps(result, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
