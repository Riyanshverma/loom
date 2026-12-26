"""`loom.entity_type_rows`: the accepted type a writer or an extraction gave an entity in
one memory row, and when (`typed_at`); an empty type clears the entity's typing in that
row. A bulk write builds the rows in `projections.write_entity_types`, a point write in
`triple_projections.project_stated_types`."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from server.core import label_scope
from server.core.ch_params import chunks, one_of
from server.core.ch_writes import async_insert_settings
from server.memory.domain.temporal_sql import TYPE_HOLDER_SQL

# The clauses and parameters that bound type rows to a search's identity (`scope_where`).
type Scope = tuple[list[str], dict[str, Any]]

# Rows one statement of the type read may scan (a page whose names pass one 64 KiB
# parameter is read in several, each with this cap); past it the read fails, and a page
# with no type filter answers without types (`entity_types_unread`), a filtered one with
# the rows it labelled (`entity_types_capped`).
# ponytail: one cap for the whole page; a per-(entity, type) count kept at write time if
# pages past it need their types.
# not a setting: a type only labels the page.
MAX_ROWS_READ = 2_000_000
# Memory rows of one entity the read checks: an entity typed in more is voted on this
# many, chosen by a hash of the row id among every row that ever gave it an accepted type
# (a retired or deleted row takes a place and gives no vote), so it costs at most this many
# `loom.memory` granules in each part that holds the namespace's rows, however many rows
# type it.
VOTE_SAMPLE = 256
# Rows a read of the entities of a type set (`type_set_sql`) or of the type counts
# (`type_counts_sql`) may scan: two namespaces of 2M type rows. Each reads a namespace's
# whole key range, as `entity_type` follows `entity` in the sort key (a set read stops
# once it holds its bound); past the cap the read fails, and the filter or the count is
# not served.
# not a setting: a bound on one statement's scan, as MAX_ROWS_READ is
TYPE_SET_ROWS_MAX = 4_000_000
# The columns a type row copies from the memory row it types: its identity, its id and the
# value it holds.
_ROW_COLUMNS = (
    "org",
    "namespace",
    "memory_id",
    "user_id",
    "content_sha256",
    "agent",
    "session_id",
    "memory_key",
)


def type_rows(
    row: Mapping[str, Any], types: Mapping[str, str], *, typed_at: datetime
) -> list[dict[str, Any]]:
    """The type rows that give each entity of `types` (canonical name -> type, '' to clear
    it) its type in the memory row `row` at `typed_at`, by name."""
    held = {c: row[c] for c in _ROW_COLUMNS}
    return [
        {**held, "entity": entity, "entity_type": entity_type, "typed_at": typed_at}
        for entity, entity_type in sorted(types.items())
    ]


async def insert_rows(ch: Any, rows: Sequence[dict[str, Any]]) -> None:
    """Insert type rows; a replay's repeat collapses in the ReplacingMergeTree."""
    await ch.insert("loom.entity_type_rows", list(rows), settings=async_insert_settings())


# The unit of `typed_at`: a typing stamped this far past another sorts after it.
_TYPED_STEP = timedelta(milliseconds=1)


def typed_after(latest: datetime | None, now: datetime) -> datetime:
    """`now`, or one step past `latest` (the row's last typing, None for none): the vote takes
    each row's latest typing, and the replica that wrote `latest` may have a clock ahead."""
    return now if latest is None else max(now, latest + _TYPED_STEP)


class TypedNames(NamedTuple):
    """What `typed_names` reads of some memory rows' typings of some names."""

    # The names a typing names in each value asked, by (memory_id, content_sha256).
    named: dict[tuple[str, str], set[str]]
    # When each row last typed or cleared one of the names, in any of its values, by
    # memory_id.
    latest: dict[str, datetime]


