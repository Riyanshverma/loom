"""Proven queries: the ad hoc ClickHouse statements an assistant answer cited, each kept
as one shared memory record in its live source's namespace, its literals made typed
parameters, so a statement the guard refuses can offer the ones that ran over the same
tables.

A record binds what ran, never what was asked: a request's text is kept only when its
digest equals the digest the live plane answered for the call. A statement shape run often
enough by enough people is proposed as a named operation of its live source
(`proposed_operation`). Pure.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from server.live.domain import digests
from server.live.domain.spec import LiveOperationIn
from server.live.domain.sqltext import PARAMS_MAX

# The migration that adds the actor index the user erasure's proven-query step reads:
# records are written only once every live replica runs it, since an earlier build's
# erasure would leave them (tests/unit/test_proven_query_migration.py ties it to the file).
PROVEN_QUERY_MIGRATION: Final = 457
KEY_PREFIX: Final = "proven_query:"
SOURCE_TAG: Final = "live-source:"
TABLE_TAG: Final = "live-table:"
# not a setting: the proven queries a refusal offers at most
EXAMPLES_MAX: Final = 3
# not a setting: the records a refusal reads for them, so a look-alike whose value is not
# a proven query's (a build that does not reserve the trace lets a caller write one)
# leaves room for those that are
EXAMPLE_KEYS_READ: Final = 2 * EXAMPLES_MAX
# not a setting: the tags one record carries at most; its value keeps every table
TABLE_TAGS_MAX: Final = 16
# The statuses of a call that answered.
_ANSWERED: Final = ("ok", "partial")
# The statuses of a call whose reply carries rows it read: an answer, or one cut short.
_READ_ROWS: Final = (*_ANSWERED, "cut_off")
# The hex digits of a run's tag, and of a shape's in a record's key.
_TAG_HEX: Final = 12
# A proposed operation's id is this and the 12 hex of its shape, and it carries the tag.
OPERATION_PREFIX: Final = "proven_"
OPERATION_TAG: Final = "origin:proven-query"
# The operation parameter type of each record parameter's ClickHouse type.
_PARAM_TYPES: Final[Mapping[str, str]] = {
    "String": "string",
    "Int64": "int",
    "UInt64": "int",
    "Float64": "float",
}
# not a setting: an operation title's characters (`LiveOperationIn.title`)
_TITLE_MAX: Final = 120


@dataclass(frozen=True, slots=True)
class CitedStatement:
    """One cited ad hoc call: where it ran, the text it ran (never logged), its digest,
    the columns it answered and when the source read them."""

    namespace: str
    source_name: str
    sql: str
    statement_digest: str
    columns: tuple[tuple[str, str], ...]
    as_of: datetime | None


def cited_statements(
    pairs: Iterable[tuple[Mapping[str, Any], Mapping[str, Any]]],
) -> list[CitedStatement]:
    """The (request entry, reply entry) pairs of cited calls that ran an ad hoc
    statement: the reply says `generated` and answered (`ok` or `partial`), the request
    names `source` as `<namespace>/<live source>`, the address the reply answers under,
    and sends `sql` whose digest is the reply's `statement_digest`."""
    out: list[CitedStatement] = []
    for request, reply in pairs:
        source, sql = request.get("source"), request.get("sql")
        if not (
            reply.get("generated") is True
            and reply.get("status") in _ANSWERED
            and isinstance(source, str)
            and isinstance(sql, str)
            and reply.get("op") == source
            and reply.get("statement_digest") == digests.statement_digest(sql)
        ):
            continue
        namespace, _, name = source.rpartition("/")
        if not namespace or not name:
            continue
        out.append(
            CitedStatement(
                namespace=namespace,
                source_name=name,
                sql=sql,
                statement_digest=str(reply["statement_digest"]),
                columns=_columns(reply.get("columns")),
                as_of=_time(reply.get("as_of")),
            )
        )
    return out


