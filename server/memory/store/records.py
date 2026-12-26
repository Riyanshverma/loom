"""Active typed records of loom.memory_records: reads, and the supersede and kind record
tombstone copies; the reads of a decision key's record history, of its rows inside a
read scope, of its writer's versions and of the namespaces holding it; and the decision
maker backfill's reads of the records whose maker is a given value.

Under the Postgres authority a keyed record's active version is its head
(`pg_records`): each read by key branches there at its entry, and only the scans and the
history stay ClickHouse reads."""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Literal, NamedTuple

from server.core import label_scope, naming, pg
from server.core.ch import late_send, start_guard, write_limit_s
from server.core.ch_params import chunks
from server.core.datetimes import naive_utc_now_seconds
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.decision_schema import PROPOSED_TAG, SCHEMA_NAME
from server.memory.domain.expire_reasons import ANONYMIZED_REASON, ANONYMIZED_SHA
from server.memory.domain.pr_block_select import KeyRowFacts
from server.memory.domain.record_kinds import ASSESSED_FIELDS, ASSESSMENT
from server.memory.domain.redaction_lineage import Version
from server.memory.domain.temporal_sql import served_status_sql
from server.memory.store import pg_records
from server.memory.store.sql import _SEQUENTIAL

# The active records of a schema.
_ACTIVE = """org = {org:String}
  AND namespace = {ns:String}
  AND schema_name = {schema:String}
  AND status = 'active'
  AND tombstoned_at IS NULL"""

# In a read that serves records, `/*label*/` is the request's label condition of the
# namespace, after FINAL or on each row a read resolved, and `/*key*/` its names alone, for
# a read before version resolution or of the field rows of records already admitted
# (`label_scope.fill`). The writes read every record (`_ACTIVE`).
_ACTIVE_SERVED = """org = {org:String}
  AND /*label*/
  AND schema_name = {schema:String}
  AND status = 'active'
  AND tombstoned_at IS NULL"""


# The FROM and WHERE every writer set below shares: each key's live rows of the kind whose
# records are read, whose type is the schema's name; in the write's own namespace, or in a
# read that serves records under the request's label condition.
_KIND_ROWS = """
    FROM loom.memory FINAL
    WHERE org = {org:String}
      AND memory_key IN {keys:Array(String)}
      AND memory_type = {schema:String}
      AND tombstoned_at IS NULL"""
_LIVE_KIND_ROWS = f"""{_KIND_ROWS}
      AND namespace = {{ns:String}}"""
_SERVED_KIND_ROWS = f"""{_KIND_ROWS}
      AND /*label*/"""

# Each key's identities with a live row of the kind under it.
_LIVE_WRITERS = f"""
    SELECT memory_key, agent, user_id, session_id{_LIVE_KIND_ROWS}
  """

# Each key's identities whose live decision row is tagged decision:proposed, of the rows
# the request's label condition admits.
_PROPOSED_WRITERS = f"""
    SELECT memory_key, agent, user_id, session_id{_SERVED_KIND_ROWS}
      AND has(tags, {{proposed:String}})
  """

# Each key's identities whose live row of the kind still stands (not superseded).
_STANDING_WRITERS = f"""
    SELECT memory_key, agent, user_id, session_id{_LIVE_KIND_ROWS}
      AND {served_status_sql(include_duplicates=True)}
  """

# Computed columns take new names: `AS status` would shadow the column in the WHERE.
_COPY_ACTIVE_RECORDS = f"""
INSERT INTO loom.memory_records
    (record_id, org, namespace, schema_id, schema_name, memory_key,
     memory_id, identity_agent, user_id, session_id, record_json,
     status, valid_at, valid_to, version, created_at, updated_at,
     tombstoned_at, input_namespaces, label_set_id, reach_removed, derived_from_run,
     source_class)
SELECT
    record_id, org, namespace, schema_id, schema_name, memory_key,
    memory_id, identity_agent, user_id, session_id, record_json,
    {{status:String}} AS new_status, valid_at,
    if(valid_to IS NULL, {{close:DateTime}}, valid_to) AS new_valid_to,
    greatest(version + 1, {{ver:UInt64}}) AS new_version, created_at,
    greatest(updated_at, {{now:DateTime}}) AS new_updated_at,
    {{tombstoned_at:Nullable(DateTime)}} AS new_tombstoned_at, input_namespaces, label_set_id,
    reach_removed, derived_from_run, source_class
FROM loom.memory_records FINAL
WHERE {_ACTIVE}"""

_CLOSE_ACTIVE_RECORD = f"""{_COPY_ACTIVE_RECORDS}
  AND memory_key = {{key:String}}"""

# One writer's records at a key, inside the sort-key prefix
# (org, namespace, schema_name, memory_key): a requirement, hypothesis or experiment record
# is its writer's alone.
_OF_WRITER = """
  AND identity_agent = {agent:String}
  AND user_id = {user_id:String}
  AND session_id = {session_id:String}"""

_CLOSE_ACTIVE_RECORD_OF = _CLOSE_ACTIVE_RECORD + _OF_WRITER


def _close_kind_records(writers: str) -> str:
    """Closes each key's record unless its writer is among `writers` under the key."""
    return f"""{_COPY_ACTIVE_RECORDS}
  AND memory_key IN {{keys:Array(String)}}
  AND (memory_key, identity_agent, user_id, session_id) NOT IN ({writers})
{_SEQUENTIAL}"""


# Retires each key's record unless its writer still has a live row of the kind under the key.
_TOMBSTONE_KIND_RECORDS = _close_kind_records(_LIVE_WRITERS)
# Supersedes it unless that row still stands: a superseded row keeps no record.
_SUPERSEDE_KIND_RECORDS = _close_kind_records(_STANDING_WRITERS)

# Either close against the writers whose heads the Postgres authority holds, read apart from
# the copy: only records below a version drawn before that read, and starting by `start_by`
# (server ms) like a carried insert, so it never lands after an erasure waited out its
# publisher.
_TOMBSTONE_KIND_RECORDS_EXCEPT_WRITERS = f"""{_COPY_ACTIVE_RECORDS}
  AND memory_key IN {{keys:Array(String)}}
  AND (memory_key, identity_agent, user_id, session_id)
      NOT IN {{live:Array(Tuple(String, String, String, String))}}
  AND version < {{ver:UInt64}}
  AND {start_guard("{start_by:Int64}")}
{_SEQUENTIAL}"""


def _live_writer_record(writers: str) -> str:
    """The newest active record whose writer is among `writers` under the key."""
    return f"""
SELECT identity_agent, user_id, session_id, record_json, created_at
FROM loom.memory_records FINAL
WHERE {_ACTIVE}
  AND memory_key IN {{keys:Array(String)}}
  AND (memory_key, identity_agent, user_id, session_id) IN {writers}
ORDER BY version DESC
LIMIT 1
{_SEQUENTIAL}"""


# The writers with a live decision row.
_LIVE_WRITER_RECORD = _live_writer_record(f"({_LIVE_WRITERS})")


# The key's newest active record; of one writer's records with `_OF_WRITER`.
def _active_record_row(writer: str = "") -> str:
    return f"""
SELECT toString(record_id) AS rid, toString(memory_id) AS mid, record_json, created_at
FROM loom.memory_records FINAL
WHERE {_ACTIVE}
  AND memory_key = {{key:String}}{writer}
ORDER BY version DESC
LIMIT 1"""


_ACTIVE_RECORD_ROW = _active_record_row()
_ACTIVE_RECORD_ROW_OF = _active_record_row(_OF_WRITER)

