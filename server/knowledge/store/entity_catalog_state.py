"""Each entity catalogue's state row (docs/features/knowledge.md#entity-catalogues): one
`loom.code_index_state` row per catalogue, keyed `entity_catalog:<source_name>:<operation>`,
its value the spec digest it was last written for and its detail a `CatalogState`. The row
holds counts, partition names, times and failure codes, never a record value.

Every write is a whole row whose version is the column default. A writer holds the
catalogue's state lease and reads the row under `sequential_reads()` first, so no writer
puts back an older copy.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from pydantic import ValidationError as ShapeError

from server.core import pg_mirrors
from server.core.ch import decision_reads
from server.core.datetimes import naive_utc_now_seconds
from server.core.errors import OverloadedError
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.entity_catalog import STATE_PREFIX, CatalogState
from server.knowledge.store.source_governance import STATE_TABLE

# not a setting: the catalogue rows one deployment-wide or namespace read takes
STATE_SCAN_MAX: Final = 100_000
# not a setting: the catalogues with a held partition one org's incident read takes
HELD_SCAN_MAX: Final = 1_000
# The reason of the OverloadedError `read_state` raises for a row this build cannot read.
STATE_UNREADABLE: Final = "state_unreadable"


def state_key_of(key: str) -> str:
    """The row key of the catalogue `key` (`<source_name>:<operation>`)."""
    return STATE_PREFIX + key


def _decoded(detail: str) -> CatalogState | None:
    """A stored detail as a state; None for a row this build cannot read."""
    try:
        return CatalogState.model_validate_json(detail or "{}")
    except ShapeError:
        return None


def _shown(detail: str) -> CatalogState:
    """A stored detail as a listing shows it: a row this build cannot read as a first
    run's, which no write decides on (each re-reads its row with `read_state`)."""
    state = _decoded(detail)
    return CatalogState() if state is None else state


async def read_state(
    org: str, namespace: str, key: str, *, ch: _CHClient | None = None
) -> CatalogState | None:
    """The state of the catalogue `key` (`<source_name>:<operation>`); None when it has
    no row. A read that decides a write: its caller holds the state lease and reads
    sequentially. OverloadedError (`state_unreadable`) for a row this build cannot read,
    which a later build may have written: read as a first run's, it would pass every
    partition through the removal guard and lose the counts that build keeps. Every
    caller on an op's path reads before it writes anything, so the refusal is resendable
    on an op that is not idempotent too (`retryable`): a server of that build answers the
    same call."""
    with decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT detail FROM {STATE_TABLE} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND state_key = {key:String} "
            "LIMIT 1",
            params={"org": org, "ns": namespace, "key": state_key_of(key)},
        )
    if not rows:
        return None
    state = _decoded(str(rows[0]["detail"]))
    if state is None:
        raise OverloadedError(
            "this catalogue's state was written in a form this server cannot read; retry shortly",
            retry_after_s=30,
            reason=STATE_UNREADABLE,
            retryable=True,
        )
    return state