def read_addresses(replies: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    """The address each reply entry of `replies` that carries rows read them under: an
    operation's `<namespace>/<live source>/<operation>`, an ad hoc statement's
    `<namespace>/<live source>`, and a page read's, that of the call whose stored rows it
    read; '' for an entry that names none."""
    return frozenset(str(r.get("op") or "") for r in replies if r.get("status") in _READ_ROWS)


def _columns(raw: Any) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(
        (c[0], c[1])
        for c in raw
        if isinstance(c, list | tuple) and len(c) == 2 and all(isinstance(p, str) for p in c)
    )


def _time(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw
    try:
        return datetime.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        return None


def run_tag(run_id: str) -> str:
    """The tag of an answer's run in its records' keys, traces and values: 12 hex of its
    sha256, so none of them holds the run's id."""
    return hashlib.sha256(run_id.encode()).hexdigest()[:_TAG_HEX]


def key_prefix(source_name: str) -> str:
    """The key prefix of every record of the live source `source_name`."""
    return f"{KEY_PREFIX}{source_name}:"


def record_key(source_name: str, shape: str, run_id: str) -> str:
    """`proven_query:<source>:<12 hex of the shape>:<run tag>`: one record per shape and
    answer."""
    return f"{key_prefix(source_name)}{shape[:_TAG_HEX]}:{run_tag(run_id)}"


def key_shape(memory_key: str) -> str:
    """The 12 hex of the statement shape a record's key names (`record_key`)."""
    return memory_key.split(":")[2]


def table_tags(tables: Iterable[str]) -> list[str]:
    """`live-table:<db.table>` of each table, lower-cased and sorted, at most
    `TABLE_TAGS_MAX`."""
    return [f"{TABLE_TAG}{t}" for t in sorted({t.lower() for t in tables})][:TABLE_TAGS_MAX]


def record_tags(source_name: str, tables: Iterable[str]) -> list[str]:
    """`live-source:<name>`, then the tables' tags (`table_tags`), at most
    `TABLE_TAGS_MAX` tags in all."""
    return [f"{SOURCE_TAG}{source_name}", *table_tags(tables)][:TABLE_TAGS_MAX]


class ProvenParam(BaseModel):
    """One parameter of a proven query: `p<N>` and its ClickHouse type."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^p[1-9][0-9]{0,2}$")
    type: Literal["String", "Int64", "UInt64", "Float64"]


class ProvenValue(BaseModel):
    """A proven query record's value."""

    model_config = ConfigDict(extra="forbid")

    # The statement with its literals written `{pN:Type}`.
    statement: str = Field(max_length=65_536)
    params: list[ProvenParam] = Field(max_length=PARAMS_MAX)
    # The value each parameter held, by name.
    example: dict[str, str | int | float] = Field(max_length=PARAMS_MAX)
    statement_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    # The sha256 of the statement's shape (`sqltext.parameterize`).
    shape: str = Field(pattern=r"^[0-9a-f]{64}$")
    # The source's tables it reads, as lower-case `db.table`.
    tables: list[str] = Field(min_length=1, max_length=64)
    # `<namespace>/<live source>`.
    registration: str = Field(max_length=256)
    # The registration it ran on: a name removed and registered again is another.
    source_id: str = Field(max_length=64)
    engine: Literal["clickhouse"] = "clickhouse"
    columns: list[tuple[str, str]] = Field(max_length=1024)
    as_of: datetime | None = None
    # The answer's run tag (`run_tag`), never its id.
    run: str = Field(pattern=r"^[0-9a-f]{12}$")


def proven_tables(tables: Iterable[str], objects: Sequence[str]) -> list[str]:
    """The tables of `tables` (lower-case `db.table`, as `sqltext.tables_named` gives
    them) that are the live source's `objects`, sorted."""
    allowed = {o.lower() for o in objects}
    return sorted({t for t in tables if t in allowed})


def operation_id(shape12: str) -> str:
    """The id of the operation a statement shape is proposed as, by the shape's 12 hex."""
    return f"{OPERATION_PREFIX}{shape12}"


def operation_shape(op_id: str) -> str:
    """The 12 hex of the statement shape the operation `op_id` was proposed as
    (`operation_id`); "" for an operation of another origin."""
    return op_id[len(OPERATION_PREFIX) :] if op_id.startswith(OPERATION_PREFIX) else ""


def _times(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _ran(runs: int, principals: int) -> str:
    return f"run {_times(runs, 'time', 'times')} by {_times(principals, 'person', 'people')}"


def draft_rationale(runs: int, principals: int, window_days: int) -> str:
    """What a proposed operation's draft says of the runs it rests on."""
    return f"{_ran(runs, principals).capitalize()} in {_times(window_days, 'day', 'days')}."


def proposed_operation(
    value: ProvenValue, shape12: str, *, runs: int, principals: int
) -> dict[str, Any]:
    """The named operation a statement shape is proposed as, from one of its records
    `value`, in `LiveOperationIn`'s shape without golden parameters: the record's
    statement, each of its parameters required, and its columns. It holds none of the
    record's literals: an approval takes the golden parameters from the shape's newest
    record. Raises pydantic's ValidationError when no spec takes the operation."""
    title = f"Proven query over {', '.join(value.tables)}"
    if len(title) > _TITLE_MAX:
        title = f"{title[: _TITLE_MAX - 1]}…"
    operation: dict[str, Any] = {
        "id": operation_id(shape12),
        "kind": "query",
        "title": title,
        "description": f"A statement shape kept from cited answers, {_ran(runs, principals)}.",
        "tags": [OPERATION_TAG],
        "sql": value.statement,
        "params": [
            {"name": p.name, "type": _PARAM_TYPES[p.type], "required": True} for p in value.params
        ],
        "columns": [{"name": name, "type": type_} for name, type_ in value.columns],
    }
    LiveOperationIn.model_validate({**operation, "golden_params": {}})
    return operation
