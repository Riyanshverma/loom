"""The keys of a live source's proven-query records (`server.live.domain.proven`) and the
counts of its statement shapes: primary-key range reads over the source's key prefix in
its namespace, at the shared identity, since `loom.memory` sorts by (org, namespace, agent,
user_id, session_id, memory_key). A key read's namespace condition is the request's
(`label_scope`) over the namespace's own rows: a record whose label the reader does not
hold is left out before one is kept per shape. A record in the namespace's derived shadow
is not read, since an offer's read receipt names its record under the source's namespace.
Only a record the live plane wrote answers: its type, its reserved trace and its key
together, which no caller's write carries, and of the registration its value names, so a
live source of the same name that was removed leaves its records out. A record classed
`high` is read by key alone, never offered or copied. The caller reads the rows themselves
as the request is served them."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.core import label_scope
from server.core.repo_base import _CHClient, _default_client
from server.live.domain.proven import EXAMPLE_KEYS_READ, key_prefix
from server.memory.domain.delete_marks import PROVEN_TRACE
from server.memory.domain.memory_types import PROVEN_QUERY
from server.memory.domain.trust import ACTOR_SUBJECT

# At most one key per shape (the key's third part), the most tables in common first, then
# the newest: `version` is the write's time in nanoseconds, where `created_at` keeps whole
# seconds.
_EXAMPLE_KEYS: Final = """
SELECT memory_key
FROM loom.memory FINAL
WHERE org = {org:String} AND /*label*/
  AND agent = '-' AND user_id = '-' AND session_id = '-'
  AND startsWith(memory_key, {prefix:String})
  AND memory_type = {type:String}
  AND startsWith(source_trace, {trace:String})
  AND JSONExtractString(value, 'source_id') = {source_id:String}
  AND tombstoned_at IS NULL AND status = 'active' AND sensitivity != 'high'
  AND hasAny(tags, {table_tags:Array(String)})
ORDER BY length(arrayIntersect(tags, {table_tags:Array(String)})) DESC, version DESC,
  memory_key
LIMIT 1 BY splitByChar(':', memory_key)[3]
LIMIT {limit:UInt8}
"""


async def example_keys(
    org: str,
    namespace: str,
    source_name: str,
    source_id: str,
    table_tags: Sequence[str],
    *,
    limit: int = EXAMPLE_KEYS_READ,
    ch: _CHClient | None = None,
) -> list[str]:
    """The keys of up to `limit` records of the live source `source_name` in `namespace`,
    as registered now (`source_id`), that carry one of `table_tags`, one per shape, best
    overlap first, then newest."""
    if not table_tags:
        return []
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "prefix": key_prefix(source_name),
        "type": PROVEN_QUERY,
        "trace": PROVEN_TRACE,
        "source_id": source_id,
        "table_tags": list(table_tags),
        "limit": limit,
    }
    own = label_scope.without_shadows(await label_scope.scope(org, [namespace]))
    sql = label_scope.fill(_EXAMPLE_KEYS, own, params)
    rows = await ch.query_all(sql, params=params)
    return [str(r["memory_key"]) for r in rows]


# not a setting: the shapes of one live source a promotion pass proposes at most
SHAPES_MAX: Final = 20

# A record whose statement and literals a draft and a spec may copy, which carry no label
# (`label_scope.copy_widens`): no label set, no removal, and not classed `high`.
_COPYABLE: Final = "sensitivity != 'high' AND label_set_id = 0 AND empty(reach_removed)"

# Each statement shape (the key's third part) of the source's records written within the
# window but those `skip` names, with its runs, one record each, and the distinct people
# who ran it, the person a record's actor names as a user erasure matches its writer,
# where both reach their thresholds and a record may be copied, which an approval takes
# the golden parameters from: the most runs first. It reads for no request, so the
# namespace's own rows are every row it counts.
_SHAPES_PAST: Final = f"""
SELECT splitByChar(':', memory_key)[3] AS shape12,
       count() AS runs,
       uniqExact({ACTOR_SUBJECT}) AS principals
FROM loom.memory FINAL
WHERE org = {{org:String}} AND namespace = {{ns:String}}
  AND agent = '-' AND user_id = '-' AND session_id = '-'
  AND startsWith(memory_key, {{prefix:String}})
  AND memory_type = {{type:String}}
  AND startsWith(source_trace, {{trace:String}})
  AND JSONExtractString(value, 'source_id') = {{source_id:String}}
  AND tombstoned_at IS NULL AND status = 'active'
  AND created_at >= now() - toIntervalDay({{days:UInt16}})
  AND shape12 NOT IN {{skip:Array(String)}}
