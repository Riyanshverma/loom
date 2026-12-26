"""The statements over a namespace's records: memory.record.query's field
predicates over the typed field rows (one row per record), and the count of its
active records."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple

from fastapi import HTTPException

from server.core import label_scope
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain import decision_schema
from server.memory.domain.record_values import FIELD_RE, TRUE_TOKENS


def _live_record(alias: str = "") -> str:
    """A record a read serves: its active version, not tombstoned."""
    return f"{alias}status = 'active' AND {alias}tombstoned_at IS NULL"


_OP_SQL = {"eq": "=", "ne": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}


def _build_record_query(input: Any, label: label_scope.LabelScope) -> tuple[str, dict[str, Any]]:
    """Build (sql, params) for memory.record.query with no time field, the records `label`
    (the request's label scope of the namespace) admits after FINAL. Pure (no I/O)
    so the predicate logic is unit-testable. Every value is parameterized; field names
    are validated against FIELD_RE; ops and states come from fixed allowlists,
    so no caller input is interpolated into SQL.

    Predicates are AND-composed as one `sumIf(...) > 0` HAVING term each
    (`_predicate_terms`) over a single record/fields JOIN."""
    params: dict[str, Any] = {
        "org": input.org,
        "schema": input.schema_name,
        "lim": input.limit + 1,
    }
    where = [
        "r.org = {org:String}",
        label_scope.namespaces_sql(label, params, alias="r"),
        "r.schema_name = {schema:String}",
        _live_record("r."),
    ]
    having = _row_terms(_predicate_terms(input, params))
    if not having:
        # Zero predicates: plain record scan, no JOIN / GROUP BY needed.
        sql = (
            "SELECT toString(r.record_id) AS record_id "
            "FROM loom.memory_records AS r FINAL "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY r.updated_at DESC, r.record_id "
            "LIMIT {lim:UInt32}"
        )
        return sql, params

    sql = (
        "SELECT toString(r.record_id) AS record_id "
        "FROM loom.memory_records AS r FINAL "
        "LEFT JOIN loom.memory_record_fields AS f FINAL "
        "ON r.org = f.org AND r.namespace = f.namespace "
        "AND r.schema_name = f.schema_name AND r.record_id = f.record_id "
        f"WHERE {' AND '.join(where)} "
        "GROUP BY r.record_id, r.updated_at "
        f"HAVING {' AND '.join(having)} "
        "ORDER BY r.updated_at DESC, r.record_id "
        "LIMIT {lim:UInt32}"
    )
    return sql, params


class _Term(NamedTuple):
    """One filter or predicate: the parameter naming its field, and its test over the
    field's value, written over `{state}`, `{text}`, `{number}` and `{flag}`."""

    field: str
    test: str


# A term's value columns over the field rows `f`.
_ROW_COLUMNS: Final = {
    "state": "f.value_state",
    "text": "f.value_string",
    "number": "f.value_number",
    "flag": "f.value_bool",
}


def _row_terms(terms: Sequence[_Term]) -> list[str]:
    """One `sumIf(...) > 0` HAVING term for each term over the field rows `f`."""
    return [
        f"sumIf(1, f.field_name = {{{t.field}:String}} "
        f"AND f.tombstoned_at IS NULL AND {t.test.format(**_ROW_COLUMNS)}) > 0"
        for t in terms
    ]


# The write path's true tokens as a SQL tuple: each is a fixed lowercase word or digit.
_TRUE_SQL: Final = "({})".format(", ".join(f"'{t}'" for t in sorted(TRUE_TOKENS)))


def _json_terms(terms: Sequence[_Term], record_json: str) -> list[str]:
    """Each term over the record JSON `record_json`, which holds a field's value as it was
    written and not its typed row: its text is a string's value, else the JSON text of a
    number or boolean; its number and boolean are read from that text (a boolean's tokens
    as the write path takes them); an empty field is `absent`, since the JSON keeps no
    `unknown` or `rejected` state."""
    out = []
    for t in terms:
        key = f"{record_json}, {{{t.field}:String}}"
        text = (
            f"multiIf(JSONType({key}) = 'String', JSONExtractString({key}), "
            f"JSONType({key}) = 'Null', '', JSONExtractRaw({key}))"
        )
        columns = {
            "state": f"if(trimBoth({text}) = '', 'absent', 'value')",
            "text": text,
            "number": f"toFloat64OrZero({text})",
            "flag": f"lower(trimBoth({text})) IN {_TRUE_SQL}",
        }
        out.append(f"({t.test.format(**columns)})")
    return out


def _predicate_terms(input: Any, params: dict[str, Any]) -> list[_Term]:
    """One term for each filter and predicate of `input`, with their values bound into
    `params`. A `ne` predicate requires the field to be present with a concrete value
    that differs from the target (absent/unknown does not satisfy `ne`)."""
    terms: list[_Term] = []

    def _add_positive(field_param: str, value_clause: str) -> None:
        terms.append(_Term(field_param, value_clause))

    def _add_negative(field_param: str, ne_clause: str) -> None:
        # `ne` only matches a field present with a concrete value that differs
        # from the target — an absent/unknown field does NOT satisfy it.
        terms.append(_Term(field_param, f"{{state}} = 'value' AND {ne_clause}"))

    i = 0
    # Exact-string filters: field == value, value_state='value'.
    for field_name, value in input.filters.items():
        if not FIELD_RE.fullmatch(field_name):
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "BAD_FIELD_NAME",
                    "message": f"invalid field {field_name!r}",
                },
            )
        fn, vp = f"fn{i}", f"v{i}"
        params[fn] = field_name
        params[vp] = str(value)
        _add_positive(fn, f"{{state}} = 'value' AND {{text}} = {{{{{vp}:String}}}}")
        i += 1

    # Typed predicates: numeric/bool/string comparisons + state/negative queries.
    for pred in input.predicates:
        if not FIELD_RE.fullmatch(pred.field):
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "BAD_FIELD_NAME",
                    "message": f"invalid field {pred.field!r}",
                },
            )
        op = _OP_SQL.get(pred.op, "=")
        fn = f"fn{i}"
        params[fn] = pred.field
        if pred.number is not None:
            vp = f"v{i}"
            params[vp] = float(pred.number)
            if pred.op == "ne":
                _add_negative(fn, f"{{number}} != {{{{{vp}:Float64}}}}")
            else:
                _add_positive(fn, f"{{state}} = 'value' AND {{number}} {op} {{{{{vp}:Float64}}}}")
        elif pred.boolean is not None:
            vp = f"v{i}"
            params[vp] = bool(pred.boolean)
            if pred.op == "ne":
                _add_negative(fn, f"{{flag}} != {{{{{vp}:Bool}}}}")
            else:
                _add_positive(fn, f"{{state}} = 'value' AND {{flag}} {op} {{{{{vp}:Bool}}}}")
        elif pred.string is not None:
            vp = f"v{i}"
            params[vp] = str(pred.string)
            if pred.op == "ne":
                _add_negative(fn, f"{{text}} != {{{{{vp}:String}}}}")
            else:
                _add_positive(fn, f"{{state}} = 'value' AND {{text}} {op} {{{{{vp}:String}}}}")
        elif pred.value_state is not None:
            # Safe to inline: value_state is constrained by the Literal type.
            _add_positive(fn, f"{{state}} = '{pred.value_state}'")
        else:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "EMPTY_PREDICATE",
                    "message": (f"predicate on {pred.field!r} needs a value or value_state"),
                },
            )
        i += 1
    return terms


