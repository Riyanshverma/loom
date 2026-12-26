"""The keys of a live source's proven-query records (`server.live.domain.proven`): a
primary-key range read over the source's key prefix in its namespace, at the shared
identity, since `loom.memory` sorts by (org, namespace, agent, user_id, session_id,
memory_key). The namespace condition is the request's (`label_scope`) over the
namespace's own rows: a record whose label the reader does not hold is left out before
one is kept per shape. A record in the namespace's derived shadow is not read, since an
offer's read receipt names its record under the source's namespace. Only a record the live
plane wrote answers: its type, its reserved trace and its key together, which no caller's
write carries, and of the registration its value names, so a live source of the same name
that was removed leaves its records out. A record classed `high` is read by key alone,
never offered. The caller reads the rows themselves as the request is served them."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final

from server.core import label_scope
from server.core.repo_base import _CHClient, _default_client
from server.live.domain.proven import EXAMPLE_KEYS_READ, key_prefix
from server.memory.domain.delete_marks import PROVEN_TRACE
from server.memory.domain.memory_types import PROVEN_QUERY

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