GROUP BY shape12
HAVING runs >= {{min_runs:UInt32}} AND principals >= {{min_principals:UInt32}}
  AND countIf({_COPYABLE}) > 0
ORDER BY runs DESC, shape12
LIMIT {SHAPES_MAX}
"""

# The keys of the newest records of each of some statement shapes, up to `per_shape` of
# each, the newest first: `{shapes}` is one key range per shape (`_shape_ranges`), so the
# read takes those shapes' records and no other of the source's, and `{copyable}` is
# `_COPYABLE`: only a record a draft and a spec may copy answers.
_SHAPE_KEYS: Final = """
SELECT memory_key
FROM loom.memory FINAL
WHERE org = {{org:String}} AND /*label*/
  AND agent = '-' AND user_id = '-' AND session_id = '-'
  AND ({shapes})
  AND memory_type = {{type:String}}
  AND startsWith(source_trace, {{trace:String}})
  AND JSONExtractString(value, 'source_id') = {{source_id:String}}
  AND tombstoned_at IS NULL AND status = 'active' AND {copyable}
ORDER BY version DESC, memory_key
LIMIT {{per_shape:UInt8}} BY splitByChar(':', memory_key)[3]
"""


@dataclass(frozen=True, slots=True)
class ShapeCount:
    """One statement shape of a live source: the 12 hex of its key, its runs and the
    distinct people who ran it."""

    shape12: str
    runs: int
    principals: int


async def shapes_past(
    org: str,
    namespace: str,
    source_name: str,
    source_id: str,
    *,
    min_runs: int,
    min_principals: int,
    days: int,
    skip: Sequence[str],
    ch: _CHClient | None = None,
) -> list[ShapeCount]:
    """The statement shapes of the live source `source_name` in `namespace`, as registered
    now (`source_id`), but those `skip` names by their 12 hex, run at least `min_runs`
    times by at least `min_principals` people in the last `days` days, one of whose runs
    a spec may copy: at most `SHAPES_MAX`, the most runs first."""
    rows = await (ch or _default_client()).query_all(
        _SHAPES_PAST,
        params={
            "org": org,
            "ns": namespace,
            "prefix": key_prefix(source_name),
            "type": PROVEN_QUERY,
            "trace": PROVEN_TRACE,
            "source_id": source_id,
            "days": days,
            "skip": list(skip),
            "min_runs": min_runs,
            "min_principals": min_principals,
        },
    )
    return [
        ShapeCount(shape12=str(r["shape12"]), runs=int(r["runs"]), principals=int(r["principals"]))
        for r in rows
    ]


async def shape_keys(
    org: str,
    namespace: str,
    source_name: str,
    source_id: str,
    shapes: Sequence[str],
    *,
    per_shape: int,
    ch: _CHClient | None = None,
) -> list[str]:
    """The keys of up to `per_shape` records of each statement shape of the live source
    `source_name` in `namespace`, as registered now (`source_id`), that `shapes` names by
    its 12 hex, the newest first."""
    if not shapes:
        return []
    ranges, prefixes = _shape_ranges(source_name, shapes)
    params: dict[str, Any] = {
        "org": org,
        **prefixes,
        "type": PROVEN_QUERY,
        "trace": PROVEN_TRACE,
        "source_id": source_id,
        "per_shape": per_shape,
    }
    own = label_scope.without_shadows(await label_scope.scope(org, [namespace]))
    sql = label_scope.fill(_SHAPE_KEYS.format(shapes=ranges, copyable=_COPYABLE), own, params)
    rows = await (ch or _default_client()).query_all(sql, params=params)
    return [str(r["memory_key"]) for r in rows]


def _shape_ranges(source_name: str, shapes: Sequence[str]) -> tuple[str, dict[str, str]]:
    """The primary-key ranges of the records of `shapes` of `source_name`, one key prefix
    each (`record_key`), as an OR of `startsWith` over parameters `s0`, `s1`, ..., and the
    parameters' values."""
    prefix = key_prefix(source_name)
    prefixes = {f"s{i}": f"{prefix}{shape12}:" for i, shape12 in enumerate(shapes)}
    return " OR ".join(f"startsWith(memory_key, {{{p}:String}})" for p in prefixes), prefixes