# The namespace names alone (`/*key*/`) prune the history before a record's row at the
# bound is chosen, and the whole label condition (`/*label*/`) applies to that row:
# `_build_record_query_at` fills in the request's own (`label_scope.fill`).

# The places of a record's label columns at the bound, each with what fills it while the
# condition reads them (`LabelScope.reads_labels`): `s` carries them behind its other
# columns, and `_ROWS_AT_K` names them. A scope with nothing to leave out selects none.
_LABELS_AT_K = {
    "/*s_labels*/": ", reach_removed, label_set_id",
    "/*row_labels*/": ", s.11 AS reach_removed, s.12 AS label_set_id",
}

# Each record of a schema as it stood at the record bound `k`: `s` is its newest row at
# or below the bound. The columns go through a tuple because `argMax` skips a null
# argument, which would take `valid_to` from an older row than `status`. A record
# first written above the bound is not counted.
_AS_OF_SOURCE = """
    SELECT namespace, memory_key, record_id,
           argMaxIf(tuple(memory_id, record_json, status, valid_at, valid_to, tombstoned_at,
                          created_at, version, user_id, source_class/*s_labels*/),
                    version, version <= {k:UInt64}) AS s,
           argMax(cityHash64(record_json), version) AS latest_hash,
           min(version) AS first_version,
           minIf(version, version > {k:UInt64}) AS next_version,
           argMax(tombstoned_at IS NOT NULL, version) AS retired_now
    FROM loom.memory_record_versions FINAL
    WHERE org = {org:String} AND /*key*/ AND schema_name = {schema:String}
    GROUP BY namespace, memory_key, record_id
    HAVING first_version <= {k:UInt64}"""

# Each record's row at the bound, with its label columns while the condition reads them.
_ROWS_AT_K = f"""
    SELECT namespace, memory_key, record_id, s.1 AS memory_id, s.2 AS record_json,
           s.3 AS status, s.4 AS valid_at, s.5 AS valid_to, s.6 AS tombstoned_at,
           s.7 AS created_at, s.8 AS version, s.9 AS user_id,
           s.10 AS source_class/*row_labels*/, latest_hash, first_version, next_version,
           retired_now
    FROM ({_AS_OF_SOURCE})"""