# The newest active record of one schema of each named writer at its key: two writes of
# one identity that race both close the older record and both insert, and `active_record`
# reads the newer. One row a writer, so `lim`, the number of writers bound, never cuts.
# `AS rid`, never `AS record_id`: the alias would shadow the column.
_ACTIVE_KIND_RECORDS = f"""
SELECT memory_key, identity_agent, user_id, session_id, toString(record_id) AS rid,
  record_json, created_at
FROM loom.memory_records FINAL
WHERE {_ACTIVE_SERVED}
  AND memory_key IN {{keys:Array(String)}}
  AND (memory_key, identity_agent, user_id, session_id)
      IN {{writers:Array(Tuple(String, String, String, String))}}
ORDER BY memory_key, identity_agent, user_id, session_id, version DESC
LIMIT 1 BY memory_key, identity_agent, user_id, session_id
LIMIT {{lim:UInt32}}"""

# Every active or superseded record of one schema of each named writer at its key, oldest
# first: what each wrote over time, at most `per` a writer (the newest kept). A record's
# versions are rows of one record id, so FINAL keeps each record's last status.
_KIND_RECORD_HISTORY = """
SELECT memory_key, identity_agent, user_id, session_id, toString(record_id) AS rid,
  record_json, created_at, toString(status) AS state, valid_at, valid_to, version
FROM loom.memory_records FINAL
WHERE org = {org:String} AND /*label*/ AND schema_name = {schema:String}
  AND status IN ('active', 'superseded') AND tombstoned_at IS NULL
  AND memory_key IN {keys:Array(String)}
  AND (memory_key, identity_agent, user_id, session_id)
      IN {writers:Array(Tuple(String, String, String, String))}
ORDER BY memory_key, identity_agent, user_id, session_id, created_at DESC
LIMIT {per:UInt32} BY memory_key, identity_agent, user_id, session_id
LIMIT {lim:UInt32}"""
# not a setting: the records of one writer at a key the history reads
KIND_RECORD_HISTORY_PER_WRITER = 200

# The active decision records of several keys, each with its version's id and whether
# its writer's live row records it as proposed: the stage is on the row, not the record.
# `AS rid`, never `AS record_id`: the alias would shadow the column.
_ACTIVE_DECISION_RECORDS = f"""
SELECT memory_key, toString(record_id) AS rid, record_json, valid_at, created_at,
  identity_agent, user_id, session_id,
  (memory_key, identity_agent, user_id, session_id) IN ({_PROPOSED_WRITERS}) AS proposed
FROM loom.memory_records FINAL
WHERE {_ACTIVE_SERVED}
  AND memory_key IN {{keys:Array(String)}}"""


# Decision record versions by (memory_key, record_id), active or superseded: a version a
# later write superseded is still the one an earlier answer wrote. A tombstoned version is
# gone. A key read on the sort key (org, namespace, schema_name, memory_key, record_id).
# `AS rid`, never `AS record_id`: the alias would shadow the column.
_DECISION_RECORD_VERSIONS = """
SELECT toString(record_id) AS rid, memory_key, record_json, valid_at, created_at,
  identity_agent, user_id, session_id
FROM loom.memory_records FINAL
WHERE org = {org:String}
  AND /*label*/
  AND schema_name = {schema:String}
  AND memory_key IN {keys:Array(String)}
  AND record_id IN {ids:Array(UUID)}
  AND status IN ('active', 'superseded')
  AND tombstoned_at IS NULL
LIMIT 1000"""

# Under Postgres, the versions the pairs name that no head holds, from the history: each
# record id's newest version (the row FINAL would keep), while it is active or superseded
# and not tombstoned. No FINAL: the sort key (org, namespace, schema_name, memory_key,
# record_id, version) bounds the read to the pairs. The newest version's columns travel in
# one tuple, so a NULL among them is kept.
_DECISION_HISTORY_VERSIONS = """
SELECT rid, memory_key, v.1 AS record_json, v.2 AS valid_at, v.3 AS created_at,
  v.4 AS identity_agent, v.5 AS user_id, v.6 AS session_id
FROM (
  SELECT namespace, toString(record_id) AS rid, memory_key,
    argMax((record_json, valid_at, created_at, identity_agent, user_id, session_id, status,
            tombstoned_at), version) AS v/*newest_label*/
  FROM loom.memory_record_versions
  WHERE org = {org:String}
    AND /*key*/
    AND schema_name = {schema:String}
    AND memory_key IN {keys:Array(String)}
    AND record_id IN {ids:Array(UUID)}
  GROUP BY namespace, record_id, memory_key
)
WHERE v.7 IN ('active', 'superseded') AND v.8 IS NULL AND /*label*/
LIMIT 1000"""


# Decision record versions read of one run at most, its newest: far above the 50 decisions
# a run serves at most and their revisions. Each run has its own share, so a busy run never
# cuts another run's records out of the read.
RUN_RECORDS_MAX = 1_000  # not a setting: the scale bound of one run's read

# The decision records the named runs wrote: their run-id field rows, read on the sort-key
# prefix (org, namespace, schema_name, field_name) plus the bloom index on value_string. A
# field row is written with its record and a revision mints a new record id, so the value
# is the record's run id. No FINAL: a field row read twice names the same pair, and the
# caller deduplicates the ids. `lim` holds every run's share, so only the share cuts.
_RUN_FIELD_ROWS = f"""
SELECT toString(record_id) AS rec, value_string AS rid
FROM loom.memory_record_fields
WHERE org = {{org:String}}
  AND /*key*/
  AND schema_name = {{schema:String}}
  AND field_name = 'run_id'
  AND value_string IN {{rids:Array(String)}}
ORDER BY created_at DESC
LIMIT {RUN_RECORDS_MAX} BY rid
LIMIT {{lim:UInt32}}"""

# Those records' keys, when each was made (`DecisionRecord.made_at`: the stated time, else
# the write time) and whether it is current. The PREWHERE names sort-key columns only, so
# FINAL still merges every version of a record and the state is its newest; it reads the
# record_id column of the namespace's decision records, the other columns only in granules
# holding a match, and never record_json. One row a record id, so `lim`, the number of ids
# bound, never cuts.
_RECORD_STATES = """
SELECT toString(record_id) AS rec, memory_key, ifNull(valid_at, created_at) AS made,
  status = 'active' AND tombstoned_at IS NULL AS current
FROM loom.memory_records FINAL
PREWHERE org = {org:String}
  AND /*key*/
  AND schema_name = {schema:String}
  AND record_id IN {ids:Array(UUID)}
WHERE /*label*/
LIMIT {lim:UInt32}"""

# Under Postgres, the keys of records no head holds and when each was made: every version of
# a record holds its key, and `made` is the newest version's. No FINAL: the label condition
# applies to the newest version's label columns, in the HAVING.
_DEPARTED_STATES = """
SELECT toString(record_id) AS rec, any(memory_key) AS memory_key,
  argMax(ifNull(valid_at, created_at), version) AS made, false AS current,
  namespace/*newest_label*/
FROM loom.memory_records
PREWHERE org = {org:String}
  AND /*key*/
  AND schema_name = {schema:String}
  AND record_id IN {ids:Array(UUID)}
GROUP BY namespace, record_id
HAVING /*label*/
LIMIT {lim:UInt32}"""

