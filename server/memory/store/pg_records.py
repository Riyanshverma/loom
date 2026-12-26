"""The active keyed records under the Postgres authority (`loom.records`, with their field
rows in `loom.record_fields`), and the `record.publish` jobs that carry a records commit's
rows to the ClickHouse projection. The tables, the payload's layout and why a conflict row
is split by side are in docs/architecture/storage-layout.md, "Other heads".

Every writer of a key takes the key's record lock (`pg.RECORD_LOCK_KEY`) for its
transaction: a purge of a key's heads and an erasure's page take it too, so a write commits
before them, and its job is deleted, scrubbed or fenced with the rest, or after them, and
finds no head of the removed records to fold.

A record write holds its job from the commit that inserts it (`jobs.enqueue_held`), sends
it before it answers and then deletes it (`server.memory.app.record_publish.send_held`); a
send that fails leaves the job to the publish loop. The first boot's copy of the heads and
their reconcile after a restore are in `records_copy`.
"""

from __future__ import annotations

import json
import math
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from datetime import datetime
from typing import Any, NamedTuple
from uuid import UUID

from server.core import governance_journal, jobs, label_scope, pg
from server.core.datetimes import as_aware_utc, naive_utc_now_seconds, to_naive_utc
from server.memory.domain.decision_schema import REF_FIELDS
from server.memory.domain.record_kinds import KINDS, NON_DECISION_KINDS
from server.memory.domain.temporal_sql import LIVE_STATUSES
from server.memory.store.rows import next_version
from server.settings import settings

KIND = "record.publish"
RECORDS = "loom.memory_records"
FIELDS = "loom.memory_record_fields"
CONFLICTS = "loom.memory_record_conflicts"

# A float that is not finite, which jsonb refuses as a number, and a time, which jsonb has
# no type for: each as text in an object under its tag, so any column decodes alone.
_FLOAT = "$loom_float"
_TIME = "$loom_time"
# A conflict row's half that holds the prior record's value, kept under the prior record's
# entry, with the columns that pair it with the rest of its row.
_PRIOR_HALF = ("prior_value", "prior_memory_id")
_PAIRED_BY = ("incoming_record_id", "field_name")
# A record row's and a conflict row's class ride beside the rows of their entry, one a row
# in its order (`record_classes`, `conflict_classes`), not in the rows: a publisher joins
# many jobs' rows in one insert, which refuses rows of different columns, and a build that
# predates the column decodes rows without it. A row with no class beside it decodes with
# the one it holds (an older build's restamp row), else ''.
_CLASS = "source_class"
_ENTRY_CLASSES = {"records": "record_classes", "conflicts": "conflict_classes"}


class Head(NamedTuple):
    """A head as a redaction or the decision purge reads it."""

    schema_name: str
    memory_key: str
    record_id: str
    memory_id: str | None
    version: int
    record_json: str