async def typed_names(
    ch: Any,
    *,
    org: str,
    namespace: str,
    values: Collection[tuple[str, str]],
    names: Collection[str],
) -> TypedNames:
    """Which of `names` a type names in each of `values` (a row id, a value digest), and
    when each row last typed or cleared one of them in any value (for `typed_after`). By
    key range on the names: a batch's row ids alone pass most of the namespace's granules
    through the `memory_id_skip` bloom filter. Raises past `MAX_ROWS_READ`."""
    out = TypedNames({}, {})
    if not values:
        return out
    ids, params = one_of(
        "memory_id", sorted({memory_id for memory_id, _ in values}), "ids", of="UUID"
    )
    for part in chunks(sorted(names)):
        rows = await ch.query_all(
            f"""
            SELECT toString(memory_id) AS id, toString(content_sha256) AS sha,
                   groupUniqArrayIf(entity, entity_type != '') AS named,
                   max(typed_at) AS latest
            FROM loom.entity_type_rows
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND entity IN {{names:Array(String)}} AND ({ids})
            GROUP BY memory_id, content_sha256
            """,
            params={**params, "names": part, "org": org, "ns": namespace},
            settings={"max_rows_to_read": MAX_ROWS_READ, "read_overflow_mode": "throw"},
        )
        for r in rows:
            value = (str(r["id"]), str(r["sha"]))
            if value in values and r["named"]:  # not another value of one of the rows
                out.named.setdefault(value, set()).update(r["named"])
            out.latest[value[0]] = max(r["latest"], out.latest.get(value[0], r["latest"]))
    return out


async def typing_of(
    ch: Any,
    *,
    org: str,
    namespace: str,
    memory_id: str,
    content_sha256: str,
    names: Collection[str],
    accepted: Collection[str],
) -> tuple[dict[str, str], datetime | None]:
    """The type each of `names` holds in row `memory_id`'s value `content_sha256`, counted as
    the vote counts it, and the row's latest typing of `names` in any value (for
    `typed_after`). Nothing while no type is accepted."""
    if not names or not accepted:
        return {}, None
    named, params = one_of("entity", sorted(names), "names")
    accepted_in, acc = one_of("entity_type", sorted(accepted), "acc")
    rows = await ch.query_all(
        f"""
        SELECT entity, argMaxIf(first_type, typed_at, of_value) AS row_type,
               max(typed_at) AS latest
        FROM (
            SELECT entity, typed_at, content_sha256 = {{sha:String}} AS of_value,
                   minIf(entity_type, entity_type != '') AS first_type
            FROM loom.entity_type_rows
            WHERE org = {{org:String}} AND namespace = {{ns:String}} AND ({named})
              AND ({accepted_in} OR entity_type = '')
              AND memory_id = {{id:UUID}}
            GROUP BY entity, typed_at, of_value)
        GROUP BY entity
        """,
        params={
            **params,
            **acc,
            "org": org,
            "ns": namespace,
            "id": memory_id,
            "sha": content_sha256,
        },
        settings={"max_rows_to_read": MAX_ROWS_READ, "read_overflow_mode": "throw"},
    )
    types = {str(r["entity"]): str(r["row_type"]) for r in rows if r["row_type"]}
    return types, max((r["latest"] for r in rows), default=None)


