"""The version reader: every stored version of a decision key with its lineage edges, its
texts, its people fields and the memory versions that hold its text, over the shipped
reads (docs/architecture/decision-lineage.md, Versions and their sources).

A decision is one writer's at a key, and its versions are that writer's active and
superseded records: each writer whose record of a key is active is answered on its own,
under its decision key, and a writer with no active record answers none. A version's said
time is its record's `valid_at`; versions are listed by said time (the write time of one
that stores none), then write time, and the current version is the active record, as the
key's record history answers it. Every statement runs as a decision statement
(`ch.decision_reads`), the independent reads of a page at once."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, Final

from server.core.ch import decision_reads
from server.core.datetimes import as_aware_utc
from server.memory.app.decisions import parse_record_json
from server.memory.domain import decision_versions
from server.memory.domain.decision_people import read_people
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_versions import EdgeRead, VersionRead
from server.memory.domain.lineage import LineageEdge, MemoryKey
from server.memory.domain.redaction_lineage import RecordStamp, Version, versions_of_records
from server.memory.store import decision_proposals, decision_sources, records
from server.memory.store.decision_proposals import Proposal
from server.memory.store.records import KindRecord

# not a setting: the keys one round of reads binds
KEYS_PAGE: Final = 1_000
TEXT_FIELDS: Final = ("scenario", "reasoning", "outcome", "alternatives")


def _edge(e: LineageEdge) -> EdgeRead:
    return EdgeRead(
        doc_namespace=e.doc_namespace,
        source_uri=e.source_uri,
        origin=e.origin,
        state=e.state,
        scope=e.scope,
        stance=e.stance,
        said_at=e.said_at,
        speaker=e.speaker,
        speaker_keys=e.speaker_keys,
        quotes=e.quotes,
        record_ids=e.record_ids,
    )


def record_texts(record: Mapping[str, Any]) -> dict[str, str]:
    """The text fields of a decision's stored record, as a version reads them."""
    return {f: str(record.get(f) or "") for f in TEXT_FIELDS}


def key_versions(
    writer_agent: str,
    held: Sequence[KindRecord],
    edges: Sequence[LineageEdge],
    history: Sequence[Version],
    first: Mapping[str, int],
) -> list[VersionRead]:
    """One key's versions, oldest first: its writer's `held` records (active and
    superseded, as `records.kind_record_history` reads them), the `edges` of the key, the
    key's memory `history` of that writer and each record's first version (`first`; its
    stored one when the history holds none)."""
    stamps = [
        decision_versions.VersionStamp(
            r.record_id, as_aware_utc(r.valid_at), as_aware_utc(r.created_at)
        )
        for r in held
    ]
    active = next((r.record_id for r in held if r.status == "active"), None)
    current = decision_versions.current(stamps, active_id=active)
    held_versions = versions_of_records(
        history,
        [
            RecordStamp(r.record_id, first.get(r.record_id, r.version), r.record_json, SCHEMA_NAME)
            for r in held
        ],
    )
    by_id = {r.record_id: r for r in held}
    out = []
    for stamp in decision_versions.oldest_first(stamps):
        r = by_id[stamp.record_id]
        record = parse_record_json(r.record_json)
        out.append(
            VersionRead(
                version_id=r.record_id,
                said_at=stamp.said_at,
                ingested_at=stamp.ingested_at,
                status=r.status,
                current=r.record_id == current,
                texts=record_texts(record),
                people=read_people(record, writer_agent=writer_agent),
                edges=tuple(
                    _edge(e)
                    for e in edges
                    if decision_versions.supports(e, r.record_id, active_id=active)
                ),
                memory_versions=held_versions.get(r.record_id, ()),
                source_gone=bool(record.get("source_gone")),
                scrubbed=bool(record.get("scrubbed")),
            )
        )
    return out


def proposal_version(p: Proposal, writer_agent: str) -> VersionRead:
    """A proposal as a version entry, its state as its status, with its source as its one
    edge."""
    record = parse_record_json(p.record_json)
    return VersionRead(
        version_id=p.proposal_id,
        said_at=p.said_at,
        ingested_at=p.created_at,
        status=p.state,
        current=False,
        texts=record_texts(record),
        people=read_people(record, writer_agent=writer_agent),
        edges=(
            EdgeRead(
                doc_namespace=p.doc_namespace,
                source_uri=p.source_uri,
                origin="",
                state=p.state,
                scope=str(record.get("scope") or ""),
                stance="",
                said_at=p.said_at,
                speaker="",
                speaker_keys=(),
                quotes=p.quotes,
                record_ids=(),
            ),
        ),
        memory_versions=(),
        proposal=True,
    )


async def versions(
    org: str, namespace: str, keys: Sequence[str], *, with_proposals: bool = False
) -> dict[MemoryKey, list[VersionRead]]:
    """Every stored version of the decisions of `keys` (memory keys), by decision key
    (namespace, agent, user_id, session_id, memory key): one per writer holding an active
    record of the key, oldest first, keys in batches of `KEYS_PAGE`; with
    `with_proposals`, that writer's proposals after them, in any state, as a person erasure
    judges them (a superseded one keeps its source's words). A writer with no active
    record of the key is absent."""
    out: dict[MemoryKey, list[VersionRead]] = {}
    wanted = sorted(set(keys))
    with decision_reads():
        for start in range(0, len(wanted), KEYS_PAGE):
            out |= await _page(org, namespace, wanted[start : start + KEYS_PAGE], with_proposals)
    return out


async def _proposals(
    org: str, namespace: str, keys: list[str], wanted: bool
) -> dict[str, list[Proposal]]:
    return await decision_proposals.stored_of(org, namespace, keys) if wanted else {}


async def _page(
    org: str, namespace: str, keys: list[str], with_proposals: bool
) -> dict[MemoryKey, list[VersionRead]]:
    active = await records.active_decision_records(org, namespace, keys)
    named: list[MemoryKey] = sorted({(namespace, *r.identity, r.memory_key) for r in active})
    if not named:
        return {}
    held_keys = sorted({k[4] for k in named})
    held, edges, histories, first, proposals = await asyncio.gather(
        records.kind_record_history(org, namespace, SCHEMA_NAME, [(k[4], *k[1:4]) for k in named]),
        decision_sources.edges_of_decisions(org, named),
        records.writer_versions(org, namespace, [(*k[1:4], k[4]) for k in named]),
        records.first_versions(org, namespace, SCHEMA_NAME, held_keys),
        _proposals(org, namespace, held_keys, with_proposals),
    )
    by_key: dict[MemoryKey, list[KindRecord]] = defaultdict(list)
    for r in held:
        by_key[(namespace, *r.identity, r.memory_key)].append(r)
    proposed: dict[MemoryKey, list[Proposal]] = defaultdict(list)
    for of_key in proposals.values():
        for p in of_key:
            proposed[p.key].append(p)
    out: dict[MemoryKey, list[VersionRead]] = {}
    for k in named:
        _ns, agent, user_id, session_id, memory_key = k
        out[k] = key_versions(
            agent,
            by_key.get(k, []),
            edges.get(k, []),
            histories.get((agent, user_id, session_id, memory_key), []),
            first,
        )
        out[k] += [proposal_version(p, agent) for p in proposed.get(k, [])]
    return out