# The label condition applies to the row at the bound: a hidden one is absent.
_AT_K = f"""{_ROWS_AT_K}
    WHERE /*label*/"""

# The record that applied at the world time `as_of`, one a logical key: among the records
# counted at the bound that had started by then, the one first written last. A record
# with no key is its own logical key. The label condition applies to that record, so a
# hidden one hides its key and never gives its place to the record it superseded.
_DECIDERS = f"""
    SELECT * FROM (
        SELECT * FROM ({_ROWS_AT_K}) AS a
        WHERE coalesce(a.valid_at, a.created_at) <= {{as_of:DateTime}}
        ORDER BY a.first_version DESC, a.record_id DESC
        LIMIT 1 BY a.namespace, a.memory_key, if(a.memory_key = '', a.record_id,
                                                 toUUID('00000000-0000-0000-0000-000000000000'))
    )
    WHERE /*label*/"""

# A decision's versions tile by said time (`decision_current`), and one said before the
# current version is written after it: the record that applied at `as_of` is the one whose
# interval holds it, among the key's active or superseded records at the bound, the one
# that started latest, then first written last. Every other schema takes `_DECIDERS`.
_DECIDERS_BY_INTERVAL = f"""
    SELECT * FROM (
        SELECT * FROM ({_ROWS_AT_K}) AS a
        WHERE coalesce(a.valid_at, a.created_at) <= {{as_of:DateTime}}
          AND a.status IN ('active', 'superseded') AND a.tombstoned_at IS NULL
          AND (a.valid_to IS NULL OR a.valid_to > {{as_of:DateTime}})
        ORDER BY coalesce(a.valid_at, a.created_at) DESC, a.first_version DESC,
                 a.record_id DESC
        LIMIT 1 BY a.namespace, a.memory_key, if(a.memory_key = '', a.record_id,
                                                 toUUID('00000000-0000-0000-0000-000000000000'))
    )
    WHERE /*label*/"""

# What `_live_record` serves, at the bound.
_SERVED_AT_K = _live_record("r.")
# The decider is served while it holds: a `rejected` or tombstoned one serves nothing,
# and its end is half-open.
_SERVED_AS_OF = (
    "r.status IN ('active', 'superseded') AND r.tombstoned_at IS NULL "
    "AND (r.valid_to IS NULL OR r.valid_to > {as_of:DateTime})"
)

# The records whose field rows pass every term. A record's field rows are written with it
# and again by each rewrite in place (`records.restamp_records`), and FINAL serves the
# latest, which hold the served row's values while its JSON is the record's latest. A
# record whose JSON a rewrite changed after the bound is judged by the JSON it served
# (`_json_terms`): the field rows it had then are gone.
_FIELDS_PASS = """r.record_id IN (
        SELECT f.record_id FROM loom.memory_record_fields AS f FINAL
        WHERE f.org = {org:String} AND /*key:f*/
          AND f.schema_name = {schema:String}
        GROUP BY f.record_id
        HAVING """


def _build_record_query_at(
    input: Any, record_ns: int, world: datetime | None, label: label_scope.LabelScope
) -> tuple[str, dict[str, Any]]:
    """(sql, params) for memory.record.query at the record bound `record_ns`, read from
    the records' version history. With no `world` a record is served when its state at
    the bound is what the query with no time field serves; with one, the record that
    applied at that world time, one a logical key (`_DECIDERS`; a decision's by its
    interval, `_DECIDERS_BY_INTERVAL`). Each row carries the
    version row chosen, whether a later version exists (`since`, `next_version`), and
    under `world` where its start came from (`valid_basis`). Pure, with every value
    bound, as `_build_record_query` is. `label` is the request's label scope of the
    namespace: a record whose row at the bound it leaves out is not served."""
    params: dict[str, Any] = {
        "org": input.org,
        "schema": input.schema_name,
        "lim": input.limit + 1,
        "k": int(record_ns),
    }
    if world is None:
        source, served, basis = _AT_K, _SERVED_AT_K, "CAST(NULL AS Nullable(String))"
    else:
        deciders = (
            _DECIDERS_BY_INTERVAL if input.schema_name == decision_schema.SCHEMA_NAME else _DECIDERS
        )
        source, served = deciders, _SERVED_AS_OF
        basis = "if(r.valid_at IS NULL, 'first_write', 'stated')"
        params["as_of"] = world
    for place, columns in _LABELS_AT_K.items():
        source = source.replace(place, columns if label.reads_labels else "")
    terms = _predicate_terms(input, params)
    fields = ""
    if terms:
        rows = f"{_FIELDS_PASS}{' AND '.join(_row_terms(terms))})"
        held = " AND ".join(_json_terms(terms, "r.record_json"))
        fields = f" AND if(cityHash64(r.record_json) = r.latest_hash, {rows}, {held})"
    sql = (
        "SELECT toString(r.record_id) AS rid, r.memory_key AS memory_key, "
        "ifNull(toString(r.memory_id), '') AS mid, r.record_json AS record_json, "
        "r.status AS status, r.valid_at AS valid_at, r.valid_to AS valid_to, "
        "r.version AS version, r.next_version AS next_version, "
        "r.retired_now AS retired_now, r.user_id AS user_id, r.source_class AS source_class, "
        "multiIf(r.next_version = 0, 'current', r.retired_now, 'deleted', 'changed') AS since, "
        f"{basis} AS valid_basis "
        f"FROM ({source}) AS r "
        f"WHERE {served}{fields} "
        "ORDER BY r.version DESC, r.record_id "
        "LIMIT {lim:UInt32}"
    )
    return label_scope.fill(sql, label, params), params


