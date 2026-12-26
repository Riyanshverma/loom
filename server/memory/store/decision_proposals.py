"""The statements on `loom.decision_proposals`: versions of a decision that a source stated
and that wait for a reviewer instead of becoming current (docs/architecture/decision-lineage.md,
Versions and their sources). A key holds at most one pending proposal. Each list a caller
sizes is bound a slice at a time, and a slice that answers more than `_PROPOSALS_MAX` rows
raises (`query_all_sliced`). A state change lands only over the version its caller read
(`set_state`)."""

from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.core.ch import own_write_reads
from server.core.ch_writes import committed_insert_settings
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.memory.domain.lineage import MemoryKey, Quote, quotes_from_json, quotes_to_json

TABLE: Final = "loom.decision_proposals"
# Every column of a row, the table's whole set
# (tests/unit/test_repository_column_sets_match_schema.py).
COLUMNS: Final = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "memory_key",
    "proposal_id",
    "base_record_id",
    "record_json",
    "said_at",
    "doc_namespace",
    "source_uri",
    "doc_user_id",
    "quotes",
    "state",
    "decided_by",
    "decided_at",
    "created_at",
    "version",
)
_SELECTED: Final = ", ".join(COLUMNS)
# not a setting: a read of a slice's proposals that answers more is a defect, not a page.
_PROPOSALS_MAX: Final = 100_000


@dataclass(frozen=True, slots=True)
class Proposal:
    key: MemoryKey
    proposal_id: str
    # The current version the proposal would supersede.
    base_record_id: str
    record_json: str
    said_at: datetime
    doc_namespace: str
    source_uri: str
    doc_user_id: str
    quotes: tuple[Quote, ...]
    state: str
    decided_by: str
    decided_at: datetime | None
    created_at: datetime
    version: int


def _decode(r: Mapping[str, Any]) -> Proposal:
    return Proposal(
        key=(
            str(r["namespace"]),
            str(r["agent"]),
            str(r["user_id"]),
            str(r["session_id"]),
            str(r["memory_key"]),
        ),
        proposal_id=str(r["proposal_id"]),
        base_record_id=str(r["base_record_id"]),
        record_json=str(r["record_json"]),
        said_at=r["said_at"],
        doc_namespace=str(r["doc_namespace"]),
        source_uri=str(r["source_uri"]),
        doc_user_id=str(r["doc_user_id"]),
        quotes=quotes_from_json(str(r["quotes"])),
        state=str(r["state"]),
        decided_by=str(r["decided_by"]),
        decided_at=r["decided_at"],
        created_at=r["created_at"],
        version=int(r["version"]),
    )


async def pending_of(
    org: str, namespace: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, list[Proposal]]:
    """The pending proposals of each decision key of `namespace`, by key, any writer's,
    the latest said first; a slice of keys holding more than `_PROPOSALS_MAX` raises."""
    return await _of_keys(org, namespace, keys, " AND state = 'pending'", ch)


async def stored_of(
    org: str, namespace: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, list[Proposal]]:
    """Every stored proposal of each decision key of `namespace`, in any state, by key, as
    `pending_of` orders and bounds them: a superseded one keeps its source's words too."""
    return await _of_keys(org, namespace, keys, "", ch)


async def _of_keys(
    org: str, namespace: str, keys: Sequence[str], state: str, ch: _CHClient | None
) -> dict[str, list[Proposal]]:
    if not keys:
        return {}
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""SELECT {_SELECTED} FROM loom.decision_proposals FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND memory_key IN {{keys:Array(String)}}{state}
        ORDER BY memory_key, said_at DESC, proposal_id
        LIMIT {{lim:UInt32}}""",
        {"org": org, "ns": namespace, "keys": sorted(set(keys))},
        "keys",
        ceiling=_PROPOSALS_MAX,
    )
    out: dict[str, list[Proposal]] = defaultdict(list)
    for r in rows:
        out[str(r["memory_key"])].append(_decode(r))
    return dict(out)


async def of_document(
    org: str, doc_namespace: str, uris: Sequence[str], *, ch: _CHClient | None = None
) -> list[Proposal]:
    """Every proposal quoting one of `uris` of `doc_namespace`, any state, of a decision in
    any namespace of the org; a slice of documents quoted by more than `_PROPOSALS_MAX`
    raises."""
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""SELECT {_SELECTED} FROM loom.decision_proposals FINAL
        WHERE org = {{org:String}} AND doc_namespace = {{dns:String}}
          AND source_uri IN {{uris:Array(String)}}
        LIMIT {{lim:UInt32}}""",
        {"org": org, "dns": doc_namespace, "uris": sorted(set(uris))},
        "uris",
        ceiling=_PROPOSALS_MAX,
    )
    return [_decode(r) for r in rows]


def _row(org: str, p: Proposal) -> dict[str, Any]:
    namespace, agent, user_id, session_id, memory_key = p.key
    return {
        "org": org,
        "namespace": namespace,
        "agent": agent,
        "user_id": user_id,
        "session_id": session_id,
        "memory_key": memory_key,
        "proposal_id": p.proposal_id,
        "base_record_id": p.base_record_id,
        "record_json": p.record_json,
        "said_at": p.said_at,
        "doc_namespace": p.doc_namespace,
        "source_uri": p.source_uri,
        "doc_user_id": p.doc_user_id,
        "quotes": quotes_to_json(p.quotes),
        "state": p.state,
        "decided_by": p.decided_by,
        "decided_at": p.decided_at,
        "created_at": p.created_at,
        "version": p.version,
    }


async def insert(org: str, proposal: Proposal, *, ch: _CHClient | None = None) -> None:
    """Store a new proposal as given, at `time_ns()` when its version is 0."""
    row = _row(org, proposal)
    if not row["version"]:
        row["version"] = time.time_ns()
    await (ch or _default_client()).insert(TABLE, [row], settings=committed_insert_settings())


_SET_COLUMNS: Final = ", ".join(
    {"state": "{state:String}", "version": "version + 1"}.get(c, c) for c in COLUMNS
)
_SET_STATE: Final = f"""INSERT INTO loom.decision_proposals ({_SELECTED})
    SELECT {_SET_COLUMNS}
    FROM loom.decision_proposals FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}} AND agent = {{agent:String}}
      AND user_id = {{user_id:String}} AND session_id = {{session_id:String}}
      AND memory_key = {{key:String}} AND proposal_id = {{pid:String}}
      AND version = {{ver:UInt64}}"""
_STATE_BACK: Final = """SELECT state, version FROM loom.decision_proposals FINAL
    WHERE org = {org:String} AND namespace = {ns:String} AND agent = {agent:String}
      AND user_id = {user_id:String} AND session_id = {session_id:String}
      AND memory_key = {key:String} AND proposal_id = {pid:String}"""


async def set_state(
    org: str, proposal: Proposal, state: str, *, ch: _CHClient | None = None
) -> bool:
    """Rewrite the proposal's stored row with `state` at its read version + 1, only while
    it is still at that version; whether it landed, read back."""
    namespace, agent, user_id, session_id, memory_key = proposal.key
    params = {
        "org": org,
        "ns": namespace,
        "agent": agent,
        "user_id": user_id,
        "session_id": session_id,
        "key": memory_key,
        "pid": proposal.proposal_id,
        "ver": proposal.version,
        "state": state,
    }
    client = ch or _default_client()
    with own_write_reads():
        await client.execute(_SET_STATE, params)
        back = await client.query_one(_STATE_BACK, params)
    return back is not None and (str(back["state"]), int(back["version"])) == (
        state,
        proposal.version + 1,
    )