async def entity_types(
    ch: Any,
    *,
    org: str,
    namespace: str,
    entities: Collection[str],
    accepted: Collection[str],
    clusters: Mapping[str, Sequence[str]] | None = None,
    scope: Scope | None = None,
) -> dict[str, str]:
    """The type of each of `entities` that has one: of the `accepted` types (the
    namespace's, from its ontology snapshot), the one the most distinct rows gave it, the
    first by name on a tie; with `clusters`, the one the rows of every stored name
    `clusters[entity]` holds gave it (the entity's cluster in the namespace's identity;
    none for an empty one). Of an entity typed in more than `VOTE_SAMPLE` rows, the one
    most of `VOTE_SAMPLE` of them gave it, chosen by `cityHash64(memory_id)` among every
    row that ever gave it an accepted type. A row counts while it holds the value that
    gave the type (`TYPE_HOLDER_SQL`): a delete, a revision, a retirement, an expiry or a
    'high' relabel stops its vote, and a restore of that value brings it back; the end of
    the row's validity window does not. A row votes once, for its value's latest typing
    to a type still accepted (the first by name of one instant), and not when that typing
    is a clear, so a re-type or a clear of an unchanged value takes effect. The type rows
    are read by key range from 128-row granules, and each voting row by its identity,
    `loom.memory`'s sort key: three reads of each entity's key range and one `loom.memory`
    granule per voting row in each part that holds the namespace's rows. A row the
    request's label condition leaves out gives no vote, and with `scope` (`scope_where`) a
    row outside the search's agent, user or session. Raises past `MAX_ROWS_READ`."""
    if not entities or not accepted:
        return {}
    groups = {e: (e,) for e in entities} | dict(clusters or {})
    votes: dict[str, dict[str, int]] = {}
    # A type no longer accepted takes no place in an entity's sample, and as `entity_type`
    # follows `entity` in the sort key, the granules that hold only its rows are skipped and
    # count toward no cap. Clear rows take no place either: they only stop a vote.
    accepted_in, acc = one_of("entity_type", sorted(accepted), "acc")
    scoped, scope_params = scope or ([], {})
    params: dict[str, Any] = {"org": org, "ns": namespace, **acc, **scope_params}
    names = await label_scope.where(params, org=org, targets=[namespace])
    # The voting rows alone are scoped: every other read of the statement follows them.
    in_scope = "".join(f" AND {clause}" for clause in scoped)
    # The type rows that vote are those of the sampled rows that still hold the value they
    # type; each votes for its latest typing.
    for part in chunks(sorted({n for e in entities for n in groups[e]})):
        rows = await ch.query_all(
            f"""
            WITH voting AS (
                SELECT DISTINCT org, namespace, entity, memory_id, agent, user_id, session_id,
                       memory_key
                FROM loom.entity_type_rows
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND entity IN {{entities:Array(String)}}
                  AND ({accepted_in}){in_scope}
                ORDER BY entity, cityHash64(memory_id)
                LIMIT {VOTE_SAMPLE} BY entity)
            SELECT entity, row_type AS entity_type, count() AS rows
            FROM (
                SELECT entity, memory_id, argMax(first_type, typed_at) AS row_type
                FROM (
                    SELECT entity, memory_id, typed_at,
                           minIf(entity_type, entity_type != '') AS first_type
                    FROM loom.entity_type_rows
                    WHERE org = {{org:String}} AND namespace = {{ns:String}}
                      AND entity IN {{entities:Array(String)}}
                      AND ({accepted_in} OR entity_type = '')
                      AND (entity, memory_id) IN (SELECT entity, memory_id FROM voting)
                      AND (memory_id, content_sha256) IN (
                        SELECT memory_id, content_sha256 FROM loom.memory FINAL
                        WHERE (org, namespace, agent, user_id, session_id, memory_key) IN (
                              SELECT org, namespace, agent, user_id, session_id, memory_key
                              FROM voting)
                          AND {names} AND {TYPE_HOLDER_SQL})
                    GROUP BY entity, memory_id, typed_at)
                GROUP BY entity, memory_id
                HAVING row_type != '')
            GROUP BY entity, row_type
            """,
            params={**params, "entities": part},
            # Skip indexes off: a primary-key read, which the n-gram index on `memory_key`
            # only slows.
            settings={
                "max_rows_to_read": MAX_ROWS_READ,
                "read_overflow_mode": "throw",
                "use_skip_indexes": 0,
            },
        )
        for r in rows:
            votes.setdefault(str(r["entity"]), {})[str(r["entity_type"])] = int(r["rows"])
    out: dict[str, str] = {}
    for entity in entities:
        summed: dict[str, int] = {}
        for name in groups[entity]:
            for entity_type, n in votes.get(name, {}).items():
                summed[entity_type] = summed.get(entity_type, 0) + n
        if summed:
            out[entity] = min(summed, key=lambda t: (-summed[t], t))
    return out