async def record_history_start(
    org: str,
    namespace: str,
    fenced_users: Sequence[str] = (),
    *,
    ch: _CHClient | None = None,
) -> int:
    """The oldest version stamp the namespace's record history holds; 0 when it holds
    none. It reads the namespace's whole range of the history, so a caller reads it only
    when its answer is needed. `fenced_users` are the users an erasure's fence holds,
    lowercased: their records are left out, as the read drops them."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace}
    fenced = ""
    if fenced_users:
        fenced = " AND lower(user_id) NOT IN {users:Array(String)}"
        params["users"] = list(fenced_users)
    row = await ch.query_one(
        "SELECT min(version) AS oldest FROM loom.memory_record_versions "
        f"WHERE org = {{org:String}} AND namespace = {{ns:String}}{fenced}",
        params,
    )
    return int(row["oldest"]) if row else 0


async def record_heads(
    org: str,
    namespace: str,
    schema_name: str,
    records: Sequence[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
) -> dict[str, bool]:
    """The current row of each of `records`, a `(memory_key, record_id)` each, by record
    id: whether it is tombstoned. A record with no current row is absent. The pairs
    complete the table's sort key, so the read is a keyed one. A current row the
    request's label scope leaves out reads as absent."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "schema": schema_name, "pairs": list(records)}
    names = await label_scope.where(params, org=org, targets=[namespace])
    rows = await ch.query_all(
        "SELECT toString(record_id) AS rid, tombstoned_at IS NOT NULL AS retired "
        f"FROM loom.memory_records FINAL WHERE org = {{org:String}} AND {names} "
        "AND schema_name = {schema:String} "
        "AND (memory_key, record_id) IN {pairs:Array(Tuple(String, UUID))}",
        params,
    )
    return {str(r["rid"]): bool(r["retired"]) for r in rows}


async def active_record_tally(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> tuple[int, datetime | None]:
    """Active records of the namespace under the request's label scope (a rewritten
    record's earlier version is a `superseded` row), and the newest write among them."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    names = await label_scope.where(params, org=org, targets=[namespace])
    row = await ch.query_one(
        "SELECT count() AS n, if(n = 0, NULL, max(updated_at)) AS latest "
        f"FROM loom.memory_records FINAL WHERE org = {{org:String}} AND {names} "
        f"AND {_live_record()}",
        params,
    )
    return (int(row["n"]), row["latest"]) if row else (0, None)


async def shared_record_count(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """How many active records the namespace holds written for no one user (`user_id` is
    '-')."""
    ch = ch or _default_client()
    row = await ch.query_one(
        "SELECT count() AS n FROM loom.memory_records FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        f"AND {_live_record()} AND user_id = '-'",
        {"org": org, "ns": namespace},
    )
    return int((row or {}).get("n") or 0)


async def record_field_states(
    org: str,
    namespace: str,
    schema_name: str,
    record_ids: list[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, str]]:
    """The state of each field of each of `record_ids`, records of `schema_name`, by
    record id then field name. The records were served under the request's label scope,
    so their field rows are read by the namespace's names alone."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "schema": schema_name, "ids": record_ids}
    label = await label_scope.scope(org, [namespace])
    rows = await ch.query_all(
        "SELECT toString(record_id) AS rid, field_name, value_state "
        "FROM loom.memory_record_fields FINAL "
        f"WHERE org = {{org:String}} AND {label_scope.key_sql(label, params)} "
        "AND schema_name = {schema:String} "
        "AND record_id IN {ids:Array(UUID)} AND tombstoned_at IS NULL",
        params,
    )
    states: dict[str, dict[str, str]] = {}
    for row in rows:
        states.setdefault(str(row["rid"]), {})[str(row["field_name"])] = str(row["value_state"])
    return states