async def read_namespace(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> dict[str, CatalogState]:
    """{`<source_name>:<operation>`: its state} of every catalogue row of a namespace."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT state_key, detail FROM {STATE_TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND startsWith(state_key, {prefix:String}) LIMIT {limit:UInt32}",
        params={"org": org, "ns": namespace, "prefix": STATE_PREFIX, "limit": STATE_SCAN_MAX},
    )
    return {str(r["state_key"]).removeprefix(STATE_PREFIX): _shown(str(r["detail"])) for r in rows}


# The text fields of a state a pass decides on: which catalogues are due, which to mark
# removed and which removed ones to purge, of which kind. A run and a removal read the
# whole row again under the state lease.
_PASS_FIELDS: Final = (
    "spec_digest",
    "state",
    "last_attempt_at",
    "missing_since",
    "entity_kind",
    "removed_at",
)
# Its flags.
_PASS_FLAGS: Final = ("requested", "purged")
# What `read_all` selects of each row: its key and the fields a pass decides on.
_PASS_COLUMNS: Final = ", ".join(
    [
        "org",
        "namespace",
        "state_key",
        *(f"JSONExtractString(detail, '{f}') AS {f}" for f in _PASS_FIELDS),
        *(f"JSONExtractBool(detail, '{f}') AS {f}" for f in _PASS_FLAGS),
    ]
)


async def read_all(
    *, ch: _CHClient | None = None
) -> tuple[dict[tuple[str, str, str], CatalogState], bool]:
    """(org, namespace, `<source_name>:<operation>`) -> its state, of the catalogue rows of
    the deployment, from one statement over the prefix, and whether that is every row.
    Each state holds only the fields a pass decides on, never the partitions or the drop
    counts; a field the row lacks or cannot hold is at its default. Past STATE_SCAN_MAX
    rows it keeps the newest written: every catalogue that runs rewrites its row each
    refresh, so the rows left out are those of catalogues removed long ago or of orgs that
    take no work."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_PASS_COLUMNS} FROM {STATE_TABLE} FINAL "
        "WHERE startsWith(state_key, {prefix:String}) "
        "ORDER BY updated_at DESC LIMIT {limit:UInt32}",
        params={"prefix": STATE_PREFIX, "limit": STATE_SCAN_MAX + 1},
    )
    states: dict[tuple[str, str, str], CatalogState] = {}
    for r in rows[:STATE_SCAN_MAX]:
        key = (str(r["org"]), str(r["namespace"]), str(r["state_key"]).removeprefix(STATE_PREFIX))
        held = {f: str(r[f]) for f in _PASS_FIELDS if r[f]}
        flags = {f: bool(r[f]) for f in _PASS_FLAGS}
        states[key] = CatalogState.model_validate({**held, **flags})
    return states, len(rows) <= STATE_SCAN_MAX


def _row(org: str, namespace: str, key: str, state: CatalogState) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": namespace,
        "state_key": state_key_of(key),
        "state_value": state.spec_digest,
        "detail": state.model_dump_json(),
        "updated_at": naive_utc_now_seconds(),
    }


async def write_catalog_state(
    org: str, namespace: str, key: str, state: CatalogState, *, ch: _CHClient | None = None
) -> None:
    """Insert the whole state row of the catalogue `key`; the caller holds its state lease."""
    await (ch or _default_client()).insert(STATE_TABLE, [_row(org, namespace, key, state)])


async def held_catalogues(
    org: str,
    *,
    scope: str,
    scope_params: Mapping[str, Any],
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], CatalogState]:
    """(namespace, `<source_name>:<operation>`) -> its state, of the org's catalogues that
    hold a partition in the active namespaces `scope`, a WHERE fragment on `namespace`,
    admits, at most HELD_SCAN_MAX."""
    sql = f"""
SELECT namespace, state_key, detail
FROM {STATE_TABLE} FINAL
WHERE org = {{org:String}}
  AND startsWith(state_key, {{prefix:String}})
  AND JSONLength(detail, 'held') > 0{scope}
  AND namespace NOT IN (
      SELECT namespace FROM loom.namespaces FINAL
      WHERE org = {{org:String}} AND active = false
  )
ORDER BY namespace, state_key
LIMIT {{limit:UInt32}}
"""
    # Under the Postgres authority the namespaces are the head's mirror, read for this org.
    with pg_mirrors.reading(pg_mirrors.orgs([org])):
        rows = await (ch or _default_client()).query_all(
            sql,
            params={**scope_params, "org": org, "prefix": STATE_PREFIX, "limit": HELD_SCAN_MAX},
        )
    return {
        (str(r["namespace"]), str(r["state_key"]).removeprefix(STATE_PREFIX)): _shown(
            str(r["detail"])
        )
        for r in rows
    }