def type_set_sql(
    org: str, sets: Mapping[str, Collection[str]], *, most: int, scope: Scope | None = None
) -> tuple[str, dict[str, Any]]:
    """(the statement, its parameters) that reads the entities a type row of each
    namespace of `sets` gives one of its types, at most `most` a namespace: rows
    `(namespace, entities)`, one for each namespace that has any; with `scope`
    (`scope_where`), of the search's agent, user and session alone. Each namespace is read
    by a `SELECT DISTINCT` of its own, whose `LIMIT` stops the read once it holds `most`,
    so a type past the bound is known before its namespace's range is read through; its
    set is bound on its own, in as many parameters as it needs, so no form field passes
    its bound however many subtypes a type has. One array a namespace: the driver reads
    it as one value, where it builds a row for each entity. No holder check: what a
    filtered read serves is checked against the vote."""
    scoped, scope_params = scope or ([], {})
    params: dict[str, Any] = {"org": org, **scope_params}
    in_scope = "".join(f" AND {clause}" for clause in scoped)
    reads = []
    for i, (namespace, names) in enumerate(sorted(sets.items())):
        held, bound = one_of("entity_type", sorted(names), f"t{i}")
        params |= {f"ns{i}": namespace, **bound}
        reads.append(
            "SELECT DISTINCT namespace, entity FROM loom.entity_type_rows"
            f" WHERE org = {{org:String}} AND namespace = {{ns{i}:String}} AND {held}{in_scope}"
            f" LIMIT {int(most)}"
        )
    sql = f"""
        SELECT namespace, groupArray(entity) AS entities
        FROM ({" UNION ALL ".join(reads)})
        GROUP BY namespace
        SETTINGS max_rows_to_read = {TYPE_SET_ROWS_MAX}, read_overflow_mode = 'throw'
    """
    return sql, params


def scope_where(search_input: Any) -> Scope:
    """(clauses, params) bounding type rows to what `search_input`'s search of the
    namespace's own rows reads, by the rules of `ask.identity.memory_identity_where`: its
    agent (none for `*` or `-`, which read across agents), user, session and session set.
    No run: type rows carry no `run_id`, so a run's search checks the types its session's
    rows give, and its legs still read the run's rows alone."""
    clauses: list[str] = []
    params: dict[str, Any] = {}
    agent = str(getattr(search_input, "agent", "*") or "*")
    if agent not in ("*", "-"):
        clauses.append("agent = {ts_agent:String}")
        params["ts_agent"] = agent
    for column in ("user_id", "session_id"):
        value = getattr(search_input, column, None)
        if value is not None:
            clauses.append(f"{column} = {{ts_{column}:String}}")
            params[f"ts_{column}"] = str(value)
    session_ids = [str(s) for s in (getattr(search_input, "session_ids", None) or [])]
    if session_ids:
        clauses.append("session_id IN {ts_session_ids:Array(String)}")
        params["ts_session_ids"] = session_ids
    return clauses, params


def type_counts_sql(
    org: str, namespace: str, accepted: Collection[str]
) -> tuple[str, dict[str, Any]]:
    """(the statement, its parameters) that counts the entities of each of `accepted`: rows
    `(entity_type, n)`. An entity counts under the type most rows give it by their latest
    typing, as the vote counts, so a re-type or a clear counts as it is served. No holder
    check, sample or label condition: the counts are approximate."""
    held, bound = one_of("entity_type", sorted(accepted), "acc")
    # Keyed by 64-bit hashes so one pass orders each row's typings (a type before a clear
    # of one instant): this count reads the whole namespace. A collision only merges two
    # typings of an approximate count.
    sql = f"""
        SELECT top_type AS entity_type, count() AS n
        FROM (
            SELECT entity_hash, argMin(row_type, (-toInt64(typed_rows), row_type)) AS top_type
            FROM (
                SELECT entity_hash, row_type, count() AS typed_rows
                FROM (
                    SELECT cityHash64(entity, memory_id) AS typed_row,
                           any(cityHash64(entity)) AS entity_hash,
                           argMax(entity_type, toUnixTimestamp64Milli(typed_at) * 2
                                               + (entity_type != '')) AS row_type
                    FROM loom.entity_type_rows
                    WHERE org = {{org:String}} AND namespace = {{ns:String}}
                      AND ({held} OR entity_type = '')
                    GROUP BY typed_row
                    HAVING row_type != '')
                GROUP BY entity_hash, row_type)
            GROUP BY entity_hash)
        GROUP BY top_type
        SETTINGS max_rows_to_read = {TYPE_SET_ROWS_MAX}, read_overflow_mode = 'throw'
    """
    return sql, {"org": org, "ns": namespace, **bound}
