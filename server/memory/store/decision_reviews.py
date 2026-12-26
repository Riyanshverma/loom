"""Every statement of `loom.decision_reviews`, the review records of decisions, and of
the review leg's state row in `loom.code_index_state`.

No statement aliases anything `AS memory_id`: ClickHouse resolves a SELECT alias before
the column of the same name, so WHERE, ORDER BY and LIMIT BY would read a String where
the sort key's UUID column belongs. The id is served as `toString(memory_id) AS mid`.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final, NamedTuple

from server.core import ch_params, label_scope
from server.core.ch_writes import encodable_row
from server.core.repo_base import _CHClient, _default_client
from server.erasure.domain.scopes import ERASED
from server.memory.domain import trust
from server.memory.domain.lineage import EXTRACTOR_ACTORS, EXTRACTOR_AGENT
from server.memory.domain.review_state import (
    AS_ADMIN,
    AS_AGENT,
    CORRECTABLE_FIELDS,
    ReviewRecord,
)
from server.memory.store.sql import attested_sql

log = logging.getLogger(__name__)

TABLE: Final = "loom.decision_reviews"
# The most records one decision's fold reads. Records grow only with state changes
# (repeats write none), so a decision holds a few, rarely tens; 500 is about 250
# confirm-withdraw cycles of people.
# not a setting: past it the decision's read fails closed; sized to what one can hold
MAX_RECORDS_PER_DECISION: Final = 500
# The most rows one records_of statement answers.
# not a setting: about 4 MB an answer; the read goes on from the pair it was cut at
MAX_RECORDS_READ: Final = 20_000
ZERO_UUID: Final = "00000000-0000-0000-0000-000000000000"
# The review leg's state row of one org (namespace '') in loom.code_index_state.
LEG_STATE_TABLE: Final = "loom.code_index_state"
LEG_STATE_KEY: Final = "decision_review_leg"
_COMMITTED: Final = {"async_insert": 0, "wait_for_async_insert": 1}
_SYNC: Final = " SETTINGS lightweight_deletes_sync = 2"

Pair = tuple[str, str]  # (namespace, memory_id)


class RecordsTooMany(ValueError):
    """One decision holds more than MAX_RECORDS_PER_DECISION records: no fold of a cut
    list is safe. `memory_id` names it."""

    def __init__(self, memory_id: str) -> None:
        super().__init__(f"decision {memory_id} holds more than {MAX_RECORDS_PER_DECISION} reviews")
        self.memory_id = memory_id


class RecordsRead(NamedTuple):
    by_id: dict[str, list[ReviewRecord]]  # memory_id -> its records, in (at, review_id) order
    over_cap: frozenset[str]  # memory_ids past MAX_RECORDS_PER_DECISION

    def get(self, memory_id: str) -> list[ReviewRecord]:
        """The decision's records, [] with none; RecordsTooMany when it is over the cap."""
        mid = _uuid_text(memory_id)
        if mid in self.over_cap:
            raise RecordsTooMany(mid)
        return self.by_id.get(mid, [])

    def unread(self, memory_id: str) -> bool:
        """The decision is over the cap: its records were not read."""
        return _uuid_text(memory_id) in self.over_cap


# The `fields` values a record of each action may hold; none for any other action.
_RECORD_FIELDS: Final[Mapping[str, tuple[str, ...]]] = {
    "confirm": (AS_AGENT,),
    "correct": (*CORRECTABLE_FIELDS, AS_AGENT),
    "withdraw": (AS_ADMIN,),
}


def record_row(
    org: str,
    identity: Mapping[str, Any],
    memory_id: str,
    *,
    at: datetime,
    review_id: str,
    action: str,
    via: str,
    actor: str,
    participant: bool = False,
    sha_before: str,
    sha_after: str,
    fields: Sequence[str] = (),
    reason: str = "",
    note: str = "",
    withdraws: str = "",
) -> dict[str, Any]:
    """One record's row. `identity` holds the decision row's namespace, agent, user_id,
    session_id and memory_key. `fields` holds names only, never text: ValueError for any
    other value. The actor is stored case-folded (or ERASED), since the user scrub's
    `label_actors` and every fold compare folded strings."""
    allowed = _RECORD_FIELDS.get(action, ())
    if not set(fields) <= set(allowed):
        raise ValueError(f"a {action} record names no field {sorted(set(fields) - set(allowed))}")
    return {
        "org": org,
        "namespace": str(identity["namespace"]),
        "memory_id": memory_id,
        "at": at,
        "review_id": review_id,
        "agent": str(identity["agent"]),
        "user_id": str(identity.get("user_id") or "-"),
        "session_id": str(identity.get("session_id") or "-"),
        "memory_key": str(identity["memory_key"]),
        "action": action,
        "via": via,
        "actor": actor if actor == ERASED else trust.fold_principal(actor),
        "participant": 1 if participant else 0,
        "sha256_before": sha_before,
        "sha256_after": sha_after,
        "fields": list(fields),
        "reason": reason,
        "note": note,
        "withdraws": withdraws,
    }