# The assessed fields of one record holding each experiment assessment id named, by the
# id's field rows (the sort-key prefix plus the bloom index on value_string) and then
# that record's rows. A closed or deleted record keeps its field rows until an erasure
# or redaction purges them, and every record holding an id holds the fields it was minted
# for (`records._with_assessment`), so one record an id tells them. A row an older
# build's erasure stamped keeps its value (`erasure/store/stamped.py`) and holds nothing.
# FINAL on both reads: a row written again (an insert retried) or one a newer version
# stamps is not yet merged away, and each record reads one row a field, so `lim`, the
# rows of one record an id, never cuts.
_ASSESSMENT_ROWS = f"""
SELECT toString(record_id) AS rec, field_name, value_string
FROM loom.memory_record_fields FINAL
WHERE org = {{org:String}}
  AND /*label*/
  AND schema_name = {{schema:String}}
  AND field_name IN {{names:Array(String)}}
  AND tombstoned_at IS NULL
  AND record_id IN (
    SELECT record_id
    FROM loom.memory_record_fields FINAL
    WHERE org = {{org:String}}
      AND /*key*/
      AND schema_name = {{schema:String}}
      AND field_name = '{ASSESSMENT}'
      AND value_string IN {{ids:Array(String)}}
      AND tombstoned_at IS NULL
    LIMIT 1 BY value_string
  )
LIMIT {{lim:UInt32}}"""

# Which of some records lie inside a read scope (`/*scope*/`, on the writer's identity),
# by the sort-key prefix and the record ids, as `_RECORD_STATES` reads them. No FINAL:
# every version of a record has its writer's identity.
_RECORDS_IN_SCOPE = """
SELECT DISTINCT toString(record_id) AS rec
FROM loom.memory_records
WHERE org = {org:String}
  AND /*key*/
  AND schema_name = {schema:String}
  AND record_id IN {recs:Array(UUID)}/*scope*/
LIMIT {lim:UInt32}"""


# Every record version of the keys, read as each record's latest row: the newest record
# and the ordinal a link names. The newest record is the active one, else the one said
# latest (its stated time, else its write time), then the one first written latest; its
# version is the one it was first written at, so a rewrite in place never moves it. The
# ordinal is the highest `revision` a record stores, else the record ids written at the
# key (one per decision.record or decision.outcome write). No FINAL: a version read twice
# is the same (record_id, version). No Nullable column is an argMax argument: argMax skips
# a NULL one. The names alone prune the versions (`/*key*/`); the label condition applies
# to the newest record's label columns once the key is resolved (`/*label*/`), so a hidden
# newest record hides the key and never brings back the record before it. Each level
# selects those columns only while the condition reads them (`/*newest_label*/`).
_DECISION_RECORD_HISTORY = """
SELECT memory_key,
  if(max(revision) > 0, max(revision), count()) AS ordinal,
  argMax(first_version, newest) AS newest_version,
  argMax(rec_json, newest) AS newest_json,
  argMax(rec_at, newest) AS newest_at,
  argMax(rec_uid, newest) AS newest_user_id,
  argMax(rec_sid, newest) AS newest_session_id,
  namespace/*newest_label:newest*/
FROM (
  SELECT namespace, memory_key, record_id,
    argMax(record_json, version) AS rec_json,
    argMax(created_at, version) AS rec_at,
    argMax(user_id, version) AS rec_uid,
    argMax(session_id, version) AS rec_sid,
    min(version) AS first_version,
    JSONExtractUInt(rec_json, 'revision') AS revision,
    (argMax(status = 'active' AND tombstoned_at IS NULL, version),
     argMax(ifNull(valid_at, created_at), version), first_version) AS newest/*newest_label*/
  FROM loom.memory_record_versions
  WHERE org = {org:String}
    AND /*key*/
    AND schema_name = {schema:String}
    AND memory_key IN {keys:Array(String)}
  GROUP BY namespace, memory_key, record_id)
GROUP BY namespace, memory_key
HAVING /*label*/"""

# The tail both reads of the decision rows of keys inside a read scope share, after the
# columns each selects: the rows, deleted ones included, and whether each is live now as
# the upstream rule reads one (`server.memory.domain.upstream.alive`: standing, its stated
# end not passed, its expiry not passed unless the expiry demotes it, and not the shell an
# `anonymize` expiry leaves, which keeps its status and clears its expiry).
_SCOPED_DECISION_ROWS = f"""
  tombstoned_at IS NULL AND {served_status_sql()}
    AND (valid_to IS NULL OR valid_to > now())
    AND (expires_at IS NULL OR expires_at > now() OR on_expire = 'demote')
    AND NOT (toStringCutToZero(content_sha256) = {{anon_sha:String}}
             AND startsWith(redaction_reason, {{anon_reason:String}})) AS live
FROM loom.memory FINAL
WHERE org = {{org:String}}
  AND /*label*/
  AND memory_key IN {{keys:Array(String)}}
  AND memory_type = {{schema:String}}/*scope*/"""

# Who may know of each key, and who wrote each row's newest version.
_DECISION_ROWS_IN_SCOPE = f"""
SELECT memory_key, user_id, session_id, actor, version,{_SCOPED_DECISION_ROWS}"""

# A slice's rows at most: a PR block reads its runs' keys (50 a run) and those its sent
# block names, with a row for each identity that wrote one. A slice that reaches it is
# refused whole (`RowsCutError`), so which rows the bound would keep does not matter.
KEY_ROW_FACTS_LIMIT = 2_000  # not a setting: the scale bound of one slice's read

# What keeps each row from a public text (its identity, scope tags and sensitivity), and
# the files it names.
_KEY_ROW_FACTS = f"""
SELECT memory_key, agent, user_id, session_id, tags, sensitivity, files,{_SCOPED_DECISION_ROWS}
LIMIT {KEY_ROW_FACTS_LIMIT}"""

# The namespaces holding an active record at one key: the candidates of a bare key's
# namespace hint. The org prefix of the sort key, then the `record_memory_bloom` index on
# the key.
_NAMESPACES_HOLDING = """
SELECT DISTINCT namespace
FROM loom.memory_records FINAL
WHERE org = {org:String}
  AND /*label*/
  AND schema_name = {schema:String}
  AND memory_key = {key:String}
  AND status = 'active'
  AND tombstoned_at IS NULL
ORDER BY namespace
LIMIT {lim:UInt32}"""


class ActiveRecord(NamedTuple):
    """The key's newest active record, as the record write's fold reads it; read under a
    target and its derived shadow (`active_records_of_key`), with the name it is stored
    under, its version, the label columns a request's label scope tests it by and the
    class it stores ('' for none, which the fold reads as copied)."""

    record_id: str
    memory_id: str | None
    record_json: str
    created_at: datetime
    namespace: str = ""
    version: int = 0
    input_namespaces: tuple[str, ...] = ()
    label_set_id: int = 0
    reach_removed: tuple[str, ...] = ()
    source_class: str = ""


class DecisionRecord(NamedTuple):
    """An active decision record of one key, the id of its version; `proposed` when its
    writer's live row is tagged decision:proposed."""

    memory_key: str
    record_json: str
    created_at: datetime
    proposed: bool
    record_id: str
    identity: tuple[str, str, str]  # the writer's (agent, user_id, session_id)
    # When the decision took effect, as its writer stated it (a mined meeting decision:
    # when its outcome was said); None when no time was stated.
    valid_at: datetime | None = None

    @property
    def made_at(self) -> datetime:
        """When the decision was made: its stated time, else when it was recorded."""
        return self.valid_at or self.created_at


class KindRecord(NamedTuple):
    """One writer's record of a kind at a key."""

    memory_key: str
    identity: tuple[str, str, str]  # the writer's (agent, user_id, session_id)
    record_id: str
    record_json: str
    created_at: datetime
    status: str = "active"
    # When it took effect as its writer stated it, and when a later record closed it.
    valid_at: datetime | None = None
    valid_to: datetime | None = None
    # The stored version read: a rewrite of the record names it (`RecordChange`).
    version: int = 0


class WriterRecord(NamedTuple):
    """An active decision record with the identity that wrote it."""

    agent: str
    user_id: str
    session_id: str
    record_json: str
    created_at: datetime