def _encoded(row: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for col, val in row.items():
        if isinstance(val, datetime):
            out[col] = {_TIME: to_naive_utc(val).isoformat()}
        elif isinstance(val, float) and not math.isfinite(val):
            out[col] = {_FLOAT: str(val)}  # 'nan', 'inf' or '-inf'
        elif isinstance(val, UUID):
            out[col] = str(val)
        else:
            out[col] = pg.keep_text(val)
    return out


def _decoded(stored: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for col, val in stored.items():
        if isinstance(val, dict) and set(val) == {_FLOAT}:
            out[col] = float(val[_FLOAT])
        elif isinstance(val, dict) and set(val) == {_TIME}:
            out[col] = datetime.fromisoformat(val[_TIME])
        else:
            out[col] = pg.restore_text(val)
    return out


def encode_payload(
    records: Iterable[Mapping[str, Any]],
    fields: Iterable[Mapping[str, Any]] = (),
    conflicts: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """A `record.publish` job's payload: the `memory_records` rows a commit wrote (a
    superseded or retired version and the new record), the new record's field rows and
    its conflict rows, each value encoded for jsonb (text Postgres cannot store with
    `pg.keep_text`, a float that is not finite and a time under their tags). A field or
    conflict row naming a record that `records` does not hold is a ValueError."""
    entries: dict[str, dict[str, Any]] = {}
    memories: dict[str, dict[str, dict[str, Any]]] = {}
    for row in records:
        rid = str(row["record_id"])
        if rid not in entries:
            entries[rid] = {}
            by_user = memories.setdefault(str(row["namespace"]), {})
            by_user.setdefault(str(row["user_id"]), {})[rid] = entries[rid]
        _put_classed(entries[rid], "records", row)
    for row in fields:
        _entry(entries, row["record_id"], "field").setdefault("fields", []).append(_encoded(row))
    for row in conflicts:
        rest = {col: val for col, val in row.items() if col not in _PRIOR_HALF}
        prior = {col: row[col] for col in (*_PAIRED_BY, *_PRIOR_HALF)}
        incoming = _entry(entries, row["incoming_record_id"], "conflict")
        held = _entry(entries, row["prior_record_id"], "conflict")
        _put_classed(incoming, "conflicts", rest)
        held.setdefault("priors", []).append(_encoded(prior))
    return {"memories": memories}


def _put_classed(entry: dict[str, Any], key: str, row: Mapping[str, Any]) -> None:
    """`row` under the entry's `key` without its class, which goes in its place beside."""
    entry.setdefault(key, []).append(_encoded({c: v for c, v in row.items() if c != _CLASS}))
    entry.setdefault(_ENTRY_CLASSES[key], []).append(str(row.get(_CLASS) or ""))


def _classed(entry: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    """The rows under the entry's `key`, decoded, each with its class: the one beside it,
    else the one a row of an older build's restamp holds (its rows are `SELECT *`), else
    ''."""
    classes = entry.get(_ENTRY_CLASSES[key], ())
    rows = [_decoded(r) for r in entry.get(key, ())]
    for i, row in enumerate(rows):
        row[_CLASS] = classes[i] if i < len(classes) else str(row.get(_CLASS) or "")
    return rows


def _entry(entries: dict[str, dict[str, Any]], record_id: Any, kind: str) -> dict[str, Any]:
    entry = entries.get(str(record_id))
    if entry is None:
        raise ValueError(f"a {kind} row names record {record_id}, whose row the payload lacks")
    return entry


def decode_payload(
    payload: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """`encode_payload`'s rows back, as they insert: the records, the fields, and each
    conflict row whose two halves the payload still holds."""
    records: list[dict[str, Any]] = []
    fields: list[dict[str, Any]] = []
    halves: list[dict[str, Any]] = []
    priors: dict[tuple[str, str], dict[str, Any]] = {}
    for by_user in payload.get("memories", {}).values():
        for by_id in by_user.values():
            for entry in by_id.values():
                records += _classed(entry, "records")
                fields += [_decoded(r) for r in entry.get("fields", ())]
                halves += _classed(entry, "conflicts")
                for prior in map(_decoded, entry.get("priors", ())):
                    priors[(str(prior["incoming_record_id"]), str(prior["field_name"]))] = prior
    conflicts = []
    for half in halves:
        held = priors.get((str(half["incoming_record_id"]), str(half["field_name"])))
        if held is not None:
            conflicts.append(half | {col: held[col] for col in _PRIOR_HALF})
    return records, fields, conflicts


async def publish_rows(
    batch: Sequence[jobs.Job], page: int
) -> AsyncIterator[tuple[str, list[dict[str, Any]]]]:
    """The rows the jobs carry, `page` at a time: the records, then their fields, then
    their conflicts, the order in which a record write inserts them. A resend collapses:
    each projection keeps one row a version."""
    records: list[dict[str, Any]] = []
    fields: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    for job in batch:
        r, f, c = decode_payload(job.payload)
        records += r
        fields += f
        conflicts += c
    for table, rows in ((RECORDS, records), (FIELDS, fields), (CONFLICTS, conflicts)):
        for start in range(0, len(rows), page):
            yield table, rows[start : start + page]


async def lock_keys(conn: Any, org: str, namespace: str, keys: Iterable[tuple[str, str]]) -> None:
    """The record locks of the namespace's (schema, key) pairs, to the end of `conn`'s
    transaction, in the order `pg.LOCK_RECORD_KEYS` takes them whatever the order given."""
    pairs = list(keys)
    names = [namespace] * len(pairs)
    await conn.execute(
        pg.LOCK_RECORD_KEYS, org, names, [s for s, _ in pairs], [k for _, k in pairs]
    )


def _storable(*values: Any) -> bool:
    return not pg.unstorable(list(values))


def _storable_only(values: Iterable[str]) -> list[str]:
    """The values Postgres can store: one it cannot is in no row, so it is left out
    rather than costing the others their read."""
    return [v for v in values if not pg.unstorable(v)]


def _schema_arm(column: str, schemas: Sequence[str] | None, args: list[Any]) -> str:
    """The condition keeping `schemas`, bound as the next of `args`; '' for every schema
    (None)."""
    if schemas is None:
        return ""
    args.append(list(schemas))
    return f" AND {column} = ANY(${len(args)}::text[])"


async def writer_heads(
    org: str,
    namespace: str,
    keys: Sequence[str],
    schemas: Sequence[str] | None,
    writer: tuple[str, str, str],
) -> list[Head]:
    """The heads of `keys` under `schemas` (None: any schema) that `writer` (agent,
    user_id, session_id) wrote. A value Postgres cannot store finds none, as no row holds
    it."""
    keys = _storable_only(keys)
    if schemas is not None:
        schemas = _storable_only(schemas)
    if not keys or schemas == [] or not _storable(org, namespace, list(writer)):
        return []
    args: list[Any] = [org, namespace, keys, *writer]
    rows = await pg.fetch(
        "SELECT schema_name, memory_key, record_id::text AS record_id, "
        "memory_id::text AS memory_id, version, record_json FROM loom.records "
        "WHERE org = $1 AND namespace = $2 AND memory_key = ANY($3::text[]) "
        "AND identity_agent = $4 AND user_id = $5 AND session_id = $6"
        + _schema_arm("schema_name", schemas, args),
        *args,
    )
    return [Head(**r) for r in rows]


async def pending_records(
    org: str,
    namespace: str,
    keys: Sequence[str],
    schemas: Sequence[str] | None,
    writer: tuple[str, str, str],
) -> list[dict[str, Any]]:
    """The `memory_records` rows of `keys` under `schemas` (None: any schema) that `writer`
    wrote and that the namespace's ready and running `record.publish` jobs still owe
    ClickHouse, decoded: a record whose send failed is in no ClickHouse table yet. Read
    through the namespace's jobs (`jobs_by_namespace`); a finished job's rows have landed or
    were cancelled."""
    keys = _storable_only(keys)
    if schemas is not None:
        schemas = _storable_only(schemas)
    if not keys or schemas == [] or not _storable(org, namespace, list(writer)):
        return []
    agent, user_id, session_id = writer
    args: list[Any] = [org, namespace, KIND, keys, user_id, agent, session_id]
    rows = await pg.fetch(
        "SELECT r.value AS row FROM loom.jobs j, "
        "jsonb_each(j.payload #> ARRAY['memories', $2::text, $5::text]) AS e, "
        "jsonb_array_elements(e.value->'records') AS r "
        "WHERE j.org = $1 AND j.namespace = $2 AND j.kind = $3 "
        "AND j.state IN ('ready', 'running') "
        "AND r.value->>'memory_key' = ANY($4::text[]) "
        "AND r.value->>'identity_agent' = $6 AND r.value->>'session_id' = $7"
        + _schema_arm("r.value->>'schema_name'", schemas, args),
        *args,
    )
    return [_decoded(r["row"]) for r in rows]


async def purge_records(
    org: str, namespace: str, memory_key: str, record_ids: Sequence[str], schemas: Sequence[str]
) -> None:
    """A redaction's Postgres step, before its ClickHouse purges: under the key's record
    locks, the heads of `record_ids` deleted (their field rows with them) and their rows
    scrubbed from every job that carries them, in one transaction; then the wait for the
    runs of those jobs that may still send them (`pg.wait_out`)."""
    ids = sorted({UUID(r) for r in record_ids})
    schemas = _storable_only(schemas)
    if not ids or not schemas or not _storable(org, namespace, memory_key):
        return
    # A pooled transaction: one key's few records stay well inside its statement timeout.
    async with pg.transaction() as conn:
        await lock_keys(conn, org, namespace, [(s, memory_key) for s in schemas])
        await conn.execute(
            "DELETE FROM loom.records WHERE org = $1 AND namespace = $2 "
            "AND schema_name = ANY($3::text[]) AND memory_key = $4 AND record_id = ANY($5::uuid[])",
            org,
            namespace,
            schemas,
            memory_key,
            ids,
        )
        leases = await jobs.scrub_memories(conn, org, [(namespace, i) for i in ids])
    await pg.wait_out(leases)


async def record_ids_of(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    writer: tuple[str, str, str],
    schemas: Sequence[str] | None,
) -> dict[str, set[str]]:
    """The record ids of `writer`'s heads of `keys` under `schemas` (None: any schema) and
    of its rows of `keys` the namespace's pending `record.publish` jobs carry, by key."""
    out: dict[str, set[str]] = {}
    for head in await writer_heads(org, namespace, keys, schemas, writer):
        out.setdefault(head.memory_key, set()).add(head.record_id)
    for row in await pending_records(org, namespace, keys, schemas, writer):
        out.setdefault(str(row["memory_key"]), set()).add(str(row["record_id"]))
    return out


async def purge_writer_heads(
    org: str,
    namespace: str,
    keys: Sequence[str],
    record_ids: Iterable[str],
    *,
    writer: tuple[str, str, str],
    schemas: Sequence[str] | None,
) -> dict[str, set[str]]:
    """The decision purge's Postgres step for `writer`'s rows of `keys`, inside its fence:
    under each key's record lock, every head of the keys `writer` wrote under `schemas`
    deleted (their field rows with them), and `record_ids` and the deleted heads' ids
    scrubbed from every job that carries them, in one transaction; then the wait for those
    jobs' runs. With `schemas` None the transaction reads the schemas the writer's heads
    of the keys hold first; a head committed under another one since is the residue
    check's. Answers the deleted heads' record ids by key."""
    keys = _storable_only(keys)
    if not keys or not _storable(org, namespace, list(writer)):
        return {}
    # Its own session, with no statement timeout: a group locks and scrubs up to
    # `GROUP_KEYS` keys' rows, where a redaction's `purge_records` has one key's.
    async with pg.dedicated(session_class="long") as conn, conn.transaction():
        if schemas is None:
            held = await conn.fetch(
                "SELECT DISTINCT schema_name, memory_key FROM loom.records "
                "WHERE org = $1 AND namespace = $2 AND memory_key = ANY($3::text[]) "
                "AND identity_agent = $4 AND user_id = $5 AND session_id = $6",
                org,
                namespace,
                keys,
                *writer,
            )
            pairs = [(str(r["schema_name"]), str(r["memory_key"])) for r in held]
        else:
            pairs = [(s, k) for s in _storable_only(schemas) for k in keys]
        await lock_keys(conn, org, namespace, pairs)
        gone = await conn.fetch(
            "DELETE FROM loom.records WHERE org = $1 AND namespace = $2 "
            "AND (schema_name, memory_key) IN (SELECT * FROM unnest($3::text[], $4::text[])) "
            "AND identity_agent = $5 AND user_id = $6 AND session_id = $7 "
            "RETURNING memory_key, record_id::text AS rid",
            org,
            namespace,
            [s for s, _ in pairs],
            [k for _, k in pairs],
            *writer,
        )
        ids = {UUID(r) for r in record_ids} | {UUID(g["rid"]) for g in gone}
        leases = await jobs.scrub_memories(conn, org, [(namespace, i) for i in sorted(ids)])
    await pg.wait_out(leases)
    out: dict[str, set[str]] = {}
    for g in gone:
        out.setdefault(g["memory_key"], set()).add(g["rid"])
    return out


async def writer_head_keys(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    writer: tuple[str, str, str],
    schemas: Sequence[str] | None,
) -> set[str]:
    """Of `keys`, those with a head `writer` wrote under `schemas` (None: any schema): the
    purge's residue in Postgres."""
    return {h.memory_key for h in await writer_heads(org, namespace, keys, schemas, writer)}


# ---------------------------------------------------------------- heads and their rows

# The schemas whose key holds one head a writer: a requirement, hypothesis or experiment
# record is its writer's own (`records._own`). Every other schema's key holds one head,
# whoever wrote it (`records_one_a_key`, schemas/pg_migrations/130_record_writer_heads.sql).
PER_WRITER = frozenset(KINDS[kind].schema for kind in NON_DECISION_KINDS)

# A head's columns, as a write binds them and a read selects them; `source_class` is ''
# on a head a build before schemas/pg_migrations/164_record_source_class.sql wrote.
_HEAD = (
    "org",
    "namespace",
    "schema_name",
    "memory_key",
    "record_id",
    "schema_id",
    "memory_id",
    "identity_agent",
    "user_id",
    "session_id",
    "record_json",
    "valid_at",
    "valid_to",
    "created_at",
    "updated_at",
    "version",
    "source_class",
)
_IDS = frozenset({"record_id", "schema_id", "memory_id", "evidence_id"})
_HEAD_TIMES = ("valid_at", "valid_to", "created_at", "updated_at")
# A head's field row columns.
_FIELD = (
    "org",
    "namespace",
    "record_id",
    "field_name",
    "field_type",
    "value_string",
    "value_number",
    "value_bool",
    "value_state",
    "evidence_id",
)
_SELECT_HEAD = ", ".join(f"{c}::text AS {c}" if c in _IDS else c for c in _HEAD)
_SELECT_FIELD = ", ".join(f"{c}::text AS {c}" if c in _IDS else c for c in _FIELD[2:])
_INSERT_HEAD = (
    f"INSERT INTO loom.records ({', '.join(_HEAD)}) "
    f"VALUES ({', '.join(f'${i}' for i in range(1, len(_HEAD) + 1))})"
)
_INSERT_FIELDS = (
    f"INSERT INTO loom.record_fields ({', '.join(_FIELD)}) "
    f"VALUES ({', '.join(f'${i}' for i in range(1, len(_FIELD) + 1))})"
)
_KEY_HEADS = "org = $1 AND namespace = $2 AND schema_name = $3 AND memory_key = $4"
# One writer's head of a key, for a schema of `PER_WRITER`.
_OF_WRITER = " AND identity_agent = $5 AND user_id = $6 AND session_id = $7"
_FIELDS_OF = (
    f"SELECT {_SELECT_FIELD} FROM loom.record_fields "
    "WHERE org = $1 AND namespace = $2 AND record_id = $3::uuid ORDER BY field_name"
)
_DELETE_HEAD = "DELETE FROM loom.records WHERE org = $1 AND namespace = $2 AND record_id = $3::uuid"
# Whether the writer of head `r` has a live row of the kind at its key: what keeps its
# record.
_HEAD_WRITER_LIVE = (
    "EXISTS (SELECT 1 FROM loom.memory_current m WHERE m.org = r.org "
    "AND m.namespace = r.namespace AND m.memory_key = r.memory_key "
    "AND m.agent = r.identity_agent AND m.user_id = r.user_id AND m.session_id = r.session_id "
    "AND m.row->>'memory_type' = {kind} AND m.row->>'tombstoned_at' IS NULL{also})"
)
# The same for a write's writer ($4, $5, $6) at the key $3 and kind $7, before it has a
# head: `r` is a row of the bound values.
_LIVE_WRITER = (
    f"SELECT {_HEAD_WRITER_LIVE.format(kind='$7', also='')} FROM (SELECT $1::text AS org, "
    "$2::text AS namespace, $3::text AS memory_key, $4::text AS identity_agent, "
    "$5::text AS user_id, $6::text AS session_id) r"
)
# Whether the memory head of head `r`'s writer at its key is one the condition `{admits}`
# leaves out.
_WRITER_HIDDEN = (
    "EXISTS (SELECT 1 FROM loom.memory_current m WHERE m.org = r.org "
    "AND m.namespace = r.namespace AND m.agent = r.identity_agent AND m.user_id = r.user_id "
    "AND m.session_id = r.session_id AND m.memory_key = r.memory_key AND NOT {admits})"
)


async def _served(org: str, namespace: str, args: list[Any]) -> str:
    """The term that keeps a read of `namespace`'s heads (`r`) to those the request may
    read, its values appended to `args`. A head holds no label column: its record is a
    typed copy of its writer's memory row at the key, so it is left out when that row's
    head carries a removal the request's label scope leaves out
    (`label_scope.pg_namespaces`). '' when the scope leaves out no row of the namespace."""
    scope = await label_scope.scope(org, [namespace])
    if not scope.narrows:
        return ""
    admits = label_scope.pg_namespaces(scope, label_scope.binder(args), alias="m")
    return " AND NOT " + _WRITER_HIDDEN.format(admits=admits)


def head_key(row: Mapping[str, Any]) -> tuple[str, ...]:
    """What one head stands for, of `row` (a `memory_records` row or a head): its schema
    and key, and its writer (agent, user_id, session_id) for a schema of `PER_WRITER`."""
    key = (str(row["schema_name"]), str(row["memory_key"]))
    if key[0] not in PER_WRITER:
        return key
    return (*key, str(row["identity_agent"]), str(row["user_id"]), str(row["session_id"]))


def _of_writer(schema_name: str, writer: Sequence[str]) -> tuple[str, list[str]]:
    """The clause that keeps a read of a key's heads ($1 to $4) to `writer`'s, with its
    arguments, for a schema of `PER_WRITER`; none for another schema."""
    return (_OF_WRITER, list(writer)) if schema_name in PER_WRITER else ("", [])


class Prior(NamedTuple):
    """The head a record write replaces, as it reads it under the key's lock: its row as
    `memory_records` holds an active record, and its field rows."""

    record: dict[str, Any]
    fields: list[dict[str, Any]]


class Written(NamedTuple):
    """What a record write builds: the new record's `memory_records` row, its
    `memory_record_fields` rows and the conflict rows its fold found, and whatever else the
    writer made, returned to it as it is."""

    record: dict[str, Any]
    fields: list[dict[str, Any]]
    conflicts: list[dict[str, Any]]
    made: Any = None


def _record(row: Mapping[str, Any]) -> dict[str, Any]:
    """A head read back as `memory_records` holds an active record."""
    out = {c: row[c] for c in _HEAD}
    for c in _HEAD_TIMES:
        out[c] = to_naive_utc(out[c])
    out["version"] = int(out["version"])
    return out | {"status": "active", "tombstoned_at": None}


def _field(row: Mapping[str, Any]) -> dict[str, Any]:
    """A head's field row read back, `value_string` as the text it holds."""
    return {**dict(row), "value_string": json.loads(row["value_string"])}


def _head_values(record: Mapping[str, Any]) -> tuple[Any, ...]:
    """What `_INSERT_HEAD` binds for a `memory_records` row: its times to the second, as
    ClickHouse's DateTime keeps them."""
    out: list[Any] = []
    for c in _HEAD:
        val = record[c]
        if c in _HEAD_TIMES:
            val = None if val is None else as_aware_utc(to_naive_utc(val).replace(microsecond=0))
        elif c in _IDS:
            val = None if val is None else UUID(str(val))
        out.append(val)
    return tuple(out)


def _field_values(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """What `_INSERT_FIELDS` binds for a `memory_record_fields` row: its text as JSON."""
    out = {
        **{c: row[c] for c in ("org", "namespace", "field_name", "field_type", "value_state")},
        "record_id": UUID(str(row["record_id"])),
        "value_string": json.dumps(row.get("value_string") or ""),
        "value_number": float(row.get("value_number") or 0.0),
        "value_bool": bool(row.get("value_bool")),
        "evidence_id": None if row.get("evidence_id") is None else UUID(str(row["evidence_id"])),
    }
    return tuple(out[c] for c in _FIELD)


async def _put_head(conn: Any, row: Mapping[str, Any], fields: Sequence[Mapping[str, Any]]) -> None:
    await conn.execute(_INSERT_HEAD, *_head_values(row))
    if fields:
        await conn.executemany(_INSERT_FIELDS, [_field_values(f) for f in fields])


def close(
    record: Mapping[str, Any],
    *,
    status: str,
    close_at: datetime,
    version: int,
    now: datetime,
    tombstoned_at: datetime | None = None,
) -> dict[str, Any]:
    """`record`'s closed version as a supersede or a retirement copies it in ClickHouse
    (`records._COPY_ACTIVE_RECORDS`): its open validity closed at `close_at`, above both its
    own version and `version`, updated no earlier than `now`."""
    return {
        **record,
        "status": status,
        "valid_to": close_at if record["valid_to"] is None else record["valid_to"],
        "version": max(int(record["version"]) + 1, version),
        "updated_at": max(record["updated_at"], now),
        "tombstoned_at": tombstoned_at,
    }


def closed_now(record: Mapping[str, Any], status: str = "tombstoned") -> dict[str, Any]:
    """`record` closed now as `records.tombstone_kind_records` closes one: retired
    (`tombstoned`), or `superseded` by a decision that replaces it."""
    now = naive_utc_now_seconds()
    return close(
        record,
        status=status,
        close_at=now,
        version=next_version(),
        now=now,
        tombstoned_at=now if status == "tombstoned" else None,
    )


# ---------------------------------------------------------------- a rewrite in place

# The version each record of `$3` stands at in the namespace's open `record.publish` jobs
# (`$4` the kind): the highest row its entries carry, found through `job_memories`.
_PENDING_VERSIONS = """
SELECT m.memory_id::text AS rid, max((r.value->>'version')::bigint) AS version
FROM loom.job_memories m
JOIN loom.jobs j ON j.org = m.org AND j.id = m.job_id
CROSS JOIN LATERAL jsonb_array_elements(
    j.payload #> ARRAY['memories', m.namespace, m.user_id, m.memory_id::text, 'records']) AS r
WHERE m.org = $1 AND m.namespace = $2 AND m.memory_id = ANY($3::uuid[])
  AND j.kind = $4 AND j.state IN ('ready', 'running')
GROUP BY m.memory_id"""


def _held_half(half: str, side: str) -> str:
    """SQL: the conflict half `half` of a job's entry is one of an owner or decision maker
    ref ($5) whose `side` value holds one of the person keys $6, as
    `record_rewrites.conflict_holds` selects a row. A record write stores the value as the
    JSON of the record's ref, its JSON text. Each parse runs once the one before it is
    known to succeed, so a value of any other form, or a ref `jsonb` cannot hold (a name
    with a NUL), holds none and raises nothing: the census still counts the row the
    ClickHouse delete removed if a resend brings it back, and the next run deletes it."""
    text = f"({half}->>'{side}_value')"
    ref = f"({text}::jsonb #>> '{{}}')"
    keys = f"({ref}::jsonb -> 'keys')"
    return (
        f"coalesce({half}->>'field_name' = ANY($5::text[]) AND CASE"
        f" WHEN pg_input_is_valid({text}, 'jsonb') THEN CASE"
        f" WHEN pg_input_is_valid({ref}, 'jsonb')"
        f" THEN jsonb_typeof({keys}) = 'array' AND {keys} ?| $6::text[] END END, false)"
    )


# The open record jobs carrying record $3 of namespace $2, which the entry rewrite before it
# in the transaction locked: out of the record's entry, the conflict halves of an owner or
# decision maker ref whose value, the record's, holds one of the person keys (`_held_half`):
# those it holds as the incoming record (`conflicts`, with their classes beside, one a row
# in its order) and as the prior one (`priors`), so no resend inserts them.
_DROP_HELD_CONFLICTS = f"""
UPDATE loom.jobs j SET payload = jsonb_set(j.payload, e.path, e.entry || jsonb_build_object(
    'conflicts', (SELECT coalesce(jsonb_agg(c.v ORDER BY c.n), '[]'::jsonb)
        FROM jsonb_array_elements(coalesce(e.entry->'conflicts', '[]'::jsonb))
            WITH ORDINALITY AS c(v, n)
        WHERE NOT {_held_half("c.v", "incoming")}),
    'conflict_classes', (SELECT coalesce(jsonb_agg(k.v ORDER BY k.n), '[]'::jsonb)
        FROM jsonb_array_elements(coalesce(e.entry->'conflict_classes', '[]'::jsonb))
            WITH ORDINALITY AS k(v, n)
        WHERE NOT {_held_half("(e.entry->'conflicts'->(k.n::int - 1))", "incoming")}),
    'priors', (SELECT coalesce(jsonb_agg(p.v ORDER BY p.n), '[]'::jsonb)
        FROM jsonb_array_elements(coalesce(e.entry->'priors', '[]'::jsonb))
            WITH ORDINALITY AS p(v, n)
        WHERE NOT {_held_half("p.v", "prior")})))
FROM (
    SELECT m.job_id, ARRAY['memories', m.namespace, m.user_id, m.memory_id::text] AS path,
        o.payload #> ARRAY['memories', m.namespace, m.user_id, m.memory_id::text] AS entry
    FROM loom.job_memories m
    JOIN loom.jobs o ON o.org = m.org AND o.id = m.job_id
    WHERE m.org = $1 AND m.namespace = $2 AND m.memory_id = $3::uuid
      AND o.kind = $4 AND o.state IN ('ready', 'running')
) e
WHERE j.org = $1 AND j.id = e.job_id AND e.entry IS NOT NULL"""


def _active(row: Mapping[str, Any]) -> bool:
    return row["status"] == "active" and row["tombstoned_at"] is None


def _left(
    rows: Mapping[str, Mapping[str, Any]],
    held: Sequence[tuple[str, int]],
    heads: Mapping[tuple[str, ...], str],
    read_versions: Mapping[str, int],
    *,
    whole: bool,
) -> set[str]:
    """The records of `rows` a rewrite leaves: each the authority holds (`held`, the heads'
    and the pending jobs' record ids and versions) at another version than the one read,
    and a row made active while its head (`heads`, the record id of each head by
    `head_key`) is a record the rewrite does not take. With `whole` (the call sets a
    status) leaving one leaves them all."""
    left = {rid for rid, v in held if rid in rows and v != read_versions[rid]}
    for key, head_id in heads.items():
        if head_id not in rows or head_id in left:
            left |= {rid for rid, r in rows.items() if _active(r) and head_key(r) == key}
    return set(rows) if whole and left else left


class HeadRestamp(NamedTuple):
    """A record rewrite's Postgres step: the records it left, which ClickHouse must not
    take either, and the leases under which a run in flight may still send the old rows."""

    left: frozenset[str]
    leases: list[float]


async def restamp_heads(
    org: str,
    namespace: str,
    schema: str,
    memory_key: str,
    rows: Sequence[Mapping[str, Any]],
    fields: Mapping[str, Sequence[Mapping[str, Any]]],
    read_versions: Mapping[str, int],
    *,
    scrub: bool,
    whole: bool,
    conflict_keys: Collection[str] | None = None,
) -> HeadRestamp:
    """A record rewrite's Postgres step, before its ClickHouse insert, in one transaction
    under the key's record lock: each head of the key is rewritten from `rows` (the new
    `memory_records` rows, `fields` by record id), kept, deleted or swapped for the row
    made active in its place (its writer's, for a schema of `PER_WRITER`), a row made active
    where the key holds no head becomes its head, and the open `record.publish` jobs
    carrying a record take its new rows (with `scrub`, no conflicts, or with
    `conflict_keys` none of an owner or decision maker ref whose value holds one of these
    person keys, as the erasure form deletes them).

    It leaves a record the authority holds at another version than `read_versions` says,
    and a row made active while its head is a record the call does not rewrite: a newer
    write replaced what the call read. With `whole` (a status change), leaving one row
    leaves them all. Returns the records it left, and the leases under which a run may
    still send the old rows."""
    if not rows or not _storable(org, namespace, schema, memory_key):
        return HeadRestamp(frozenset(), [])
    by_id = {str(r["record_id"]): r for r in rows}
    with governance_journal.not_journalled("store.superseded"):
        async with pg.transaction() as conn:
            await lock_keys(conn, org, namespace, [(schema, memory_key)])
            found = await conn.fetch(
                f"SELECT {_SELECT_HEAD} FROM loom.records WHERE {_KEY_HEADS}",
                org,
                namespace,
                schema,
                memory_key,
            )
            pending = await conn.fetch(
                _PENDING_VERSIONS, org, namespace, [UUID(rid) for rid in sorted(by_id)], KIND
            )
            held = [(str(r["rid"]), int(r["version"])) for r in pending]
            held += [(h["record_id"], int(h["version"])) for h in found]
            heads = {head_key(h): h["record_id"] for h in found}
            left = _left(by_id, held, heads, read_versions, whole=whole)
            kept = {rid: r for rid, r in by_id.items() if rid not in left}
            for head_id in heads.values():
                if head_id in kept:
                    await conn.execute(_DELETE_HEAD, org, namespace, head_id)
            # Each kept row left active is its key's head, on a key that held none too: a
            # key whose head the call does not rewrite has no such row (`_left`).
            active = {head_key(r): r for r in kept.values() if _active(r)}
            for row in active.values():
                await _put_head(conn, row, fields.get(str(row["record_id"]), ()))
            leases: list[float] = []
            whole_drop = scrub and conflict_keys is None
            for rid, row in sorted(kept.items()):
                entry = encode_payload([row], fields.get(rid, ()))["memories"]
                leases += await jobs.rewrite_memory(
                    conn,
                    org,
                    KIND,
                    namespace,
                    UUID(rid),
                    entry[namespace][str(row["user_id"])][rid],
                    drop=("conflicts", "conflict_classes", "priors") if whole_drop else (),
                )
                if scrub and conflict_keys is not None:
                    await conn.execute(
                        _DROP_HELD_CONFLICTS,
                        org,
                        namespace,
                        UUID(rid),
                        KIND,
                        list(REF_FIELDS),
                        sorted(set(conflict_keys)),
                    )
    return HeadRestamp(frozenset(left), leases)


# ---------------------------------------------------------------- the record write


async def write(
    build: Callable[[Prior | None, int], Written],
    *,
    org: str,
    namespace: str,
    schema_name: str,
    memory_key: str,
    writer: tuple[str, str, str],
    close_at: datetime,
    now: datetime,
    retire_unless_live: bool = False,
) -> tuple[jobs.Job, Written, bool]:
    """Commit a keyed record write in one transaction under the key's record lock: draw
    the version, read the head it replaces (`writer`'s own for a schema of `PER_WRITER`)
    with its field rows, call `build(prior, version)`, and replace the head. The rows owed
    to ClickHouse go in a `record.publish` job the writer holds and sends. With
    `retire_unless_live`, a writer with no live row of the kind at the key gets no head and
    the job carries the record retired too. Returns the job, what `build` made and whether
    the record was retired; a lock wait past `pg_commit_lock_timeout_ms` answers a retryable
    503."""
    mine, by = _of_writer(schema_name, writer)
    with governance_journal.not_journalled("record.write"):
        async with pg.transaction() as conn:
            await pg.bound_lock_waits(conn)
            await lock_keys(conn, org, namespace, [(schema_name, memory_key)])
            version = next_version()
            head = await conn.fetchrow(
                f"SELECT {_SELECT_HEAD} FROM loom.records WHERE {_KEY_HEADS}{mine}",
                org,
                namespace,
                schema_name,
                memory_key,
                *by,
            )
            prior = None
            if head is not None:
                fields = await conn.fetch(_FIELDS_OF, org, namespace, head["record_id"])
                prior = Prior(_record(head), [_field(f) for f in fields])
            written = build(prior, version)
            records = []
            if prior is not None:
                await conn.execute(_DELETE_HEAD, org, namespace, head["record_id"])
                records.append(
                    close(
                        prior.record,
                        status="superseded",
                        close_at=close_at,
                        version=version,
                        now=now,
                    )
                )
            records.append(written.record)
            live = not retire_unless_live or await conn.fetchval(
                _LIVE_WRITER, org, namespace, memory_key, *writer, schema_name
            )
            if live:
                await _put_head(conn, written.record, written.fields)
            else:
                records.append(closed_now(written.record))
            payload = encode_payload(records, written.fields, written.conflicts)
            return await _held(conn, org, namespace, payload), written, not live


async def write_anonymous(written: Written) -> jobs.Job:
    """A record written with no key: no head, lock or fold, only the held `record.publish`
    job of its rows, which nothing supersedes."""
    payload = encode_payload([written.record], written.fields)
    async with pg.transaction() as conn:
        return await _held(conn, written.record["org"], written.record["namespace"], payload)


async def _held(conn: Any, org: str, namespace: str, payload: dict[str, Any]) -> jobs.Job:
    lease_s = float(settings.pg_publish_lease_seconds)
    return await jobs.enqueue_held(
        org, KIND, payload, namespace=namespace, lease_s=lease_s, conn=conn
    )


# ---------------------------------------------------------------- reads by key


def _times(row: Mapping[str, Any]) -> dict[str, Any]:
    """A Postgres row with its times as ClickHouse answers them: naive UTC."""
    return {k: to_naive_utc(v) if isinstance(v, datetime) else v for k, v in row.items()}


async def head(
    org: str,
    namespace: str,
    schema_name: str,
    memory_key: str,
    *,
    writer: tuple[str, str, str] | None = None,
) -> dict[str, Any] | None:
    """The key's newest head, only `writer`'s (agent, user_id, session_id) when it is
    given: its record id, memory id, JSON and write time, or None."""
    if not _storable(org, namespace, schema_name, memory_key, *(writer or ())):
        return None
    mine = _OF_WRITER if writer is not None else ""
    row = await pg.fetchrow(
        "SELECT record_id::text AS rid, memory_id::text AS mid, record_json, created_at "
        f"FROM loom.records WHERE {_KEY_HEADS}{mine} ORDER BY version DESC LIMIT 1",
        org,
        namespace,
        schema_name,
        memory_key,
        *(writer or ()),
    )
    return None if row is None else _times(row)


async def key_heads(org: str, keys: Sequence[tuple[str, str, str]]) -> list[dict[str, Any]]:
    """The newest head of each (namespace, schema_name, memory_key) of `keys`, across
    namespaces: its record id, writer, JSON and the class it stores (`source_class`, ''
    for a head an older build wrote). A key with none, or one Postgres cannot store, is
    absent."""
    wanted = sorted({k for k in keys if not pg.unstorable(list(k))})
    if not wanted or not _storable(org):
        return []
    rows = await pg.fetch(
        "SELECT DISTINCT ON (namespace, schema_name, memory_key) namespace, schema_name, "
        "memory_key, record_id::text AS rid, identity_agent, user_id, session_id, record_json, "
        "source_class FROM loom.records WHERE org = $1 AND (namespace, schema_name, memory_key) "
        "IN (SELECT * FROM unnest($2::text[], $3::text[], $4::text[])) "
        "ORDER BY namespace, schema_name, memory_key, version DESC",
        org,
        *([k[i] for k in wanted] for i in range(3)),
    )
    return [dict(r) for r in rows]


async def writer_records(
    org: str, namespace: str, schema_name: str, writers: Sequence[tuple[str, str, str, str]]
) -> list[dict[str, Any]]:
    """The heads of `schema_name` of `writers`, as (memory_key, agent, user_id,
    session_id), of those the request may read (`_served`); a writer with none, or one
    Postgres cannot store, is absent."""
    wanted = sorted({w for w in writers if not pg.unstorable(list(w))})
    if not wanted or not _storable(org, namespace, schema_name):
        return []
    args: list[Any] = [org, namespace, schema_name, *([w[i] for w in wanted] for i in range(4))]
    served = await _served(org, namespace, args)
    rows = await pg.fetch(
        "SELECT r.memory_key, r.identity_agent, r.user_id, r.session_id, "
        "r.record_id::text AS rid, r.record_json, r.created_at FROM loom.records r "
        "WHERE r.org = $1 AND r.namespace = $2 AND r.schema_name = $3 "
        "AND (r.memory_key, r.identity_agent, r.user_id, r.session_id) IN "
        f"(SELECT * FROM unnest($4::text[], $5::text[], $6::text[], $7::text[])){served}",
        *args,
    )
    return [_times(r) for r in rows]


async def head_writers(
    org: str, namespace: str, schema_name: str, keys: Sequence[str]
) -> list[tuple[str, str, str, str]]:
    """(memory_key, agent, user_id, session_id) of each head of `keys`."""
    keys = _storable_only(keys)
    if not keys or not _storable(org, namespace, schema_name):
        return []
    rows = await pg.fetch(
        "SELECT memory_key, identity_agent, user_id, session_id FROM loom.records "
        "WHERE org = $1 AND namespace = $2 AND schema_name = $3 AND memory_key = ANY($4::text[])",
        org,
        namespace,
        schema_name,
        keys,
    )
    return [(r["memory_key"], r["identity_agent"], r["user_id"], r["session_id"]) for r in rows]


async def live_writer_head(
    org: str, namespace: str, schema_name: str, memory_key: str
) -> dict[str, Any] | None:
    """The key's head while its writer has a live row of the schema's kind there: its
    writer, JSON and write time, or None."""
    if not _storable(org, namespace, schema_name, memory_key):
        return None
    live = _HEAD_WRITER_LIVE.format(kind="$3", also="")
    row = await pg.fetchrow(
        "SELECT r.identity_agent, r.user_id, r.session_id, r.record_json, r.created_at "
        "FROM loom.records r WHERE r.org = $1 AND r.namespace = $2 AND r.schema_name = $3 "
        f"AND r.memory_key = $4 AND {live} ORDER BY r.version DESC LIMIT 1",
        org,
        namespace,
        schema_name,
        memory_key,
    )
    return None if row is None else _times(row)


async def kind_heads(
    org: str, namespace: str, schema_name: str, keys: Sequence[str], *, tag: str
) -> list[dict[str, Any]]:
    """The heads of `keys` the request may read (`_served`), each with whether its
    writer's live row of the schema's kind carries `tag` (`proposed`)."""
    keys = _storable_only(keys)
    if not keys or not _storable(org, namespace, schema_name):
        return []
    tagged = _HEAD_WRITER_LIVE.format(kind="$3", also=" AND m.row->'tags' ? $5")
    args: list[Any] = [org, namespace, schema_name, keys, tag]
    served = await _served(org, namespace, args)
    rows = await pg.fetch(
        "SELECT r.memory_key, r.record_id::text AS rid, r.record_json, r.valid_at, "
        f"r.created_at, r.identity_agent, r.user_id, r.session_id, {tagged} AS proposed "
        "FROM loom.records r WHERE r.org = $1 AND r.namespace = $2 AND r.schema_name = $3 "
        f"AND r.memory_key = ANY($4::text[]){served}",
        *args,
    )
    return [_times(r) for r in rows]


async def heads_by_ids(
    org: str, namespace: str, record_ids: Sequence[str]
) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
    """The heads of `record_ids`, newest update first, as memory.record.query hydrates
    them, and their field states by record id. An id no head holds is not answered."""
    ids = _uuids(record_ids)
    if not ids or not _storable(org, namespace):
        return [], {}
    rows = await pg.fetch(
        "SELECT record_id::text AS rid, schema_name, memory_key, memory_id::text AS mid, "
        "record_json, valid_at, valid_to, updated_at, version::text AS version, source_class "
        "FROM loom.records WHERE org = $1 AND namespace = $2 AND record_id = ANY($3::uuid[]) "
        "ORDER BY updated_at DESC",
        org,
        namespace,
        ids,
    )
    states: dict[str, dict[str, str]] = {}
    if rows:
        found = await pg.fetch(
            "SELECT record_id::text AS rid, field_name, value_state FROM loom.record_fields "
            "WHERE org = $1 AND namespace = $2 AND record_id = ANY($3::uuid[])",
            org,
            namespace,
            [UUID(r["rid"]) for r in rows],
        )
        for f in found:
            states.setdefault(f["rid"], {})[f["field_name"]] = f["value_state"]
    return [_times(r) for r in rows], states


async def heads_of_pairs(
    org: str, namespace: str, schema_name: str, pairs: Iterable[tuple[str, str]]
) -> list[dict[str, Any]]:
    """The heads of the (memory_key, record_id) pairs whose key holds that record as a
    head, of those the request may read (`_served`): one read on the primary key."""
    wanted = {(k, r) for k, r in pairs if not pg.unstorable(k)}
    if not wanted or not _storable(org, namespace, schema_name):
        return []
    args: list[Any] = [org, namespace, schema_name, sorted({k for k, _ in wanted})]
    served = await _served(org, namespace, args)
    rows = await pg.fetch(
        "SELECT r.record_id::text AS rid, r.memory_key, r.record_json, r.valid_at, "
        "r.created_at, r.identity_agent, r.user_id, r.session_id FROM loom.records r "
        "WHERE r.org = $1 AND r.namespace = $2 AND r.schema_name = $3 "
        f"AND r.memory_key = ANY($4::text[]){served}",
        *args,
    )
    return [_times(r) for r in rows if (r["memory_key"], r["rid"]) in wanted]


async def current_records(
    org: str, namespace: str, schema_name: str, record_ids: Sequence[str]
) -> list[dict[str, Any]]:
    """Of `record_ids`, those a head holds: each id, its key and when it was made (its
    stated time, else its write time)."""
    ids = _uuids(record_ids)
    if not ids or not _storable(org, namespace, schema_name):
        return []
    rows = await pg.fetch(
        "SELECT record_id::text AS rec, memory_key, coalesce(valid_at, created_at) AS made "
        "FROM loom.records WHERE org = $1 AND namespace = $2 AND schema_name = $3 "
        "AND record_id = ANY($4::uuid[])",
        org,
        namespace,
        schema_name,
        ids,
    )
    return [_times(r) for r in rows]


async def namespaces_holding(
    org: str, schema_name: str, memory_key: str, *, limit: int
) -> list[str]:
    """The namespaces of `org` holding a head of the schema at `memory_key`, at most
    `limit`, in name order (the `records_decision_keys` index, for a decision)."""
    if not _storable(org, schema_name, memory_key):
        return []
    rows = await pg.fetch(
        "SELECT DISTINCT namespace FROM loom.records "
        "WHERE org = $1 AND schema_name = $2 AND memory_key = $3 ORDER BY namespace LIMIT $4",
        org,
        schema_name,
        memory_key,
        int(limit),
    )
    return [str(r["namespace"]) for r in rows]


def _uuids(values: Iterable[str]) -> list[UUID]:
    out = set()
    for v in values:
        try:
            out.add(UUID(str(v)))
        except ValueError:
            continue
    return sorted(out)


# ---------------------------------------------------------------- retirement


def _delete_orphan_heads_sql(standing: bool) -> str:
    """The delete of each head of the keys $4 whose writer has no live row of kind $5 there
    (with `standing`, no row that still stands: $6 its statuses), returning the head."""
    also = " AND coalesce(m.row->>'status', 'active') = ANY($6::text[])" if standing else ""
    live = _HEAD_WRITER_LIVE.format(kind="$5", also=also)
    returned = ", ".join(f"r.{c}::text AS {c}" if c in _IDS else f"r.{c}" for c in _HEAD)
    return (
        "DELETE FROM loom.records r WHERE r.org = $1 AND r.namespace = $2 "
        f"AND r.schema_name = $3 AND r.memory_key = ANY($4::text[]) AND NOT {live} "
        f"RETURNING {returned}"
    )


async def retire(
    org: str,
    namespace: str,
    *,
    kind: str,
    schema_name: str,
    keys: Sequence[str],
    status: str = "tombstoned",
    then: Callable[[Any], Awaitable[Any]] | None = None,
) -> jobs.Job | None:
    """Retire the records of rows of `kind` at `keys` in one transaction: under the keys'
    record locks, delete each head whose writer has no live row of the kind at its key
    (with `status` `superseded`, no row that still stands), put the closed versions in a
    held `record.publish` job, and run `then(conn)`. The test runs inside the delete, so a
    writer whose row and record commit first keeps its record. Returns the job to send,
    or None when no head went."""
    keys = sorted(set(_storable_only(keys)))  # Postgres holds no other key
    standing = status == "superseded"
    # A decision.record's supersede, or the publication of a deleted row.
    journal = (
        governance_journal.not_journalled("record.supersede")
        if standing
        else governance_journal.not_journalled("record.retire")
    )
    with journal:
        async with pg.transaction() as conn:
            job = None
            if keys and _storable(org, namespace):
                await lock_keys(conn, org, namespace, [(schema_name, k) for k in keys])
                gone = await conn.fetch(
                    _delete_orphan_heads_sql(standing),
                    org,
                    namespace,
                    schema_name,
                    keys,
                    kind,
                    *([list(LIVE_STATUSES)] if standing else []),
                )
                if gone:
                    payload = encode_payload([closed_now(_record(g), status) for g in gone])
                    job = await _held(conn, org, namespace, payload)
            if then is not None:
                await then(conn)
    return job