def record_of(row: Mapping[str, Any]) -> ReviewRecord:
    """A stored row as the folds read it."""
    at = row["at"]
    return ReviewRecord(
        review_id=str(row["review_id"]),
        memory_id=str(row.get("mid") or row.get("memory_id")),
        action=str(row["action"]),
        via=str(row["via"]),
        actor=str(row["actor"]),
        at=at if at.tzinfo else at.replace(tzinfo=UTC),
        participant=bool(row.get("participant")),
        sha256_before=str(row.get("sha256_before") or ""),
        sha256_after=str(row.get("sha256_after") or ""),
        fields=tuple(str(f) for f in row.get("fields") or ()),
        reason=str(row.get("reason") or ""),
        note=str(row.get("note") or ""),
        withdraws=str(row.get("withdraws") or ""),
    )


async def insert_records(rows: Sequence[Mapping[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Insert the rows, committed before this returns."""
    if rows:
        await (ch or _default_client()).insert(
            TABLE, [encodable_row(dict(r)) for r in rows], settings=_COMMITTED
        )


_RECORDS_SQL: Final = f"""
SELECT namespace, toString(memory_id) AS mid, at, review_id, action, via, actor,
       participant, sha256_before, sha256_after, fields, reason, note, withdraws
FROM {TABLE}
WHERE org = {{org:String}}
  AND (namespace, memory_id) IN {{pairs:Array(Tuple(String, UUID))}}
ORDER BY namespace, mid, at, review_id
LIMIT {{per_decision_plus_one:UInt32}} BY namespace, mid
LIMIT {{read_plus_one:UInt32}}
"""


def _uuid_text(memory_id: str) -> str:
    """The id as `toString(memory_id)` answers it; '' for one that is no UUID (a row read
    without its id), which has no records."""
    try:
        return str(uuid.UUID(str(memory_id)))
    except ValueError:
        return ""


async def records_of(
    org: str, pairs: Sequence[Pair], *, ch: _CHClient | None = None
) -> RecordsRead:
    """The records of each decision of `pairs`, the pairs bound a slice at a time
    (`ch_params.chunks`). A decision past MAX_RECORDS_PER_DECISION is named in `over_cap`
    with no records. An answer past MAX_RECORDS_READ was cut inside its last pair: the
    pairs before it are complete, and that pair and the later ones of its slice are read
    again."""
    client = ch or _default_client()
    wanted = sorted({(ns, mid) for ns, mid in ((ns, _uuid_text(m)) for ns, m in pairs) if mid})
    rows_by: dict[Pair, list[dict[str, Any]]] = {}
    for todo in ch_params.chunks(wanted):
        while todo:
            rows = await client.query_all(
                _RECORDS_SQL,
                {
                    "org": org,
                    "pairs": todo,
                    "per_decision_plus_one": MAX_RECORDS_PER_DECISION + 1,
                    "read_plus_one": MAX_RECORDS_READ + 1,
                },
            )
            if len(rows) > MAX_RECORDS_READ:
                last: Pair = (str(rows[-1]["namespace"]), str(rows[-1]["mid"]))
                rows = [r for r in rows if (str(r["namespace"]), str(r["mid"])) < last]
                todo = todo[todo.index(last) :] if last in todo else []
            else:
                todo = []
            for r in rows:
                rows_by.setdefault((str(r["namespace"]), str(r["mid"])), []).append(r)
    by_id: dict[str, list[ReviewRecord]] = {}
    over: set[str] = set()
    for (_ns, mid), rows in rows_by.items():
        if len(rows) > MAX_RECORDS_PER_DECISION:
            over.add(mid)
            log.warning("decision %s holds more review records than one read folds", mid)
        else:
            by_id.setdefault(mid, []).extend(record_of(r) for r in rows)
    return RecordsRead(by_id, frozenset(over))


# S-R5: the mined decisions whose current content is the correction of the person who
# attests it. The actor of the row's first version proves the extractor mined it: the
# server sets every actor from the token or the pipeline, while the identity a row is
# written under is a request field, and a lineage edge is backfilled for any row under
# that identity that cites a document. The first version is read by the namespaces'
# names alone: the candidates are rows a search already served, and the answer is a fact
# of each one's history. Every IN tuple reads the raw UUID column; `n` is the number of
# candidates, which bounds the distinct ids answered.
_CORRECTED_SQL: Final = f"""
SELECT DISTINCT toString(memory_id) AS mid
FROM {TABLE}
WHERE org = {{org:String}}
  AND (namespace, memory_id) IN {{pairs:Array(Tuple(String, UUID))}}
  AND action = 'correct'
  AND (namespace, memory_id, actor, sha256_after)
      IN {{quads:Array(Tuple(String, UUID, String, String))}}
  AND (namespace, memory_id) IN (
      SELECT namespace, memory_id FROM loom.memory_versions
      WHERE org = {{org:String}} AND /*key*/ AND agent = {{agent:String}}
        AND user_id = '-' AND session_id = '-'
        AND (namespace, memory_key) IN {{keys:Array(Tuple(String, String))}}
      GROUP BY namespace, memory_id
      HAVING argMin(actor, version) IN {{extractors:Array(String)}})
LIMIT {{n:UInt32}}
"""


class Correction(NamedTuple):
    """A decision under the extractor's identity whose attestation is its writer's own,
    as S-R5 reads it: its key, its id, the folded actor and its content hash."""

    namespace: str
    memory_key: str
    memory_id: str
    actor: str
    content_sha256: str


async def corrected_in_review(
    org: str, candidates: Sequence[Correction], *, ch: _CHClient | None = None
) -> set[str]:
    """The memory ids among `candidates` whose content is that actor's correction of a
    decision the extractor mined: a `correct` record of theirs whose `sha256_after` is the
    content, the edit they confirmed in the same review, on a row whose first version an
    actor of `lineage.EXTRACTOR_ACTORS` wrote. A row a person wrote first, such as a
    decision they recorded under the extractor's identity, is never named, and neither is
    one whose first version history no longer holds. Each id as the candidate names it."""
    named: dict[str, str] = {}
    read: list[Correction] = []
    for c in candidates:
        if mid := _uuid_text(c.memory_id):
            named[mid] = c.memory_id
            read.append(c._replace(memory_id=mid))
    if not read:
        return set()
    quads = sorted({(c.namespace, c.memory_id, c.actor, c.content_sha256) for c in read})
    params: dict[str, Any] = {
        "org": org,
        "agent": EXTRACTOR_AGENT,
        "pairs": sorted({(c.namespace, c.memory_id) for c in read}),
        "quads": quads,
        "keys": sorted({(c.namespace, c.memory_key) for c in read}),
        "extractors": sorted(EXTRACTOR_ACTORS),
        "n": len(quads),
    }
    targets = {c.namespace for c in read}
    sql = await label_scope.filled(_CORRECTED_SQL, params, org=org, targets=targets)
    rows = await (ch or _default_client()).query_all(sql, params)
    return {named[str(r["mid"])] for r in rows if str(r["mid"]) in named}


async def attested_without_records(
    org: str, namespace: str, *, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Live decisions of the namespace whose attestation binds their content and that have
    no record: the upgrade backfill's candidates."""
    return await (ch or _default_client()).query_all(
        f"""
        SELECT toString(memory_id) AS mid, agent, user_id, session_id, memory_key,
               verified_by, verified_at, verified_sha256, content_sha256
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND memory_type = 'decision' AND tombstoned_at IS NULL
          AND {attested_sql()}
          AND memory_id NOT IN (SELECT memory_id FROM {TABLE}
              WHERE org = {{org:String}} AND namespace = {{ns:String}})
        LIMIT {{limit:UInt32}}
        """,
        {"org": org, "ns": namespace, "limit": limit},
    )


async def namespaces_with_attested_decisions(org: str, *, ch: _CHClient | None = None) -> list[str]:
    """The namespaces holding an attested decision; read without FINAL, a superset."""
    rows = await (ch or _default_client()).query_all(
        """
        SELECT DISTINCT namespace FROM loom.memory
        WHERE org = {org:String} AND memory_type = 'decision' AND verified_by != ''
        LIMIT 10000
        """,
        {"org": org},
    )
    return sorted(str(r["namespace"]) for r in rows)


def _after_params(after: Pair | None) -> dict[str, Any]:
    """The keyset parameters: a typed UUID always, the zero UUID on the first page, so no
    statement parses text into a UUID."""
    if after is None:
        return {"has_after": 0, "after_ns": "", "after_id": ZERO_UUID}
    return {"has_after": 1, "after_ns": after[0], "after_id": after[1]}


def _decisions_sql(where: str) -> str:
    """The decisions of an org with a record matching `where`, one keyset page after
    `after`, in ClickHouse's (namespace, memory_id) order."""
    return f"""
        SELECT DISTINCT namespace, memory_id, toString(memory_id) AS mid
        FROM {TABLE}
        WHERE org = {{org:String}} AND {where}
          AND ({{has_after:UInt8}} = 0
               OR (namespace, memory_id) > ({{after_ns:String}}, {{after_id:UUID}}))
        ORDER BY namespace, memory_id
        LIMIT {{limit:UInt32}}
        """


_REVIEWED_SINCE_SQL: Final = _decisions_sql("at >= {since:DateTime64(3)}")
_WITH_REJECTS_SQL: Final = _decisions_sql("action = 'reject'")


async def reviewed_since(
    org: str, since: datetime, *, after: Pair | None, limit: int, ch: _CHClient | None = None
) -> list[Pair]:
    """The decisions with a record written at or after `since`, one keyset page after
    `after`, in ClickHouse's (namespace, memory_id) order: the reconcile leg's candidates."""
    rows = await (ch or _default_client()).query_all(
        _REVIEWED_SINCE_SQL,
        {"org": org, "since": since, "limit": limit, **_after_params(after)},
    )
    return [(str(r["namespace"]), str(r["mid"])) for r in rows]


async def decisions_with_rejects(
    org: str, *, after: Pair | None, limit: int, ch: _CHClient | None = None
) -> list[Pair]:
    """The decisions with a reject record, withdrawn or not, one keyset page after `after`:
    the reject sweep's candidates, which a build without the extractor's guards may have
    revived with no new record."""
    rows = await (ch or _default_client()).query_all(
        _WITH_REJECTS_SQL, {"org": org, "limit": limit, **_after_params(after)}
    )
    return [(str(r["namespace"]), str(r["mid"])) for r in rows]


async def reviewed_orgs(*, refused: Collection[str], ch: _CHClient | None = None) -> list[str]:
    """Every org with a review record, but those `refused` names: the orgs the review leg
    visits beside the cascade's."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT org FROM {TABLE} WHERE org NOT IN {{refused:Array(String)}} LIMIT 100000",
        {"refused": sorted(refused)},
    )
    return sorted(str(r["org"]) for r in rows)


async def delete_by_review_ids(
    org: str,
    namespace: str,
    memory_id: str,
    review_ids: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> None:
    """The decision's records of `review_ids`: an upgrade record an erasure reached after
    it was stored."""
    if review_ids:
        await (ch or _default_client()).execute(
            f"DELETE FROM {TABLE} WHERE org = {{org:String}} AND namespace = {{ns:String}}"
            " AND memory_id IN {ids:Array(UUID)} AND review_id IN {rids:Array(String)}" + _SYNC,
            {"org": org, "ns": namespace, "ids": [memory_id], "rids": sorted(set(review_ids))},
        )


async def delete_by_memory_ids(
    org: str, namespace: str, memory_ids: Sequence[str], *, ch: _CHClient | None = None
) -> None:
    """Every record of the decisions, visible on every replica before this returns: a
    purged decision's reviews go with it."""
    client = ch or _default_client()
    for part in ch_params.chunks(sorted(set(memory_ids))):
        await client.execute(
            f"DELETE FROM {TABLE} WHERE org = {{org:String}} AND namespace = {{ns:String}}"
            " AND memory_id IN {ids:Array(UUID)}" + _SYNC,
            {"org": org, "ns": namespace, "ids": part},
        )


async def leg_state(org: str, *, ch: _CHClient | None = None) -> dict[str, Any]:
    """The review leg's stored state of the org; {} with none, or when it is not a JSON
    object (logged): the leg then starts as with no cursor, which repeats work, never
    skips it."""
    row = await (ch or _default_client()).query_one(
        f"SELECT detail FROM {LEG_STATE_TABLE} FINAL WHERE org = {{org:String}}"
        " AND namespace = '' AND state_key = {key:String} LIMIT 1",
        params={"org": org, "key": LEG_STATE_KEY},
    )
    if not row:
        return {}
    try:
        detail = json.loads(str(row["detail"] or "{}"))
    except ValueError:
        detail = None
    if not isinstance(detail, dict):
        log.warning("decision review leg of %s: its stored state is no JSON object", org)
        return {}
    return detail


async def save_leg_state(
    org: str, detail: Mapping[str, Any], *, ch: _CHClient | None = None
) -> None:
    """Store the leg's state as one full version, committed before this returns. It holds
    memory_ids, namespaces and times, never decision text."""
    await (ch or _default_client()).insert(
        LEG_STATE_TABLE,
        [
            {
                "org": org,
                "namespace": "",
                "state_key": LEG_STATE_KEY,
                "state_value": "",
                "detail": json.dumps(detail, sort_keys=True, separators=(",", ":")),
            }
        ],
        settings=_COMMITTED,
    )