class RecordHistory(NamedTuple):
    """Every record version at one decision key."""

    # The key's revision: the highest `revision` a record stores, else the record ids
    # written at the key.
    ordinal: int
    # The newest record's JSON, whatever its status: the active record, else the one said
    # latest, then the one first written latest.
    newest_json: str
    newest_at: datetime  # that record's created_at
    newest_user_id: str  # the user_id and session_id that wrote that record
    newest_session_id: str
    newest_version: int  # the version that record was first written at


class ScopedRow(NamedTuple):
    """A decision row inside a read scope."""

    user_id: str
    session_id: str
    actor: str  # the writer of the row's newest version
    version: int  # that version
    live: bool  # alive now, as the upstream rule reads a row (`upstream.alive`)


def _writer(identity: tuple[str, str, str] | None) -> dict[str, str]:
    """The `_OF_WRITER` parameters of `identity`; none for a key-wide statement."""
    if identity is None:
        return {}
    agent, user_id, session_id = identity
    return {"agent": agent, "user_id": user_id, "session_id": session_id}


async def supersede_active_record(
    org: str,
    namespace: str,
    schema_name: str,
    memory_key: str,
    *,
    close_at: datetime,
    version: int,
    now: datetime,
    identity: tuple[str, str, str] | None = None,
    ch: _CHClient | None = None,
) -> None:
    """Close the key's active records ahead of a new one written at `version`: only those
    of the writer `identity` (agent, user_id, session_id) when it is given."""
    ch = ch or _default_client()
    await ch.execute(
        _CLOSE_ACTIVE_RECORD if identity is None else _CLOSE_ACTIVE_RECORD_OF,
        params={
            "org": org,
            "ns": namespace,
            "schema": schema_name,
            "key": memory_key,
            "status": "superseded",
            "close": close_at,
            "ver": version,
            "now": now,
            "tombstoned_at": None,
            **_writer(identity),
        },
    )


async def tombstone_kind_records(
    org: str,
    namespace: str,
    keys: list[str],
    *,
    schema: str,
    version: int,
    ch: _CHClient | None = None,
    live: list[tuple[str, str, str, str]] | None = None,
    status: Literal["tombstoned", "superseded"] = "tombstoned",
) -> None:
    """Close each key's active record of `schema`, a kind's (`record_kinds.KINDS`),
    unless its writer still has a live row of that kind there, in one statement, stamping
    the closed `valid_to` with the current time. Every record under the schema's name is
    the kind's, whoever registered the schema and whoever deleted the row. `tombstoned` (a
    delete) stamps `tombstoned_at` too; `superseded` (decision.record `supersedes`) closes
    it as a newer record does, and counts a writer's row as live only while it stands, so
    the writer of a superseded row keeps no record.

    Under Postgres a record is retired by deleting its head (`pg_records.retire`), and this
    copy runs only in a reconcile after a ClickHouse restore (`restore_backlog`): it closes
    each projection record whose writer holds no head of the key (`live` when the caller
    read them), only those below `version`."""
    ch = ch or _default_client()
    now = naive_utc_now_seconds()
    superseding = status == "superseded"
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "schema": schema,
        "keys": keys,
        "status": status,
        "close": now,
        "ver": version,
        "now": now,
        "tombstoned_at": None if superseding else now,
    }
    if not pg.enabled():
        sql = _SUPERSEDE_KIND_RECORDS if superseding else _TOMBSTONE_KIND_RECORDS
        await ch.execute(sql, params=params)
        return
    from server.core import rmt_carry

    if live is None:
        live = await pg_records.head_writers(org, namespace, schema, keys)
    params["live"] = live
    params["start_by"] = round(await rmt_carry.measured_send_deadline(ch) * 1000)
    try:
        await ch.execute(
            _TOMBSTONE_KIND_RECORDS_EXCEPT_WRITERS,
            params=params,
            # Bounded as `pg.insert_bound_s` counts it, a zero write timeout included.
            settings={"max_execution_time": write_limit_s()},
        )
    except Exception as e:
        late = late_send(e, "a kind record retirement")
        if late is None:
            raise
        raise late from None


async def active_record(
    org: str,
    namespace: str,
    schema_name: str,
    memory_key: str,
    *,
    identity: tuple[str, str, str] | None = None,
    ch: _CHClient | None = None,
) -> ActiveRecord | None:
    """The key's newest active record, or None; only the writer `identity`'s (agent,
    user_id, session_id) when it is given. Under Postgres its head."""
    if pg.enabled():
        head = await pg_records.head(org, namespace, schema_name, memory_key, writer=identity)
        if head is None:
            return None
        return ActiveRecord(head["rid"], head["mid"], head["record_json"], head["created_at"])
    ch = ch or _default_client()
    row = await ch.query_one(
        _ACTIVE_RECORD_ROW if identity is None else _ACTIVE_RECORD_ROW_OF,
        params={
            "org": org,
            "ns": namespace,
            "schema": schema_name,
            "key": memory_key,
            **_writer(identity),
        },
    )
    if row is None:
        return None
    return ActiveRecord(row["rid"], row["mid"], row["record_json"], row["created_at"])


# The newest active record of each (namespace, schema_name, memory_key) of `keys`, on the
# sort key after `org`. `AS rid`: the alias would shadow the column.
_KEY_HEADS = """
SELECT namespace, schema_name, memory_key, toString(record_id) AS rid,
       identity_agent, user_id, session_id, record_json, source_class
FROM loom.memory_records FINAL
WHERE org = {org:String}
  AND (namespace, schema_name, memory_key) IN {keys:Array(Tuple(String, String, String))}
  AND status = 'active'
  AND tombstoned_at IS NULL
ORDER BY namespace, schema_name, memory_key, version DESC
LIMIT 1 BY namespace, schema_name, memory_key"""


async def key_heads(
    org: str, keys: Sequence[tuple[str, str, str]], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The newest active record of each (namespace, schema_name, memory_key) of `keys`:
    its key, record id (`rid`), writer, JSON and the class it stores (`source_class`, ''
    for a record an older build wrote); a key with none is absent. Under Postgres its
    head. The keys go in parts of `ch_params.chunks`, each one keyed read."""
    if pg.enabled():
        return await pg_records.key_heads(org, keys)
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = []
    for part in chunks(sorted(set(keys))):
        rows += await ch.query_all(_KEY_HEADS, params={"org": org, "keys": part})
    return rows


# The key's newest active record under each of a target and its derived shadow, whatever
# a request's label scope admits: the pair a record write compares against and
# supersedes across both names.
_ACTIVE_RECORDS_OF_KEY = f"""
SELECT namespace, toString(record_id) AS rid, toString(memory_id) AS mid, record_json,
       created_at, version, input_namespaces, label_set_id, reach_removed, source_class
FROM loom.memory_records FINAL
WHERE org = {{org:String}}
  AND namespace IN {{names:Array(String)}}
  AND schema_name = {{schema:String}}
  AND memory_key = {{key:String}}
  AND status = 'active'
  AND tombstoned_at IS NULL/*writer*/
ORDER BY namespace, version DESC
LIMIT 1 BY namespace
{_SEQUENTIAL}"""


async def active_records_of_key(
    org: str,
    namespace: str,
    schema_name: str,
    memory_key: str,
    *,
    identity: tuple[str, str, str] | None = None,
    ch: _CHClient | None = None,
) -> list[ActiveRecord]:
    """The key's newest active record under `namespace`'s target and under the target's
    derived shadow (only the writer `identity`'s when it is given), read current; the
    caller judges each by the request's label scope. On ClickHouse alone: under Postgres
    a record write reads the key's head in its own transaction (`pg_records.write`)."""
    names = naming.key_names(namespace)
    ch = ch or _default_client()
    sql = _ACTIVE_RECORDS_OF_KEY.replace("/*writer*/", _OF_WRITER if identity else "")
    params = {"org": org, "names": names, "schema": schema_name, "key": memory_key}
    rows = await ch.query_all(sql, params=params | _writer(identity))
    return [_active(r) for r in rows]


def _active(row: Mapping[str, Any]) -> ActiveRecord:
    return ActiveRecord(
        str(row["rid"]),
        row.get("mid"),
        str(row["record_json"]),
        row["created_at"],
        namespace=str(row["namespace"]),
        version=int(row.get("version") or 0),
        input_namespaces=tuple(str(e) for e in row.get("input_namespaces") or ()),
        label_set_id=int(row.get("label_set_id") or 0),
        reach_removed=tuple(str(e) for e in row.get("reach_removed") or ()),
        source_class=str(row.get("source_class") or ""),
    )


async def assessed_fields(
    org: str,
    namespace: str,
    schema_name: str,
    ids: Collection[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, str]]:
    """The assessed fields (`ASSESSED_FIELDS`) of a record of `schema_name` holding each
    assessment id of `ids`, by id, whichever writer or key wrote it; an id no record holds
    any more, or whose record lies outside `scope`, is missing. A record's field rows land
    in one insert and leave by record id, so a field it holds no row of is one its writer
    left out (memory.record.write), which the id stands for as empty
    (`records._with_assessment`)."""
    ch = ch or _default_client()
    names = [ASSESSMENT, *ASSESSED_FIELDS]
    params: dict[str, Any] = {"org": org, "schema": schema_name}
    rows = await ch.query_all(
        await label_scope.filled(_ASSESSMENT_ROWS, params, org=org, targets=[namespace]),
        params=params | {"names": names, "ids": sorted(ids), "lim": len(names) * len(ids)},
    )
    held: dict[str, dict[str, str]] = {}
    for r in rows:
        held.setdefault(str(r["rec"]), {})[str(r["field_name"])] = str(r["value_string"])
    if held and scope.narrowed:
        params |= {"recs": sorted(held), "lim": len(held)}
        sql = _RECORDS_IN_SCOPE.replace("/*scope*/", scope_and(scope, params))
        sql = await label_scope.filled(sql, params, org=org, targets=[namespace])
        inside = {str(r["rec"]) for r in await ch.query_all(sql, params=params)}
        held = {rec: f for rec, f in held.items() if rec in inside}
    return {f[ASSESSMENT]: f for f in held.values() if f.get(ASSESSMENT)}


async def active_kind_records(
    org: str,
    namespace: str,
    schema: str,
    writers: Sequence[tuple[str, str, str, str]],
    *,
    ch: _CHClient | None = None,
) -> list[KindRecord]:
    """The newest active record of `schema` of each of `writers`, as (memory_key, agent,
    user_id, session_id), the writers bound a slice at a time; a writer with none is
    absent. Under Postgres each writer's head."""
    rows: list[dict[str, Any]] = []
    if pg.enabled():
        rows = await pg_records.writer_records(org, namespace, schema, writers)
    else:
        ch = ch or _default_client()
        params: dict[str, Any] = {"org": org, "schema": schema}
        sql = await label_scope.filled(_ACTIVE_KIND_RECORDS, params, org=org, targets=[namespace])
        for part in chunks(list(writers)):
            keys = sorted({key for key, *_ in part})
            rows += await ch.query_all(
                sql, params | {"keys": keys, "writers": part, "lim": len(part)}
            )
    return [
        KindRecord(
            str(r["memory_key"]),
            (str(r["identity_agent"]), str(r["user_id"]), str(r["session_id"])),
            str(r["rid"]),
            str(r["record_json"]),
            r["created_at"],
        )
        for r in rows
    ]


async def kind_record_history(
    org: str,
    namespace: str,
    schema: str,
    writers: Sequence[tuple[str, str, str, str]],
    *,
    ch: _CHClient | None = None,
) -> list[KindRecord]:
    """Every active or superseded record of `schema` of each of `writers`, as (memory_key,
    agent, user_id, session_id), oldest first, the newest
    `KIND_RECORD_HISTORY_PER_WRITER` of each; the writers bound a slice at a time. Read
    from ClickHouse under either authority, as every record is."""
    ch = ch or _default_client()
    per = KIND_RECORD_HISTORY_PER_WRITER
    params: dict[str, Any] = {"org": org, "schema": schema, "per": per}
    sql = await label_scope.filled(_KIND_RECORD_HISTORY, params, org=org, targets=[namespace])
    rows: list[dict[str, Any]] = []
    for part in chunks(list(writers)):
        keys = sorted({key for key, *_ in part})
        rows += await ch.query_all(
            sql, params | {"keys": keys, "writers": part, "lim": per * len(part)}
        )
    return sorted(
        (
            KindRecord(
                str(r["memory_key"]),
                (str(r["identity_agent"]), str(r["user_id"]), str(r["session_id"])),
                str(r["rid"]),
                str(r["record_json"]),
                r["created_at"],
                str(r["state"]),
                r["valid_at"],
                r["valid_to"],
                int(r["version"]),
            )
            for r in rows
        ),
        key=lambda r: r.created_at,
    )


# The rows one slice of keys reads of its records or versions, every one of them needed.
# not a setting: a slice that answers more is a defect, not a page.
_KEY_VERSIONS_MAX = 200_000
# The version each record of the keys was first written at, read from the record-time
# history on its sort-key prefix (org, namespace, schema_name, memory_key). Each version is
# a row of its own, read under the request's label condition.
_FIRST_VERSIONS = """
SELECT toString(record_id) AS rid, min(version) AS first_version
FROM loom.memory_record_versions
WHERE org = {org:String}
  AND /*label*/
  AND schema_name = {schema:String}
  AND memory_key IN {keys:Array(String)}
GROUP BY record_id
LIMIT {lim:UInt32}"""


async def first_versions(
    org: str, namespace: str, schema: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """Record id -> the version it was first written at, for every record of `schema` the
    history holds under `keys`, the keys bound a slice at a time; a slice holding more than
    `_KEY_VERSIONS_MAX` records raises."""
    params: dict[str, Any] = {"org": org, "schema": schema, "keys": sorted(set(keys))}
    sql = await label_scope.filled(_FIRST_VERSIONS, params, org=org, targets=[namespace])
    rows = await query_all_sliced(
        ch or _default_client(), sql, params, "keys", ceiling=_KEY_VERSIONS_MAX
    )
    return {str(r["rid"]): int(r["first_version"]) for r in rows}


# Every version each writer holds of its key, with its content hash, over the sort key's
# prefix: the stamps the key's records are matched to
# (`redaction_lineage.versions_of_records`), so no older copy of a record's text is missed.
# Each version is a row of its own, read under the request's label condition.
_WRITER_VERSIONS = """
SELECT agent, user_id, session_id, memory_key, version,
  toStringCutToZero(content_sha256) AS sha
FROM loom.memory_versions
WHERE org = {org:String}
  AND /*label*/
  AND (agent, user_id, session_id, memory_key)
      IN {ids:Array(Tuple(String, String, String, String))}
LIMIT {lim:UInt32}"""


async def writer_versions(
    org: str,
    namespace: str,
    writers: Iterable[tuple[str, str, str, str]],
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str, str, str], list[Version]]:
    """Each `(agent, user_id, session_id, memory_key)` of `writers` -> every version of the
    key that writer holds, with its content hash, in no order, bound a slice at a time; a
    slice holding more than `_KEY_VERSIONS_MAX` versions raises. A version read twice is
    listed twice."""
    params: dict[str, Any] = {"org": org, "ids": sorted(set(writers))}
    sql = await label_scope.filled(_WRITER_VERSIONS, params, org=org, targets=[namespace])
    rows = await query_all_sliced(
        ch or _default_client(), sql, params, "ids", ceiling=_KEY_VERSIONS_MAX
    )
    out: dict[tuple[str, str, str, str], list[Version]] = {}
    for r in rows:
        writer = (str(r["agent"]), str(r["user_id"]), str(r["session_id"]), str(r["memory_key"]))
        out.setdefault(writer, []).append(Version(int(r["version"]), str(r["sha"])))
    return out


async def active_decision_records(
    org: str,
    namespace: str,
    keys: list[str],
    *,
    ch: _CHClient | None = None,
) -> list[DecisionRecord]:
    """The active decision records under `keys`, the keys bound a slice at a time; under
    Postgres the keys' heads."""
    if pg.enabled():
        rows = await pg_records.kind_heads(org, namespace, SCHEMA_NAME, keys, tag=PROPOSED_TAG)
    else:
        params: dict[str, Any] = {
            "org": org,
            "schema": SCHEMA_NAME,
            "keys": keys,
            "proposed": PROPOSED_TAG,
        }
        sql = await label_scope.filled(
            _ACTIVE_DECISION_RECORDS, params, org=org, targets=[namespace]
        )
        rows = await query_all_sliced(ch or _default_client(), sql, params, "keys")
    return [
        DecisionRecord(
            r["memory_key"],
            r["record_json"],
            r["created_at"],
            bool(r["proposed"]),
            r["rid"],
            (str(r["identity_agent"]), str(r["user_id"]), str(r["session_id"])),
            r["valid_at"],
        )
        for r in rows
    ]


async def decision_record_versions(
    org: str,
    namespace: str,
    refs: Sequence[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
    heads: bool = True,
) -> list[DecisionRecord]:
    """The decision record versions `refs` name, as `(memory_key, record_id)` pairs, active
    or superseded and never tombstoned, each under the id as its pair spells it. A pair
    whose id is no record of its key answers nothing. `proposed` is False: a version read
    by id is not staged.

    Under Postgres an active version is its key's head, and the rest are read from the
    record history; `heads` False (a retry) reads the history alone, since a head has no
    replica lag."""
    # (key, the id as ClickHouse spells it) -> the id as given.
    pairs = {(k, rid): r for k, r in refs if k and (rid := _canonical_uuid(r))}
    if not pairs:
        return []
    ch = ch or _default_client()
    if pg.enabled():
        rows = await pg_records.heads_of_pairs(org, namespace, SCHEMA_NAME, pairs) if heads else []
        held = {(r["memory_key"], r["rid"]) for r in rows}
        rest = [p for p in pairs if p not in held]
        if rest:
            params = _pairs_params(org, rest)
            sql = await label_scope.filled(
                _DECISION_HISTORY_VERSIONS, params, org=org, targets=[namespace]
            )
            rows += await ch.query_all(sql, params=params)
    else:
        params = _pairs_params(org, list(pairs))
        sql = await label_scope.filled(
            _DECISION_RECORD_VERSIONS, params, org=org, targets=[namespace]
        )
        rows = await ch.query_all(sql, params=params)
    return [
        DecisionRecord(
            r["memory_key"],
            r["record_json"],
            r["created_at"],
            False,
            given,
            (str(r["identity_agent"]), str(r["user_id"]), str(r["session_id"])),
            r["valid_at"],
        )
        for r in rows
        if (given := pairs.get((r["memory_key"], r["rid"]))) is not None
    ]


def _pairs_params(org: str, pairs: Sequence[tuple[str, str]]) -> dict[str, Any]:
    return {
        "org": org,
        "schema": SCHEMA_NAME,
        "keys": sorted({k for k, _ in pairs}),
        "ids": sorted({r for _, r in pairs}),
    }


def _canonical_uuid(value: str) -> str:
    """`value` spelled as ClickHouse's toString spells a UUID, or '' when it is none."""
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        return ""


async def decision_keys_for_runs(
    org: str,
    namespace: str,
    run_ids: Sequence[str],
    *,
    per_run: int,
    ch: _CHClient | None = None,
) -> list[tuple[str, str]]:
    """`(run_id, memory_key)` of the active decision records each of `run_ids` recorded in
    the namespace, newest made first, at most `per_run` a run. The run ids are bound a
    slice at a time; their field rows name the records, whose keys and states are read
    without their JSON."""
    found = await run_decision_records(org, namespace, run_ids, per_run=per_run, ch=ch)
    return [(run, key) for run, key, _ in found]


async def run_decision_records(
    org: str,
    namespace: str,
    run_ids: Sequence[str],
    *,
    per_run: int,
    ch: _CHClient | None = None,
) -> list[tuple[str, str, frozenset[str]]]:
    """`decision_keys_for_runs`, each key with the ids of the run's current records there: a
    reader of the key's record keeps it for the run only when it is one of them."""
    fields, states = await _run_records(org, namespace, run_ids, ch or _default_client())
    return _keys_by_run(fields, states, current=True, per_run=per_run)


async def run_decision_keys(
    org: str,
    namespace: str,
    run_ids: Sequence[str],
    *,
    per_run: int,
    ch: _CHClient | None = None,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """From one read, `decision_keys_for_runs`'s current keys, then the `(run_id,
    memory_key)` of the decisions each of `run_ids` recorded in the namespace that no
    active record of that run holds any more (retired, superseded, or revised under
    another run); each newest made first, at most `per_run` a run."""
    fields, states = await _run_records(
        org, namespace, run_ids, ch or _default_client(), departed=True
    )
    current = _keys_by_run(fields, states, current=True, per_run=per_run)
    departed = _keys_by_run(fields, states, current=False, per_run=per_run)
    return [(run, key) for run, key, _ in current], [(run, key) for run, key, _ in departed]


async def _run_records(
    org: str, namespace: str, run_ids: Sequence[str], ch: _CHClient, *, departed: bool = False
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The run-id field rows of `run_ids`' decision records, then those records' states.
    Under Postgres a record is current when a head holds it, and `departed` reads the keys
    and made times of the others from ClickHouse."""
    params: dict[str, Any] = {"org": org, "schema": SCHEMA_NAME}
    rids = list(run_ids)
    fields_sql = await label_scope.filled(_RUN_FIELD_ROWS, params, org=org, targets=[namespace])
    fields = await query_all_sliced(
        ch, fields_sql, params | {"rids": rids, "lim": RUN_RECORDS_MAX * len(rids)}, "rids"
    )
    ids = list(dict.fromkeys(str(r["rec"]) for r in fields))
    if not pg.enabled():
        states = await query_all_sliced(
            ch,
            await label_scope.filled(_RECORD_STATES, params, org=org, targets=[namespace]),
            params | {"ids": ids, "lim": len(ids)},
            "ids",
        )
        return fields, states
    states = [
        {**r, "current": True}
        for r in await pg_records.current_records(org, namespace, SCHEMA_NAME, ids)
    ]
    held = {str(r["rec"]) for r in states}
    gone = [i for i in ids if i not in held]
    if departed and gone:
        states += await query_all_sliced(
            ch,
            await label_scope.filled(_DEPARTED_STATES, params, org=org, targets=[namespace]),
            params | {"ids": gone, "lim": len(gone)},
            "ids",
        )
    return fields, states


def _keys_by_run(
    fields: Iterable[Mapping[str, Any]],
    states: Iterable[Mapping[str, Any]],
    *,
    current: bool,
    per_run: int,
) -> list[tuple[str, str, frozenset[str]]]:
    """`(run_id, memory_key, record ids)` grouped by run and key: with `current`, the groups
    holding a current record, made at its newest current record, with the ids of their
    current records; else the groups holding none, made at their newest record, with all
    their ids. Newest first, at most `per_run` a run."""
    run_of = {str(f["rec"]): str(f["rid"]) for f in fields}
    # (run, key) -> (holds a current record, made): a current record outranks any other.
    groups: dict[tuple[str, str], tuple[bool, datetime]] = {}
    ids: dict[tuple[str, str], set[str]] = {}
    for s in states:
        if (run := run_of.get(str(s["rec"]))) is None:
            continue
        group, seen = (run, str(s["memory_key"])), (bool(s["current"]), s["made"])
        groups[group] = max(groups.get(group, seen), seen)
        if bool(s["current"]) == current:
            ids.setdefault(group, set()).add(str(s["rec"]))
    picked = sorted(
        ((made, group) for group, (live, made) in groups.items() if live == current),
        key=lambda item: item[0],
        reverse=True,
    )
    taken: Counter[str] = Counter()
    out: list[tuple[str, str, frozenset[str]]] = []
    for _, (run, key) in picked:
        if taken[run] < per_run:
            taken[run] += 1
            out.append((run, key, frozenset(ids.get((run, key), ()))))
    return out


async def live_writer_record(
    org: str,
    namespace: str,
    memory_key: str,
    *,
    ch: _CHClient | None = None,
) -> WriterRecord | None:
    """The newest active decision record under `memory_key` whose writer still has a live
    decision row there, read with that writer, or None; under Postgres the key's head while
    its writer's row is live."""
    if pg.enabled():
        row = await pg_records.live_writer_head(org, namespace, SCHEMA_NAME, memory_key)
    else:
        params = {"org": org, "ns": namespace, "schema": SCHEMA_NAME, "keys": [memory_key]}
        row = await (ch or _default_client()).query_one(_LIVE_WRITER_RECORD, params=params)
    if row is None:
        return None
    return WriterRecord(
        row["identity_agent"],
        row["user_id"],
        row["session_id"],
        row["record_json"],
        row["created_at"],
    )


async def decision_record_history(
    org: str, namespace: str, keys: list[str], *, ch: _CHClient | None = None
) -> dict[str, RecordHistory]:
    """key -> its record history, the keys bound a slice at a time; a key with no record
    version is absent, and so is one whose newest record the request's label scope hides.
    A decision a person deleted keeps its last record here, with the identity that wrote
    it."""
    return await _record_history(org, await label_scope.scope(org, [namespace]), keys, ch)


async def held_decision_record_history(
    org: str, namespace: str, keys: list[str], *, ch: _CHClient | None = None
) -> dict[str, RecordHistory]:
    """`decision_record_history` of every record of the namespace, whatever the request
    may see: the extraction reads it to keep from writing a decision again over a
    person's delete, which a hidden record must not reopen."""
    return await _record_history(org, label_scope.every_row(namespace), keys, ch)


async def _record_history(
    org: str, label: label_scope.LabelScope, keys: list[str], ch: _CHClient | None
) -> dict[str, RecordHistory]:
    params: dict[str, Any] = {"org": org, "schema": SCHEMA_NAME, "keys": keys}
    sql = label_scope.fill(_DECISION_RECORD_HISTORY, label, params)
    rows = await query_all_sliced(ch or _default_client(), sql, params, "keys")
    return {
        str(r["memory_key"]): RecordHistory(
            int(r["ordinal"]),
            str(r["newest_json"]),
            r["newest_at"],
            str(r["newest_user_id"]),
            str(r["newest_session_id"]),
            int(r["newest_version"]),
        )
        for r in rows
    }


async def decision_rows_in_scope(
    org: str,
    namespace: str,
    keys: list[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[str, list[ScopedRow]]:
    """key -> each decision row at it inside `scope`, deleted ones included, the keys
    bound a slice at a time. A withdrawn or superseded decision stays known to whoever
    could read its row; an erased one is gone. A key with no row in scope is absent."""
    sql, params = await _in_scope(_DECISION_ROWS_IN_SCOPE, org, namespace, keys, scope)
    out: dict[str, list[ScopedRow]] = {}
    for r in await query_all_sliced(ch or _default_client(), sql, params, "keys"):
        out.setdefault(str(r["memory_key"]), []).append(
            ScopedRow(
                str(r["user_id"]),
                str(r["session_id"]),
                str(r["actor"] or ""),
                int(r["version"]),
                bool(r["live"]),
            )
        )
    return out


class RowsCutError(Exception):
    """A read reached its row bound, so its rows may miss some."""


async def key_row_facts(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[KeyRowFacts]:
    """Every decision row the namespace holds at `keys` inside the caller's read scope, of
    every status, with its writer identity: what decides whether a decision is current and
    whether a public text may show it (`pr_block_select.served_privacy`). `scope` is
    required, as for every store reader of memory rows. ClickHouse's projection under
    either authority. Raises `RowsCutError` when a slice of the keys reaches
    `KEY_ROW_FACTS_LIMIT` rows: a missing writer row would withhold a public decision, and a
    key with no row read would drop."""
    sql, params = await _in_scope(_KEY_ROW_FACTS, org, namespace, keys, scope)
    client = ch or _default_client()
    rows: list[dict[str, Any]] = []
    for part in chunks(params["keys"]):
        got = await client.query_all(sql, params | {"keys": part})
        if len(got) >= KEY_ROW_FACTS_LIMIT:
            raise RowsCutError(f"{len(part)} keys hold {KEY_ROW_FACTS_LIMIT} rows or more")
        rows += got
    return [
        KeyRowFacts(
            str(r["memory_key"]),
            str(r["agent"]),
            str(r["user_id"]),
            str(r["session_id"]),
            tuple(map(str, r["tags"])),
            str(r["sensitivity"]),
            tuple(map(str, r["files"])),
            bool(r["live"]),
        )
        for r in rows
    ]


async def _in_scope(
    sql: str, org: str, namespace: str, keys: Sequence[str], scope: ReadFilters
) -> tuple[str, dict[str, Any]]:
    """A read of the decision rows at `keys` inside `scope` that the request's label scope
    admits, and its parameters."""
    params: dict[str, Any] = {
        "org": org,
        "schema": SCHEMA_NAME,
        "keys": list(keys),
        "anon_sha": ANONYMIZED_SHA,
        "anon_reason": ANONYMIZED_REASON,
    }
    sql = sql.replace("/*scope*/", scope_and(scope, params))
    return await label_scope.filled(sql, params, org=org, targets=[namespace]), params


async def decision_namespaces(org: str, *, ch: _CHClient | None = None) -> list[str]:
    """The namespaces of `org` holding a decision record of any status or writer, but the
    mirrors and code stores, in name order: where an org-wide person erasure looks for the
    decisions naming the person by key, whoever confirmed it."""
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT namespace FROM loom.memory_records WHERE org = {org:String}"
        f" AND schema_name = {{schema:String}} AND {naming.not_reserved_sql()}"
        " ORDER BY namespace",
        params={"org": org, "schema": SCHEMA_NAME},
    )
    return [str(r["namespace"]) for r in rows]


async def namespaces_holding(
    org: str, key: str, *, limit: int, ch: _CHClient | None = None
) -> list[str]:
    """The namespaces of `org` with an active decision record at `key`, at most `limit`,
    in name order; under Postgres those holding its head."""
    if pg.enabled():
        return await pg_records.namespaces_holding(org, SCHEMA_NAME, key, limit=limit)
    params: dict[str, Any] = {"org": org, "schema": SCHEMA_NAME, "key": key, "lim": limit}
    # Every namespace of the org the request's label scope admits a record in.
    sql = await label_scope.filled(_NAMESPACES_HOLDING, params, org=org, targets=None)
    rows = await (ch or _default_client()).query_all(sql, params=params)
    return [str(r["namespace"]) for r in rows]


# ---- The decision maker backfill's reads (`server/memory/app/decision_backfill.py`) ----

# The first org after {after} that may hold a decision record whose maker field is {value},
# refused orgs left out: the sort key's first column and the bloom index on value_string.
# No FINAL: a row a rewrite emptied and no merge folded yet costs the org one empty page.
_NEXT_MAKER_ORG = """
SELECT org
FROM loom.memory_record_fields
WHERE org > {after:String}
  AND org NOT IN {refused:Array(String)}
  AND schema_name = {schema:String}
  AND field_name = 'decision_maker'
  AND value_string = {value:String}
ORDER BY org
LIMIT 1"""

# One page of an org's decision records whose maker field row holds {value} in some
# version, by (namespace, record_id) after a keyset cursor, in ClickHouse's order: the field
# rows on the sort key and the bloom index on value_string, never a record's JSON. The rest
# of the cursor's namespace and the namespaces after it are read apart, each in sort-key
# order under the LIMIT, so a page reads about its own granules wherever the cursor
# stands. No FINAL, which reads every row after the cursor: a row a rewrite or an erasure
# replaced and no merge folded yet stays in the page for the cursor, and `_MAKER_KEYS`
# leaves its record out.
_WITH_MAKER = """
SELECT namespace, toString(record_id) AS rid
FROM (
  SELECT namespace, record_id
  FROM loom.memory_record_fields
  WHERE org = {org:String}
    AND namespace = {after_ns:String}
    AND schema_name = {schema:String}
    AND field_name = 'decision_maker'
    AND record_id > {after_id:UUID}
    AND value_string = {value:String}
    AND tombstoned_at IS NULL
  ORDER BY record_id
  LIMIT 1 BY record_id
  LIMIT {lim:UInt32}
  UNION ALL
  SELECT namespace, record_id
  FROM loom.memory_record_fields
  WHERE org = {org:String}
    AND namespace > {after_ns:String}
    AND schema_name = {schema:String}
    AND field_name = 'decision_maker'
    AND value_string = {value:String}
    AND tombstoned_at IS NULL
  ORDER BY namespace, record_id
  LIMIT 1 BY namespace, record_id
  LIMIT {lim:UInt32}
)
ORDER BY namespace, record_id
LIMIT {lim:UInt32}"""

# Of a page's records, those whose maker field row holds {value} as it stands (FINAL, at
# the granules holding the ids; a row an older build's erasure stamped is left), with their
# keys and writers. Those are fixed when the record is first written, so any record version
# tells them: no FINAL there, one row a record. memory_key precedes record_id in the sort
# key, so the ids prune no granule: this reads the record_id column of every decision
# record row of the page's namespaces, and the other columns in the granules holding a
# match.
_MAKER_KEYS = """
SELECT namespace, toString(record_id) AS rid, memory_key, identity_agent, user_id, session_id
FROM loom.memory_records
PREWHERE org = {org:String}
  AND namespace IN {nss:Array(String)}
  AND schema_name = {schema:String}
  AND record_id IN {ids:Array(UUID)}
WHERE (namespace, record_id) IN (
    SELECT namespace, record_id
    FROM loom.memory_record_fields FINAL
    PREWHERE org = {org:String}
      AND namespace IN {nss:Array(String)}
      AND schema_name = {schema:String}
      AND field_name = 'decision_maker'
      AND record_id IN {ids:Array(UUID)}
    WHERE value_string = {value:String}
      AND tombstoned_at IS NULL)
LIMIT 1 BY namespace, record_id
LIMIT {lim:UInt32}"""

# A key's records by id as they stand, of any status but for a row an older build's erasure
# stamped, each with whether its maker field row still holds {value} as the selection reads
# it: what a rewrite of them is built from.
_KEY_RECORDS = f"""
SELECT toString(record_id) AS rid, version, record_json,
  record_id IN (
    SELECT record_id
    FROM loom.memory_record_fields FINAL
    WHERE org = {{org:String}}
      AND namespace = {{ns:String}}
      AND schema_name = {{schema:String}}
      AND field_name = 'decision_maker'
      AND record_id IN {{ids:Array(UUID)}}
      AND value_string = {{value:String}}
      AND tombstoned_at IS NULL) AS field_holds
FROM loom.memory_records FINAL
WHERE org = {{org:String}}
  AND namespace = {{ns:String}}
  AND schema_name = {{schema:String}}
  AND memory_key = {{key:String}}
  AND record_id IN {{ids:Array(UUID)}}
  AND (status = 'tombstoned' OR tombstoned_at IS NULL)
LIMIT {{lim:UInt32}}
{_SEQUENTIAL}"""


class MakerRecord(NamedTuple):
    """A decision record whose maker field holds the value asked, with its key."""

    namespace: str
    record_id: str
    memory_key: str
    writer: tuple[str, str, str]  # (agent, user_id, session_id)


class KeyRecord(NamedTuple):
    """A record as it stands: the version a rewrite of it names (`RecordChange`), and
    whether its maker field row still holds the value asked."""

    record_id: str
    version: int
    record_json: str
    field_holds: bool


async def next_maker_org(
    value: str, *, after: str, refused: Collection[str], ch: _CHClient | None = None
) -> str | None:
    """The first org after `after`, refused ones left out, whose decision records may hold
    `value` as their maker; None past the last."""
    row = await (ch or _default_client()).query_one(
        _NEXT_MAKER_ORG,
        {"after": after, "refused": sorted(refused), "schema": SCHEMA_NAME, "value": value},
    )
    return str(row["org"]) if row else None


async def records_with_maker(
    org: str, value: str, *, after: tuple[str, str], limit: int, ch: _CHClient | None = None
) -> tuple[list[tuple[str, str]], list[MakerRecord]]:
    """One page of the org's decision records whose maker field holds `value`: at most
    `limit` (namespace, record id) pairs after `after` whose field row held it in some
    version, in ClickHouse's order, which the caller's cursor follows; and those of them
    whose field row holds it as it stands, with their keys, in that order."""
    client = ch or _default_client()
    params: dict[str, Any] = {"org": org, "schema": SCHEMA_NAME, "value": value}
    rows = await client.query_all(
        _WITH_MAKER, params | {"after_ns": after[0], "after_id": after[1], "lim": limit}
    )
    page = [(str(r["namespace"]), str(r["rid"])) for r in rows]
    if not page:
        return [], []
    nss, ids = sorted({ns for ns, _ in page}), sorted({rid for _, rid in page})
    keyed = await client.query_all(
        _MAKER_KEYS, params | {"nss": nss, "ids": ids, "lim": len(nss) * len(ids)}
    )
    found = {
        (str(r["namespace"]), str(r["rid"])): MakerRecord(
            str(r["namespace"]),
            str(r["rid"]),
            str(r["memory_key"]),
            (str(r["identity_agent"]), str(r["user_id"]), str(r["session_id"])),
        )
        for r in keyed
    }
    return page, [found[p] for p in page if p in found]


async def key_records(
    org: str,
    namespace: str,
    memory_key: str,
    value: str,
    record_ids: Collection[str],
    *,
    ch: _CHClient | None = None,
) -> list[KeyRecord]:
    """The decision records `record_ids` of a key as they stand, each with whether its
    maker field row holds `value`, read sequentially."""
    ids = sorted(set(record_ids))
    rows = await (ch or _default_client()).query_all(
        _KEY_RECORDS,
        {
            "org": org,
            "ns": namespace,
            "schema": SCHEMA_NAME,
            "key": memory_key,
            "value": value,
            "ids": ids,
            "lim": len(ids),
        },
    )
    return [
        KeyRecord(str(r["rid"]), int(r["version"]), str(r["record_json"]), bool(r["field_holds"]))
        for r in rows
    ]
