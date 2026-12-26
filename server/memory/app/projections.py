"""Memory projections: the derived rows a memory write fans out to.

A memory write lands its memory row first; its projections are the rows
derived from it afterwards — verbatim conversation chunks
(loom.memory_chunks, written by server/memory/app/chunk_projection.py),
entity edges, entity triples (with their interval repairs and supersession
closes), entity vectors and entity types. They are best-effort:
a projection that fails is logged to loom.memory_projection_failures and retried
from server.memory.app.projection_failures, which calls these same writers. Entity
types are the exception: `write_entity_types` records no replay, since a failure loses
that write's votes only and an entity keeps its type while another live row gives it.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import uuid
from collections.abc import Collection, Iterable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple

from server.core.ch_params import chunks
from server.core.ch_writes import async_insert_settings, committed_insert_settings
from server.core.datetimes import naive_utc_now, parse_iso_dt
from server.core.hashing import sha256_value
from server.core.repo_base import query_all_sliced
from server.core.vectors.index import class_index
from server.embedding.documents import fit_inputs
from server.identity.app.namespace_ontology import relation_map_or_identity
from server.identity.domain.ontology_notes import named_set
from server.identity.domain.relation_map import IDENTITY
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry, _BulkSetResult
from server.memory.app import conflicts as _conflicts
from server.memory.app import graph_write_marks
from server.memory.app.projection_errors import TriplesInsertFailed, TriplesRepairFailed
from server.memory.domain.entity_sentinels import public_entities
from server.memory.domain.graph_quality import (
    MAX_TRIPLES_PER_ROW,
    as_stated,
    canonical_entity_text,
    ended_verb,
    observation_key,
    order_ended_before_dated,
    restates_current,
)
from server.memory.domain.memory_types import judged_alone
from server.memory.domain.past_time import start_before_end
from server.memory.domain.temporal_sql import EDGE_HOLDER_SQL, GRAPH_HOLDER_SQL
from server.memory.domain.triples_follow_rows import SortKey
from server.memory.store import entity_type_rows
from server.memory.store.sql import final_sql, heads_sql
from server.observability import metrics

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from server.identity.domain.relation_map import RelationMap
    from server.memory.domain import triples_follow_rows as tfr
    from server.memory.domain.graph_quality import IntervalRepair
    from server.memory.store.rows import MemoryRow


def entity_list(raw_entities: Sequence[Any]) -> list[str]:
    """The canonical names of `raw_entities` as written, each once, in order; a name
    shorter than two characters is none."""
    out: list[str] = []
    for raw in raw_entities:
        name = canonical_entity_text(str(raw))
        if len(name) >= 2 and name not in out:
            out.append(name)
    return out


def graph_insert_settings(table: str, *, wait: bool, dedup_token: str) -> dict[str, Any]:
    """Insert settings for the plain-MergeTree graph tables, where every row
    counts as an observation. A replay (`dedup_token`, the projection
    repair) inserts synchronously under a per-table deduplication token, so
    a replay that ran and then failed to resolve does not count its rows
    twice (ClickHouse drops a block whose token it has seen). A waited
    insert takes the live wait bounds whatever `ch_batched_inserts` says."""
    if dedup_token:
        return {
            "async_insert": 0,
            "insert_deduplicate": 1,
            "insert_deduplication_token": f"{dedup_token}:{table}",
        }
    if wait:
        return async_insert_settings()
    return {"async_insert": 1, "wait_for_async_insert": 0}


def edge_nodes(entry: Any) -> list[str]:
    """The sorted graph nodes `write_entity_edges` pairs for `entry`: its entities as
    written and its facet nodes. Fewer than two means it writes no edge."""
    from server.memory.domain.graph_quality import is_lexical_junk_entity

    # A pronoun, interjection or contraction fragment the
    # extractor emitted as an entity or topic is never a graph node.
    ents = [e for e in entity_list(entry.entities or []) if not is_lexical_junk_entity(e)]
    # Facet nodes join the co-occurrence plane as ordinary entity nodes,
    # canonicalized identically so write and read land on one node:
    # code-native files + concepts (coding facts), and the extractor's
    # `topics` — the concept phrases a fact is ABOUT — for every fact,
    # so two memories about one idea connect even when
    # they name different entities.
    facet_nodes: list[str] = []
    for raw in [
        *(getattr(entry, "files", None) or []),
        *(getattr(entry, "concepts", None) or []),
        *(getattr(entry, "topics", None) or []),
    ]:
        node = canonical_entity_text(str(raw))
        if (
            len(node) >= 2
            and node not in ents
            and node not in facet_nodes
            and not is_lexical_junk_entity(node)
        ):
            facet_nodes.append(node)
    return sorted(set(ents) | set(facet_nodes))


async def write_entity_edges(
    input: MemoryBulkSetInput,
    results: list[_BulkSetResult],
    *,
    ch: Any,
    wait_visible: bool = True,
    dedup_token: str = "",
    linked: Collection[tuple[str, str]] = (),
) -> None:
    """Emit pairwise entity edges + edge-to-memory rows per entry, and the row links
    (`entity_edge_rows`) of an entry whose result names its row.

    Per memory with N entities, emits C(N, 2) canonical pairs
    (entity_a <= entity_b lexically), capped at _MAX_PAIRS_PER_MEMORY.
    Always-on side effect of writes; read-side (search_mode=graph) is opt-in.
    Fail-open. `wait_visible` (the default) acks only once the async-insert
    buffer has flushed, so the rows are readable before the graph write mark
    the insert leaves is recorded. `bulk_set` pays nothing for it: its
    triples, awaited beside its edges, wait already. `linked`: the pairs the
    one entry's row already links at its value. They count toward the cap and
    get no row: a second observation would add to their weight.
    """
    now = naive_utc_now()
    edges: list[dict[str, Any]] = []
    edge_memories: list[dict[str, Any]] = []
    edge_rows: list[dict[str, Any]] = []
    _MAX_PAIRS_PER_MEMORY = 100

    for entry, result in zip(input.entries, results, strict=True):
        ents = edge_nodes(entry)
        if len(ents) < 2:
            continue
        # Edge validity window from the memory's valid_at / valid_to (extractor
        # populates valid_to on closed-window state changes). NULL = still valid.
        entry_valid_from = parse_iso_dt(getattr(entry, "valid_at", "") or "")
        entry_valid_to = parse_iso_dt(getattr(entry, "valid_to", "") or "")
        # Enumerate pairs by OFFSET, not by first index. Both orders visit the
        # same C(N,2) pairs, but the cap truncates, and `ents` is sorted — so
        # i-major order would spend the whole budget on the alphabetically-first
        # entities, making a node's co-occurrence weight a function of its
        # spelling. Offset-major gives
        # every entity ~2 edges per completed offset, so a truncated
        # neighbourhood is merely smaller instead of skewed.
        n = len(ents)
        pair_count = 0
        for offset in range(1, n):
            if pair_count >= _MAX_PAIRS_PER_MEMORY:
                break
            for i in range(n - offset):
                if pair_count >= _MAX_PAIRS_PER_MEMORY:
                    break
                a, b = ents[i], ents[i + offset]  # sorted, so a <= b
                pair_count += 1
                if (a, b) in linked:
                    continue
                edges.append(
                    entity_edge_row(
                        input.org,
                        input.namespace,
                        a,
                        b,
                        last_seen=now,
                        valid_from=entry_valid_from,
                        valid_to=entry_valid_to,
                    )
                )
                edge_memories.append(
                    {
                        "org": input.org,
                        "namespace": input.namespace,
                        "entity_a": a,
                        "entity_b": b,
                        "memory_key": result.memory_key,
                        "seen_at": now,
                    }
                )
                if result.memory_id:
                    edge_rows.append(
                        edge_row_link(
                            input.org,
                            input.namespace,
                            result.memory_id,
                            value_sha256(entry),
                            (a, b),
                            key=_row_key(input, result),
                        )
                    )

    if not edges:
        return

    # Plain MergeTree: every row is one observation (co_occur = 1); readers
    # aggregate (sum(co_occur) GROUP BY pair) at query time.
    # Concurrent because these are two independent tables with no ordering
    # requirement between them, and against ClickHouse Cloud each insert is a
    # ~50ms round trip on the `memory.set` path.
    from server.observability.otel import traced as _traced

    with _traced("ch.insert.entity_edges", pairs=len(edges)):
        # The row links land before the edges: a close that ends an edge looks for them
        # once its UPDATE is queued (`end_edges`). Waited, so they are readable when the
        # edges go in; a replay's repeat collapses in the ReplacingMergeTree.
        if edge_rows:
            await ch.insert("loom.entity_edge_rows", edge_rows, settings=async_insert_settings())
        await asyncio.gather(
            ch.insert(
                "loom.entity_edges",
                edges,
                settings=graph_insert_settings(
                    "entity_edges", wait=wait_visible, dedup_token=dedup_token
                ),
            ),
            ch.insert(
                "loom.entity_edge_memories",
                edge_memories,
                settings=graph_insert_settings(
                    "entity_edge_memories", wait=wait_visible, dedup_token=dedup_token
                ),
            ),
        )


def entity_edge_row(
    org: str,
    namespace: str,
    entity_a: str,
    entity_b: str,
    *,
    last_seen: datetime,
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
    co_occur: int = 1,
    restore_id: str = "",
) -> dict[str, Any]:
    """One `loom.entity_edges` row for the canonical pair (entity_a <= entity_b). A
    fresh observation is never born superseded (`invalid_at` NULL):
    _repair_contradictory_edges stamps the OLDER pair. `co_occur` is the weight the
    readers sum; an Undo's observation carries 0 when the edge is open with weight,
    and the Undo's id (`restore_id`)."""
    return {
        "org": org,
        "namespace": namespace,
        "entity_a": entity_a,
        "entity_b": entity_b,
        "co_occur": co_occur,
        "last_seen": last_seen,
        "valid_from": valid_from,
        "valid_to": valid_to,
        "invalid_at": None,
        "restore_id": restore_id,
    }


def _row_key(input: Any, result: Any) -> SortKey:
    """The sort key of the row a write's entry was stored as: the write's identity and
    the entry's memory key."""
    return SortKey(
        str(input.agent), str(input.user_id), str(input.session_id), str(result.memory_key)
    )


def restated_types(
    types: Mapping[str, str], sent: Iterable[str], typed: Collection[str]
) -> dict[str, str]:
    """What a sent `entity_types` map writes over a key that held a row, which keeps its
    id: the `types` that resolved (canonical entity -> type), and a clear for each entity
    of `typed` (those a typing names in the value the row now holds, of the names the
    write or that row names, `entity_type_rows.typed_names`) the map leaves out. An entity
    the map names (`sent`, as written) whose type did not resolve keeps its typing: its
    pair drew a note and is not stored."""
    left_out = set(typed).difference(map(canonical_entity_text, sent))
    return {**dict.fromkeys(left_out, ""), **types}


class _Revising(NamedTuple):
    """A bulk entry's typing of the stored row it revises or restates under that row's id."""

    row: dict[str, Any]  # the identity and value of the row typed
    types: dict[str, str]
    sent: Mapping[str, str] | None  # the writer's map; None for an extraction's types
    clearable: frozenset[str]  # what the map may clear: the entities it or the row names


async def write_entity_types(
    input: MemoryBulkSetInput,
    typed: Sequence[tuple[_BulkSetEntry, str, str]],
    stored: Mapping[str, MemoryRow],
    *,
    typed_at: datetime,
    ch: Any,
) -> None:
    """The `entity_type_rows` of each of `typed` (an entry, the id of the row holding its
    value, that value's digest) at `typed_at`. A stored row's typing needs one read for the
    batch (`entity_type_rows.typed_names`): its stamp must pass the row's latest typing, and
    a writer's map clears what it leaves out (`restated_types`), as a point write's. A new
    id has no type row to read, so a failed read still inserts those rows, then raises."""
    rows: list[dict[str, Any]] = []
    revising: list[_Revising] = []
    names: set[str] = set()  # what the read asks of the revised rows' typings
    for entry, memory_id, sha in typed:
        types = entry._types
        if types is None:  # it gave no type, or the vocabulary accepts none
            continue
        row = {
            "org": input.org,
            "namespace": input.namespace,
            "agent": str(input.agent),
            "user_id": str(input.user_id),
            "session_id": str(input.session_id),
            "memory_key": entry.memory_key,
            "memory_id": memory_id,
            "content_sha256": sha,
        }
        held = stored.get(entry.memory_key)
        if held is not None and held.memory_id == memory_id:
            clearable: frozenset[str] = frozenset()  # an extraction's types clear nothing
            if entry.entity_types is not None:  # a writer's map: what it or the row names
                named = [*entry.entities, *public_entities(held.entities)]
                clearable = named_set(named, entry.relations)
            revising.append(_Revising(row, types, entry.entity_types, clearable))
            names.update(types)  # the stamp: the vote orders one entity's typings of a row
            names.update(clearable)
        else:  # a new row's id: no type row names it yet
            rows.extend(entity_type_rows.type_rows(row, types, typed_at=typed_at))
    if revising:
        values = {(r.row["memory_id"], r.row["content_sha256"]) for r in revising}
        try:
            typings = await entity_type_rows.typed_names(
                ch, org=input.org, namespace=input.namespace, values=values, names=names
            )
        except Exception:
            # The new ids' rows needed no read: they land, and the caller notes the drop.
            if rows:
                await entity_type_rows.insert_rows(ch, rows)
            raise
        for r in revising:
            value = (r.row["memory_id"], r.row["content_sha256"])
            types = r.types
            # A writer's map sets the value's types; an extraction's add to them. The read
            # asked every entry's names, so an entry clears only those it may clear.
            if r.sent is not None:
                typed_here = typings.named.get(value, set()) & r.clearable
                types = restated_types(types, r.sent, typed_here)
            at = entity_type_rows.typed_after(typings.latest.get(value[0]), typed_at)
            rows.extend(entity_type_rows.type_rows(r.row, types, typed_at=at))
    if rows:
        await entity_type_rows.insert_rows(ch, rows)


def edge_row_link(
    org: str,
    namespace: str,
    memory_id: str,
    content_sha256: str,
    pair: tuple[str, str],
    *,
    key: SortKey,
) -> dict[str, Any]:
    """The `entity_edge_rows` row saying the row `memory_id`, stored at the sort key
    `key` and holding the value `content_sha256` hashes, named both entities of
    `pair`. A read finds the row by `key`, so every link carries its row's."""
    return {
        "org": org,
        "namespace": namespace,
        "memory_id": memory_id,
        "user_id": key.user_id,
        "content_sha256": content_sha256,
        "entity_a": pair[0],
        "entity_b": pair[1],
        "agent": key.agent,
        "session_id": key.session_id,
        "memory_key": key.memory_key,
    }


def entity_triple_row(
    org: str,
    namespace: str,
    subject: str,
    relation: str,
    obj: str,
    *,
    provenance: str,
    confidence: float,
    adapter_name: str,
    last_seen: datetime,
    seen_at: datetime,
    valid_from: Any = None,
    valid_to: Any = None,
    co_occur: int = 1,
    restore_id: str = "",
) -> dict[str, Any]:
    """One `loom.entity_triples` row as every triple writer inserts it. A fresh
    triple is never born superseded (`invalid_at` NULL): the contradiction
    repair stamps the older row. `seen_at` is the write's arrival to the
    microsecond, which orders values (`observation_key`); `last_seen` is its
    second. `co_occur` is the weight the readers sum; an Undo's observation
    carries 0 when the fact is open with weight, and the Undo's id (`restore_id`)."""
    return {
        "org": org,
        "namespace": namespace,
        "subject": subject,
        "relation": relation,
        "object": obj,
        "provenance": provenance,
        "co_occur": co_occur,
        "last_seen": last_seen,
        "seen_at": seen_at,
        "confidence": confidence,
        "adapter_name": adapter_name,
        "valid_from": valid_from,
        "valid_to": valid_to,
        "invalid_at": None,
        "restore_id": restore_id,
    }


def value_sha256(entry: Any) -> str:
    """The content version a projection of `entry` belongs to: the `content_sha256`
    of the row its value wrote, which the row's triple links carry."""
    return sha256_value(entry.value)


def triple_row_link(
    org: str,
    namespace: str,
    memory_id: str,
    content_sha256: str,
    triple: tuple[str, str, str],
    *,
    key: SortKey,
    inferred: bool = False,
) -> dict[str, Any]:
    """The `entity_triple_rows` row saying the row `memory_id`, stored at the sort key
    `key` and holding the value `content_sha256` hashes, stated `triple` (or,
    `inferred`, that the triple plane wrote it for that row)."""
    subject, relation, obj = triple
    return {
        "org": org,
        "namespace": namespace,
        "memory_id": memory_id,
        "user_id": key.user_id,
        "content_sha256": content_sha256,
        "subject": subject,
        "relation": relation,
        "object": obj,
        "inferred": inferred,
        "agent": key.agent,
        "session_id": key.session_id,
        "memory_key": key.memory_key,
    }


async def write_entity_triples(
    input: MemoryBulkSetInput,
    results: list[_BulkSetResult],
    *,
    ch: Any,
    dedup_token: str = "",
    arrived_at: datetime | None = None,
    inserted_at: datetime | None = None,
    repaired: list[IntervalRepair] | None = None,
) -> None:
    """Insert the write's (subject, relation, object) triples and repair the intervals
    they contradict. A failed insert raises `TriplesInsertFailed`; its replay passes
    `arrived_at` to date the triples as the write did, and their key links are seen when
    the replay lands them. A failed repair raises `TriplesRepairFailed`; its replay
    passes `inserted_at` and `repaired` and only finishes the repair. Both are recorded
    by every caller for replay. Subjects and objects are stored as written."""
    from server.memory.domain.graph_quality import facet_triples, stored_triple, triple_kept
    from server.settings import settings as _settings

    # adapter_name = the extractor model, so an operator can roll back triples
    # from a specific extractor. No per-relation confidence yet; carry the
    # parent memory's through.
    _adapter = _settings.llm_model

    # The arrival orders this write's values, to the microsecond; a replay reuses it.
    # Each triple is seen one microsecond after the one stated before it, so the stored
    # key keeps the write's order. `last_seen` and `invalid_at` store the arrival's
    # second, even when a long write's last offsets run into the next second; an
    # undated triple starts in the second of its own `seen_at`.
    arrived = inserted_at or arrived_at or naive_utc_now()
    now = arrived.replace(microsecond=0)
    triples: list[dict[str, Any]] = []
    triple_memories: list[dict[str, Any]] = []
    triple_rows: list[dict[str, Any]] = []
    # The triples whose own verb states a state that has ended (`ended_verb`).
    ended: set[int] = set()
    from server.memory.domain import triple_provenance as _tp

    # A key link is seen when it lands, a replay's too: the relink worker's later sweeps
    # read the key links seen since the sweep before began (`graph_relink`).
    linked_at = naive_utc_now().replace(microsecond=0)
    # One snapshot read folds the write's verbs and judges the closes they make; with no
    # relation stated, nothing folds and the repair reads it if a triple needs it.
    read = (
        await relation_map_or_identity(input.org, input.namespace)
        if any(entry.relations for entry in input.entries)
        else None
    )
    fold = (read or IDENTITY).fold_for_write
    folded = 0  # stated triples stored under their verb's name in place of an alias
    for entry, result in zip(input.entries, results, strict=True):
        rels = list(entry.relations or [])
        entry_files = [str(p) for p in (getattr(entry, "files", None) or []) if str(p).strip()]
        entry_concepts = [
            str(c) for c in (getattr(entry, "concepts", None) or []) if str(c).strip()
        ]
        entry_topics = [str(t) for t in (getattr(entry, "topics", None) or []) if str(t).strip()]
        if not rels and not entry_files and not entry_concepts and not entry_topics:
            continue
        # Parent-memory confidence flows to each derived triple (default 1.0).
        _conf = float(getattr(entry, "confidence", 1.0) or 1.0)
        # Triple validity from the parent's valid_at/valid_to, falling back to
        # temporal_anchor (an event triple is valid from the date it's ABOUT,
        # and non-pipeline writers often carry only the anchor). NULL = always,
        # and NULL for an anchor that is not before the end: a fact said to have
        # ended on a date anchors to that date.
        _entry_valid_to = parse_iso_dt(getattr(entry, "valid_to", "") or "")
        _entry_valid_from = parse_iso_dt(getattr(entry, "valid_at", "") or "") or start_before_end(
            parse_iso_dt(getattr(entry, "temporal_anchor", "") or ""), _entry_valid_to
        )
        kept = 0

        # Bind per-iteration values as defaults so the closure captures THIS
        # entry's window/result, not the loop's last (B023).
        # The fact's own prose, normalised once, decides whether
        # an extractor relation is `extracted` (both endpoints in the text) or
        # `inferred`; loom-minted facet edges are `facet`.
        _carrier_norm = _tp.normalize(_tp.carrier_text(getattr(entry, "value", "")))
        entry_row = _row_key(input, result)

        def _append_triple(
            s: str,
            v: str,
            o: str,
            conf: float,
            *,
            provenance: str = "",
            ended_: bool = False,
            _cn: str = _carrier_norm,
            _vf: Any = _entry_valid_from,
            _vt: Any = _entry_valid_to,
            _mk: Any = result.memory_key,
            _row: SortKey = entry_row,
            _mid: str = result.memory_id,
            _sha: str = value_sha256(entry) if result.memory_id else "",
        ) -> None:
            nonlocal kept
            if kept >= MAX_TRIPLES_PER_ROW:
                return
            if not triple_kept(s, v, o):
                return
            if not provenance:
                provenance = _tp.classify(s, o, _cn)
            if ended_:
                ended.add(len(triples))
            triples.append(
                entity_triple_row(
                    input.org,
                    input.namespace,
                    s,
                    v,
                    o,
                    provenance=provenance,
                    confidence=conf,
                    adapter_name=_adapter,
                    last_seen=now,
                    seen_at=arrived + timedelta(microseconds=len(triples)),
                    valid_from=_vf,
                    valid_to=_vt,
                )
            )
            triple_memories.append(
                {
                    "org": input.org,
                    "namespace": input.namespace,
                    "subject": s,
                    "relation": v,
                    "object": o,
                    "memory_key": _mk,
                    "seen_at": linked_at,
                    "confidence": conf,
                    "adapter_name": _adapter,
                }
            )
            # A facet edge is the agent's, shared by every row that names it: no row's.
            if _mid and provenance != _tp.FACET:
                triple_rows.append(
                    triple_row_link(input.org, input.namespace, _mid, _sha, (s, v, o), key=_row)
                )
            kept += 1

        for rel in rels:
            if kept >= MAX_TRIPLES_PER_ROW:
                break
            if not isinstance(rel, (list, tuple)) or len(rel) != 3:
                continue
            # The verb's one stem: extraction and point writes pass it as written; an
            # alias's lands under its verb's form. A stated triple's confidence is at
            # most 1; an entry's is unbounded.
            if stored := stored_triple(str(rel[0]), str(rel[1]), str(rel[2])):
                subject, verb, obj = stored
                stored_verb = fold(verb)
                folded += stored_verb != verb
                _append_triple(
                    subject, stored_verb, obj, min(_conf, 1.0), ended_=ended_verb(str(rel[1]))
                )

        fact_verbs = [str(r[1]) for r in rels if isinstance(r, (list, tuple)) and len(r) == 3]
        facets = facet_triples(input.agent, fact_verbs, entry_files, entry_concepts, entry_topics)
        for subject, verb, node in facets:
            _append_triple(subject, verb, node, _conf, provenance=_tp.FACET)

    if not triples:
        return
    order_ended_before_dated(triples, ended)

    if inserted_at is None:
        try:
            await _insert_triples(
                triples, triple_memories, triple_rows, dedup_token=dedup_token, ch=ch
            )
        except Exception as e:
            raise TriplesInsertFailed(arrived, e) from e
        # Counted once they land: a replay that only repairs inserts nothing.
        metrics.record_ontology_fold(folded)

    await _repair_triples(
        input,
        triples,
        triple_memories,
        at=arrived,
        replay=inserted_at is not None,
        repaired=repaired or [],
        ch=ch,
        rmap=read,
    )


async def _insert_triples(
    triples: list[dict[str, Any]],
    triple_memories: list[dict[str, Any]],
    triple_rows: list[dict[str, Any]],
    *,
    dedup_token: str,
    ch: Any,
) -> None:
    """Insert a write's triples, their key links and their row links, before the repair.

    The repair SELECT scans open
    (valid_to IS NULL) rows, so this batch's triples must be visible to
    it: that lets a batch close intervals it contradicts within itself,
    and closes the cross-request race where the previous write's
    fire-and-forget insert was still invisible to this write's repair.
    wait_for_async_insert=1 keeps server-side batching but acks only
    once rows are queryable (the read-your-writes the repair contract
    needs). Ordering safety: same-object rows — including the row just
    inserted for this very triple — are skipped, and the batch's other
    values are ordered by their place in it, so repairing against a set
    that contains this batch is sound.
    The row links land before the triples: a follow that closes a triple
    this write states looks for its link once the close is queued, and
    opens the triple again when it finds one (`reopen_held`)."""
    if triple_rows:
        # Waited; a replay's repeat collapses in the ReplacingMergeTree.
        await ch.insert("loom.entity_triple_rows", triple_rows, settings=async_insert_settings())
    await asyncio.gather(
        *(
            ch.insert(
                f"loom.{t}",
                r,
                settings=graph_insert_settings(t, wait=True, dedup_token=dedup_token),
            )
            for t, r in (
                ("entity_triples", triples),
                ("entity_triple_memories", triple_memories),
            )
            if r
        ),
    )


async def _repair_triples(
    input: MemoryBulkSetInput,
    triples: list[dict[str, Any]],
    triple_memories: list[dict[str, Any]],
    *,
    at: datetime,
    replay: bool,
    repaired: list[IntervalRepair],
    ch: Any,
    retire: bool = True,
    rmap: RelationMap | None = None,
) -> None:
    """Close what the write's `triples` contradict, as of its arrival `at`; under
    `newest_wins` the rows behind the closed triples retire too, unless not `retire`
    (the triples are markers, which retire no row). A replay never reads
    the clock: it finishes the closes the write recorded (`repaired`) or, with none
    recorded, repairs only the triples still open. A failure raises
    `TriplesRepairFailed` with the closes made, for the next replay to finish. `rmap`
    is the relation map the write folded its verbs with; None reads it."""
    repairs = repaired
    try:
        if repairs:
            repairs, reissued = await _finish_recorded_repairs(
                input, repairs, triples, triple_memories, at=at, retire=retire, ch=ch
            )
            await close_triples(ch, org=input.org, namespace=input.namespace, closes=reissued)
        else:
            rmap = rmap or await relation_map_or_identity(input.org, input.namespace)
            if replay:
                triples = await _still_open(input, triples, rmap, ch=ch)
            repairs = await _repair_contradictory_triples(input, triples, at=at, ch=ch, rmap=rmap)
        if repairs:
            await _repair_contradictory_edges(input, repairs, ch=ch)
            if retire:
                await _retire_memories_behind_repairs(
                    input, repairs, triple_memories, ch=ch, rmap=rmap
                )
    except TriplesRepairFailed:
        raise
    except Exception as e:
        raise TriplesRepairFailed(at, e, list(repairs)) from e


async def _still_open(
    input: MemoryBulkSetInput, triples: list[dict[str, Any]], rmap: RelationMap, *, ch: Any
) -> list[dict[str, Any]]:
    """Of a replayed write's `triples`, those still open under any form of their verb
    (`RelationMap.alias_forms`): the write stored each under the form its own read of the
    vocabulary gave, which the replay's may not (an alias left unfolded on an unread
    vocabulary, or registered since)."""

    def forms(t: dict[str, Any]) -> list[tuple[str, str, str]]:
        return [(t["subject"], form, t["object"]) for form in rmap.alias_forms(t["relation"])]

    still_open = await open_triples_among(
        ch,
        org=input.org,
        namespace=input.namespace,
        triples=sorted({key for t in triples for key in forms(t)}),
    )
    return [t for t in triples if not still_open.isdisjoint(forms(t))]


async def _finish_recorded_repairs(
    input: MemoryBulkSetInput,
    repairs: list[IntervalRepair],
    triples: list[dict[str, Any]],
    triple_memories: list[dict[str, Any]],
    *,
    at: datetime,
    ch: Any,
    retire: bool = True,
) -> tuple[list[IntervalRepair], list[tuple[Any, ...]]]:
    """Of the closes a replayed write recorded, the ones it still makes, and those to
    issue again because they never landed. A value restated since is skipped; one
    restated while the close landed is reopened (`_reopen_restated`)."""
    from server.identity.app.namespace_ontology import load_relation_cardinality

    closed_at = at.replace(microsecond=0)  # as `invalid_at` stores it
    declared = await load_relation_cardinality(input.org, input.namespace)
    states = await _recorded_close_states(input, repairs, triples, at=at, ch=ch)
    skip: set[tuple[str, str, str]] = set()
    unlanded: set[tuple[str, str, str]] = set()
    for r in repairs:
        value = (r.subject, r.relation, r.old_object)
        state = states.get(value)
        if state is None:
            continue
        if state.restated:
            # Restated wins over raced: a newer write already handled the value.
            skip.add(value)
            continue
        # As on the write: only a restatement newer than the closing value reopens.
        current = [
            x
            for x in state.raced
            if restates_current(r, x.valid_from, x.seen, closed_at=closed_at, declared=declared)
        ]
        if current:
            latest = max(current, key=lambda x: observation_key(x.valid_from, x.seen, r.old_object))
            await _reopen_restated(
                input,
                r,
                valid_from=latest.valid_from,
                seen=latest.seen,
                closed_at=closed_at,
                triple_memories=triple_memories,
                retire=retire,
                ch=ch,
            )
            skip.add(value)
        elif state.unlanded:
            unlanded.add(value)
    kept = [r for r in repairs if (r.subject, r.relation, r.old_object) not in skip]
    closes = [
        (r.subject, r.relation, r.old_object, r.valid_to, r.invalid_at)
        for r in kept
        if (r.subject, r.relation, r.old_object) in unlanded
    ]
    return kept, closes


async def _reopen_restated(
    input: MemoryBulkSetInput,
    repair: IntervalRepair,
    *,
    valid_from: datetime | None,
    seen: datetime,
    closed_at: datetime,
    triple_memories: list[dict[str, Any]],
    ch: Any,
    retire: bool = True,
) -> None:
    """Undo the write's close of a value stated again while it landed, first repairing
    that restatement (from `valid_from`, seen at `seen`) against the values written
    since. A newer one closes it again and, with `retire`, retires the rows behind it."""
    restated = {
        "subject": repair.subject,
        "relation": repair.relation,
        "object": repair.old_object,
        "valid_from": valid_from,
        "seen_at": seen,
    }
    try:
        # Judged first, while the value is still closed: nothing of its own reopens
        # under the judgment, and a failure here leaves the next replay the same start.
        closed = await repair_intervals(input, [restated], ch=ch, at=seen)
    except TriplesRepairFailed as e:
        # This write's failure, dated at this write, not at the restatement.
        raise RuntimeError("repairing a restated value failed") from e
    value = (repair.subject, repair.relation, repair.old_object)
    lost = [c for c in closed if (c.subject, c.relation, c.old_object) == value]
    await reopen_triples(
        ch,
        org=input.org,
        namespace=input.namespace,
        closes=[(*value, repair.valid_to)],
        closed_at=closed_at,
    )
    # Mutations run in order: this close lands after the reopen.
    await close_triples(
        ch,
        org=input.org,
        namespace=input.namespace,
        closes=[(*value, c.valid_to, c.invalid_at) for c in lost],
    )
    if retire:
        await _retire_memories_behind_repairs(input, lost, triple_memories, ch=ch)


class Restatement(NamedTuple):
    """A row of a closed value stated again: its valid_from and when it was seen."""

    valid_from: datetime | None
    seen: datetime


class RecordedClose(NamedTuple):
    """What became of one value the write recorded closing."""

    restated: bool  # open again since: that write's repair decided
    unlanded: bool  # open, and the close never landed: the replay issues it again
    raced: list[Restatement]  # rows stated while the close landed, which it took


def _closed_value(repair: IntervalRepair) -> tuple[str, str, str]:
    return (repair.subject, repair.relation, repair.old_object)


def _closer_key(repair: IntervalRepair, at: datetime) -> tuple[Any, ...]:
    """Where the value that closed `repair`'s value sits in the order (seen at `at` when
    the repair recorded no arrival)."""
    return observation_key(repair.new_valid_from, repair.new_seen_at or at, repair.new_object)


def _since(row: Restatement, cutoff: datetime, newest: tuple[Any, ...], obj: str) -> bool:
    """Whether a row of `obj` came after the closes: seen after `cutoff`, or newer than
    the newest value that closed it."""
    return row.seen > cutoff or observation_key(row.valid_from, row.seen, obj) > newest


def _triple_key(triple: Mapping[str, Any]) -> tuple[str, str, str]:
    return (str(triple["subject"]), str(triple["relation"]), str(triple["object"]))


async def _recorded_close_states(
    input: MemoryBulkSetInput,
    repairs: list[IntervalRepair],
    triples: list[dict[str, Any]],
    *,
    at: datetime,
    ch: Any,
) -> dict[tuple[str, str, str], RecordedClose]:
    """What became of each value the write arriving at `at` recorded closing: restated
    since, open because the close never landed, or stated again while the close landed
    (`RecordedClose`). "Since" is per value, as memory-architecture.md's replay says."""
    values = sorted({_closed_value(r) for r in repairs})
    rows = await ch.query_all(
        """
        SELECT subject, relation, object,
               countIf(invalid_at = {at:DateTime}) > 0 AS landed,
               -- A tuple keeps a NULL valid_from, which an aggregate would skip.
               groupArrayIf(tuple(valid_from, seen_at), valid_to IS NULL) AS opened,
               groupArrayIf(tuple(valid_from, seen_at), invalid_at = {at:DateTime}) AS stamped
        FROM loom.entity_triples
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND (subject, relation, object) IN {triples:Array(Tuple(String, String, String))}
          AND ((valid_to IS NULL AND invalid_at IS NULL) OR invalid_at = {at:DateTime})
        GROUP BY subject, relation, object
        SETTINGS select_sequential_consistency = 1
        """,
        params={
            "org": input.org,
            "ns": input.namespace,
            "triples": values,
            "at": at.replace(microsecond=0),
        },
    )
    states: dict[tuple[str, str, str], RecordedClose] = {}
    for row in rows:
        key = _triple_key(row)
        closers = [r for r in repairs if _closed_value(r) == key]
        # A row seen before the newest closer cannot beat it on the same day. The
        # write's own rows of the value are never later than that when the write stated
        # the closer, but a stored value that closed the write's own may have been seen
        # before it: the cutoff is then the write's last row of it.
        own = [t["seen_at"] for t in triples if _triple_key(t) == key]
        cutoff = max([*(r.new_seen_at or at for r in closers), *own])
        newest = max(_closer_key(r, at) for r in closers)
        opened = [Restatement(*t) for t in row["opened"]]
        stamped = [Restatement(*t) for t in row["stamped"]]
        # The write's own rows are never stated since.
        later = [
            t
            for t in [*opened, *stamped]
            if t.seen not in own and _since(t, cutoff, newest, key[2])
        ]
        restated = bool(opened) and (bool(row["landed"]) or any(t in later for t in opened))
        states[key] = RecordedClose(
            restated=restated,
            unlanded=bool(opened) and not restated,
            raced=[t for t in stamped if t in later],
        )
    return states


async def repair_intervals(
    input: Any,
    triples: list[dict[str, Any]],
    *,
    ch: Any,
    at: datetime,
    on_fly: bool = False,
    unheld: frozenset[tuple[str, str, str]] = frozenset(),
) -> list[IntervalRepair]:
    """Close the triples and edges the new `triples` contradict on a single-valued
    relation, as of their arrival `at`; no memory row retires. Returns the repairs
    made. `on_fly`: read the triples with pending mutations applied, for a caller whose
    own closes may still be queued (a follow, an Undo). `unheld`: stored values left out
    of the judgment, because no live row holds them (a deleted row's value stays open)."""
    repairs = await _repair_contradictory_triples(
        input, triples, at=at, ch=ch, on_fly=on_fly, unheld=unheld
    )
    if repairs:
        try:
            await _repair_contradictory_edges(input, repairs, ch=ch)
        except Exception as e:
            # The triples closed: a replay closes their edges from these repairs.
            raise TriplesRepairFailed(at, e, repairs) from e
    return repairs


async def finish_interval_repair(
    input: Any,
    triples: list[dict[str, Any]],
    *,
    at: datetime,
    repaired: list[IntervalRepair],
    ch: Any,
) -> None:
    """Finish a failed `repair_intervals` of `triples` (each with its `seen_at`), as a
    replay of a write finishes its repair: the closes it made (`repaired`) and their
    edges, or, with none made, a repair of the triples still open. No row retires."""
    await _repair_triples(
        input, triples, [], at=at, replay=True, repaired=repaired, retire=False, ch=ch
    )


# ---------------------------------------------------------------------------
# One mutation per table per write. One `ALTER TABLE … UPDATE` per supersession
# would rewrite the table over and over, in a mutation queue shared with erasure.
# The closes of one write are folded into one UPDATE per table (per parameter's worth
# of keys when the names are long): the row's key is matched by `IN` and its own
# valid_to is looked up positionally with arrayElement/indexOf. A mutation is no
# INSERT, so the client's graph-write mark does not see it: each one notes its write
# (`graph_write_marks.note_write`).
# ---------------------------------------------------------------------------
_GRAPH_KEY_SEP = "\x1f"
_EDGE_KEY_EXPR = (
    "concat(entity_a, char(31), entity_b, char(31), "
    "ifNull(toString(toUnixTimestamp(valid_from)), ''))"
)


def _edge_key(entity_a: str, entity_b: str, valid_from: datetime | None) -> str:
    import calendar

    vf = "" if valid_from is None else str(calendar.timegm(valid_from.timetuple()))
    return _GRAPH_KEY_SEP.join((entity_a, entity_b, vf))


# Each row's own entry in the parallel arrays a triple close passes, and the valid_to
# it writes: never before the interval starts (a future-dated fact).
_TRIPLE_AT = "indexOf({triples:Array(Tuple(String, String, String))}, (subject, relation, object))"
_CLOSED_UNTIL = f"arrayElement({{valid_tos:Array(DateTime)}}, {_TRIPLE_AT})"
_CLOSED_VALID_TO = f"greatest({_CLOSED_UNTIL}, ifNull(valid_from, {_CLOSED_UNTIL}))"


async def close_triples(
    ch: Any,
    *,
    org: str,
    namespace: str,
    closes: list[tuple[str, str, str, datetime, datetime | None]],
) -> int:
    """Close open (subject, relation, object) intervals at each one's own
    valid_to — one UPDATE per table, two when only some closes carry an
    invalid_at (transaction time), each a parameter's worth of triples at a time
    (`chunks`: long names make a long list). Returns the number of mutations
    issued."""
    issued = 0
    for with_invalid_at in (True, False):
        group = [c for c in closes if (c[4] is not None) is with_invalid_at]
        for part in chunks(group):
            set_cols = f"valid_to = {_CLOSED_VALID_TO}"
            # Built per slice: indexOf finds each row's own entry in the same slice.
            params: dict[str, Any] = {
                "org": org,
                "ns": namespace,
                "triples": [(s, r, o) for s, r, o, _, _ in part],
                "valid_tos": [c[3] for c in part],
            }
            if with_invalid_at:
                set_cols += (
                    f", invalid_at = arrayElement({{invalid_ats:Array(DateTime)}}, {_TRIPLE_AT})"
                )
                params["invalid_ats"] = [c[4] for c in part]
            await ch.execute(
                f"""
                ALTER TABLE loom.entity_triples
                UPDATE {set_cols}
                WHERE org = {{org:String}}
                  AND namespace = {{ns:String}}
                  AND (subject, relation, object)
                      IN {{triples:Array(Tuple(String, String, String))}}
                  AND valid_to IS NULL
                """,
                params=params,
            )
            issued += 1
    if issued:
        graph_write_marks.note_write(org, namespace)
    return issued


async def reopen_triples(
    ch: Any,
    *,
    org: str,
    namespace: str,
    closes: list[tuple[str, str, str, datetime]],
    closed_at: datetime,
) -> None:
    """Undo a `close_triples` call for `closes`, each (subject, relation, object,
    valid_to) as it was passed: the rows it stamped carry its `invalid_at` and that
    valid_to as it clamped it. Mutations run in the order they were made, so this one
    lands after that close, and the close takes only rows still open. The interval
    repair stamps `invalid_at` too: a repair close of the same triple in the same second
    at the same valid_to is undone with it."""
    if not closes:
        return
    for part in chunks(closes):
        await ch.execute(
            f"""
            ALTER TABLE loom.entity_triples
            UPDATE valid_to = NULL, invalid_at = NULL
            WHERE org = {{org:String}}
              AND namespace = {{ns:String}}
              AND (subject, relation, object) IN {{triples:Array(Tuple(String, String, String))}}
              AND invalid_at = {{closed_at:DateTime}}
              AND valid_to = {_CLOSED_VALID_TO}
            """,
            params={
                "org": org,
                "ns": namespace,
                "triples": [(s, r, o) for s, r, o, _ in part],
                "valid_tos": [c[3] for c in part],
                "closed_at": closed_at,
            },
        )
    graph_write_marks.note_write(org, namespace)


async def end_triples_now(
    ch: Any,
    *,
    org: str,
    namespace: str,
    triples: list[tuple[str, str, str]],
    stated_ends_only: bool = False,
    ends: Mapping[tuple[str, str, str], datetime | None] | None = None,
) -> None:
    """End now the intervals of `triples` that end later ("until Dec 1"), as a close
    does: no row states them any longer. One with a later date in `ends` (a retired
    row's winner dated ahead) ends then instead, unless it ended sooner. With
    `stated_ends_only`, a later end a close gave (it stamps `invalid_at`) is kept. One
    read, and an UPDATE only when one does, a parameter's worth of triples at a time."""
    now = naive_utc_now().replace(microsecond=0)  # as the DateTime columns store it
    for part in chunks(triples):
        await _end_triples_slice(
            ch,
            org=org,
            namespace=namespace,
            triples=part,
            now=now,
            stated_ends_only=stated_ends_only,
            ends=ends or {},
        )


async def _end_triples_slice(
    ch: Any,
    *,
    org: str,
    namespace: str,
    triples: list[tuple[str, str, str]],
    now: datetime,
    stated_ends_only: bool,
    ends: Mapping[tuple[str, str, str], datetime | None],
) -> None:
    """`end_triples_now` for triples that bind as one parameter; `triples` and `ends`
    are built from the slice, so indexOf finds each row's own end."""
    dates = [ends.get(t) for t in triples]
    params = {
        "org": org,
        "ns": namespace,
        "triples": triples,
        "now": now,
        "ends": [max(now, d.replace(microsecond=0)) if d else now for d in dates],
    }
    end = (
        "arrayElement({ends:Array(DateTime)}, indexOf("
        "{triples:Array(Tuple(String, String, String))}, (subject, relation, object)))"
    )
    # Compared with the end it would write: a row dated ahead already ended at its own
    # start, and rewriting it would move its close's invalid_at.
    where = f"""org = {{org:String}} AND namespace = {{ns:String}}
          AND (subject, relation, object) IN {{triples:Array(Tuple(String, String, String))}}
          AND valid_to > greatest({end}, ifNull(valid_from, {end}))"""
    if stated_ends_only:
        where += " AND invalid_at IS NULL"
    later = await ch.query_all(
        f"SELECT 1 FROM loom.entity_triples WHERE {where} LIMIT 1"
        " SETTINGS select_sequential_consistency = 1, apply_mutations_on_fly = 1",
        params=params,
    )
    if not later:
        return
    await ch.execute(
        f"""
        ALTER TABLE loom.entity_triples
        UPDATE valid_to = greatest({end}, ifNull(valid_from, {end})),
               invalid_at = {{now:DateTime}}
        WHERE {where}
        """,
        params=params,
    )
    graph_write_marks.note_write(org, namespace)


# Each edge's own end in the parallel arrays `end_edges` passes, and the valid_to it
# writes: never before the edge starts.
_EDGE_END = (
    "arrayElement({ends:Array(DateTime)},"
    " indexOf({pairs:Array(Tuple(String, String))}, (entity_a, entity_b)))"
)
_EDGE_CLOSED_VALID_TO = f"greatest({_EDGE_END}, ifNull(valid_from, {_EDGE_END}))"
_OPEN_EDGES_WHERE = f"""org = {{org:String}} AND namespace = {{ns:String}}
          AND (entity_a, entity_b) IN {{pairs:Array(Tuple(String, String))}}
          AND invalid_at IS NULL AND (valid_to IS NULL OR valid_to > {_EDGE_END})"""
# The same, open edges only: a late cleanup ends at a past moment, and must not move
# back the end another row gave an edge row of the pair since.
_STILL_OPEN_EDGES_WHERE = """org = {org:String} AND namespace = {ns:String}
          AND (entity_a, entity_b) IN {pairs:Array(Tuple(String, String))}
          AND invalid_at IS NULL AND valid_to IS NULL"""


# The migration that started linking rows to edges: a value first written before it
# was applied has no edge links of its own.
EDGE_ROW_LINKS_MIGRATION = "069_entity_edge_rows.sql"


# The pairs of {pairs} a live row still names: its current value has a link to the
# pair, or it has no edge link of its own and its key's link to the pair counts, as for
# triples (`held_by_unlinked_rows`): the value was first written before rows were linked
# to edges, or since by a build that links only keys (the key link is no older than the
# value, and no row of the key links the pair). Such a row's text is not read: it
# keeps the edge, as its key link did.
def held_pairs_ctes(
    pairs: str = "{pairs:Array(Tuple(String, String))}", *, page: bool = False
) -> str:
    """The CTEs whose `held` lists the pairs of `pairs` (the SQL of the pairs asked
    about: a parameter, or a subquery) that a live row still names. `page` is the relink
    pass's form, which reads `held_by_key`: it takes the rows with no edge link of their
    own among the rows `{rows:Array(UUID)}` alone, and reads every head in two steps by
    sort key (`heads_sql`). A write reads each head in one (`final_sql`)."""
    skipped = "(memory_id, content_sha256) IN {skip_versions:Array(Tuple(UUID, String))}"
    high = f"{skipped} AND sensitivity = 'high'"
    keyed = "memory_key IN (SELECT memory_key FROM keyed)"
    # A live row with no edge link of its own.
    unlinked = f"""{GRAPH_HOLDER_SQL}
          AND (memory_id, content_sha256) NOT IN (
              SELECT memory_id, content_sha256 FROM loom.entity_edge_rows
              WHERE org = {{org:String}} AND namespace = {{ns:String}}
                AND memory_id IN (SELECT memory_id FROM keyed_rows))"""
    linked = "memory_id IN (SELECT memory_id FROM rowed)"
    holding = f"{linked} AND {EDGE_HOLDER_SQL}"
    if page:
        asked = "memory_id IN {rows:Array(UUID)}"
        high_heads = heads_sql("memory_id, content_sha256", skipped, high)
        unlinked_heads = heads_sql(
            "memory_id, memory_key, content_sha256",
            f"{keyed} AND {asked}",
            f"{asked} AND {unlinked}",
        )
        holding_heads = heads_sql("memory_id, content_sha256", linked, holding)
    else:
        high_heads = final_sql("memory_id, content_sha256", high)
        unlinked_heads = final_sql(
            "memory_id, memory_key, content_sha256", f"{keyed} AND {unlinked}"
        )
        holding_heads = final_sql("memory_id, content_sha256", holding)
    return f"""
    rowed AS (
        SELECT memory_id, content_sha256, entity_a, entity_b FROM loom.entity_edge_rows
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND (entity_a, entity_b) IN {pairs}
          -- The values a drop is about to delete hold nothing, while their row is 'high'.
          AND (memory_id, content_sha256) NOT IN ({high_heads})
    ),
    keyed AS (
        SELECT memory_key, entity_a, entity_b, max(seen_at) AS seen_at
        FROM loom.entity_edge_memories
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND (entity_a, entity_b) IN {pairs}
        GROUP BY memory_key, entity_a, entity_b
    ),
    keyed_rows AS (
        SELECT DISTINCT memory_id, memory_key FROM loom.memory
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND memory_key IN (SELECT memory_key FROM keyed)
    ),
    unlinked AS ({unlinked_heads}
    ),
    -- When each value was first written: a pin, a lock or an Undo writes it again. A
    -- value older than the mirror has no version there, and joins as 0.
    first_written AS (
        SELECT memory_id, content_sha256, min(updated_at) AS at FROM loom.memory_versions
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND memory_id IN (SELECT memory_id FROM unlinked)
        GROUP BY memory_id, content_sha256
    ),
    -- The rows of each key that link the pair (any of their values).
    linked AS (
        SELECT DISTINCT m.memory_key AS memory_key, r.entity_a AS entity_a, r.entity_b AS entity_b
        FROM rowed AS r
        INNER JOIN keyed_rows AS m ON r.memory_id = m.memory_id
    ),
    -- The pairs a row with no edge link of its own holds by its key's link, with the row
    -- and the value it holds them at.
    held_by_key AS (
        SELECT u.memory_id AS memory_id, u.content_sha256 AS content_sha256,
               k.entity_a AS entity_a, k.entity_b AS entity_b
        FROM keyed AS k
        INNER JOIN unlinked AS u ON k.memory_key = u.memory_key
        LEFT JOIN first_written AS f
            ON f.memory_id = u.memory_id AND f.content_sha256 = u.content_sha256
        WHERE f.at < (
                SELECT min(applied_at) FROM loom._migrations
                WHERE filename = {{edge_links:String}})
           OR (k.seen_at >= f.at
               AND (k.memory_key, k.entity_a, k.entity_b) NOT IN (
                   SELECT memory_key, entity_a, entity_b FROM linked))
    ),
    held AS (
        SELECT entity_a, entity_b FROM rowed
        WHERE (memory_id, content_sha256) IN ({holding_heads})
          -- The values whose links to the pairs asked about a drop is deleting hold none
          -- of them. Their links stay in `linked`, so no other row of their key holds a
          -- pair by its key link.
          AND (memory_id, toString(content_sha256))
              NOT IN {{dropped_versions:Array(Tuple(UUID, String))}}
        UNION ALL
        SELECT entity_a, entity_b FROM held_by_key
    )"""


_HELD_PAIRS_CTES = held_pairs_ctes()
# The relink pass's form, for the rows of one page.
_PAGE_HELD_PAIRS_CTES = held_pairs_ctes(page=True)


async def pairs_held_by_key(
    ch: Any, *, org: str, namespace: str, pairs: list[tuple[str, str]], rows: list[str]
) -> set[tuple[str, str, str]]:
    """Of `pairs`, those a row of `rows` (ids) holds now by its key's link alone, having
    no edge link of its own (`held_by_key`): (memory_id, entity_a, entity_b). The relink
    pass's read: the heads of those rows alone, in two steps by sort key."""
    found = await query_all_sliced(
        ch,
        f"""
        WITH {_PAGE_HELD_PAIRS_CTES}
        SELECT DISTINCT toString(memory_id) AS id, entity_a, entity_b
        FROM held_by_key
        SETTINGS select_sequential_consistency = 1
        """,
        {
            "org": org,
            "ns": namespace,
            "pairs": sorted(set(pairs)),
            "rows": rows,
            "skip_versions": [],
            "dropped_versions": [],
            "edge_links": EDGE_ROW_LINKS_MIGRATION,
        },
        "pairs",
    )
    return {(str(r["id"]), str(r["entity_a"]), str(r["entity_b"])) for r in found}


def as_bulk_write(
    row: Mapping[str, Any], value: Any, relations: list[tfr.Triple]
) -> tuple[MemoryBulkSetInput, list[_BulkSetResult]]:
    """A point write's row as the one-entry bulk write the triple writer reads."""
    anchor = row.get("temporal_anchor")
    entry = _BulkSetEntry(
        memory_key=row["memory_key"],
        value=value,
        relations=relations,
        confidence=row["confidence"],
        temporal_anchor=anchor.isoformat() if isinstance(anchor, datetime) else anchor,
        valid_at=row.get("valid_at"),
        valid_to=row.get("valid_to"),
    )
    write = MemoryBulkSetInput(
        org=row["org"],
        namespace=row["namespace"],
        agent=row["agent"],
        user_id=row["user_id"],
        session_id=row["session_id"],
        entries=[entry],
    )
    result = _BulkSetResult(
        memory_key=entry.memory_key, version=int(row["version"]), memory_id=str(row["memory_id"])
    )
    return write, [result]


async def end_edges(
    ch: Any,
    *,
    org: str,
    namespace: str,
    ends: list[tuple[str, str, datetime]],
    open_only: bool = False,
    skip_versions: Sequence[tuple[str, str]] = (),
    dropped_versions: Sequence[tuple[str, str]] = (),
) -> list[str]:
    """End each edge (entity_a, entity_b, end) still valid after its `end` (only open ones
    with `open_only`) unless a live row still names both entities (`_HELD_PAIRS_CTES`);
    the values `skip_versions` hold nothing while their row is 'high', and the values
    `dropped_versions` hold none of these pairs: the caller deletes their links to them
    next. The UPDATE stamps what it ends with the close's id, and the ids come back for
    `reopen_closed_by`."""
    close_ids = []
    for part in chunks(ends):
        close_id = await _end_edges_slice(
            ch,
            org=org,
            namespace=namespace,
            ends=part,
            open_only=open_only,
            skip_versions=skip_versions,
            dropped_versions=dropped_versions,
        )
        if close_id:
            close_ids.append(close_id)
    return close_ids


async def _end_edges_slice(
    ch: Any,
    *,
    org: str,
    namespace: str,
    ends: list[tuple[str, str, datetime]],
    open_only: bool,
    skip_versions: Sequence[tuple[str, str]],
    dropped_versions: Sequence[tuple[str, str]],
) -> str:
    """`end_edges` for edges whose pairs bind as one parameter; the id it stamped on the
    open edges it ended, or "" when it ended none."""
    close_id = uuid.uuid4().hex
    params = {
        "org": org,
        "ns": namespace,
        "skip_versions": sorted(skip_versions),
        "dropped_versions": sorted(dropped_versions),
        "pairs": [(a, b) for a, b, _end in ends],
        "ends": [end.replace(microsecond=0) for _a, _b, end in ends],
        "edge_links": EDGE_ROW_LINKS_MIGRATION,
        "close_id": close_id,
    }
    where = _STILL_OPEN_EDGES_WHERE if open_only else _OPEN_EDGES_WHERE
    found = await ch.query_all(
        f"""
        WITH {_HELD_PAIRS_CTES}
        SELECT entity_a, entity_b,
               countIf(valid_to IS NOT NULL) > 0 AS later,
               countIf(valid_to IS NULL) > 0 AS open
        FROM loom.entity_edges
        WHERE {where}
          AND (entity_a, entity_b) NOT IN (SELECT entity_a, entity_b FROM held)
        GROUP BY entity_a, entity_b
        SETTINGS select_sequential_consistency = 1
        """,
        params=params,
    )
    if not found:
        return ""
    pairs = {(str(r["entity_a"]), str(r["entity_b"])): r for r in found}
    # The open edges first, then the check that opens again those a row wrote meanwhile;
    # an edge with a stated later end ends after that check, as opening it would lose the
    # end (a row landing between the two still sees it ended: the lesser loss).
    closing = sorted(p for p, r in pairs.items() if r["open"])
    if closing:
        await _end_edge_rows(ch, _STILL_OPEN_EDGES_WHERE, params, closing, tag=True)
    held = await reopen_held_edges(ch, params=params, ending=sorted(pairs), closed=closing)
    later = sorted(p for p, r in pairs.items() if r["later"] and p not in held)
    if later:
        await _end_edge_rows(ch, f"{_OPEN_EDGES_WHERE} AND valid_to IS NOT NULL", params, later)
    return close_id if closing else ""


async def _end_edge_rows(
    ch: Any,
    where: str,
    params: dict[str, Any],
    ending: list[tuple[str, str]],
    *,
    tag: bool = False,
) -> None:
    """End the edge rows of the `ending` pairs that `where` matches; with `tag`, stamp
    them with the close's id (`params["close_id"]`)."""
    stamp = ", closed_by = {close_id:String}" if tag else ""
    await ch.execute(
        f"""
        ALTER TABLE loom.entity_edges
        UPDATE valid_to = {_EDGE_CLOSED_VALID_TO}{stamp}
        WHERE {where}
          AND (entity_a, entity_b) IN {{ending:Array(Tuple(String, String))}}
        """,
        params={**params, "ending": ending},
    )
    graph_write_marks.note_write(params["org"], params["ns"])


async def reopen_held_edges(
    ch: Any,
    *,
    params: dict[str, Any],
    ending: list[tuple[str, str]],
    closed: list[tuple[str, str]],
) -> set[tuple[str, str]]:
    """Return the `ending` pairs a live row names now, and undo `end_edges`'s UPDATE
    (its `params`) of the `closed` pairs a live row names. A row written while the close
    ran may name a pair it ended: every writer lands an edge's row links first, so once
    the UPDATE is queued they are found here. Mutations run in order, so this one lands
    after the close. Only the rows the close stamped with its id open again, and lose
    the stamp: another edge of the pair that already ended at the same second stays
    ended, however alike."""
    held = await ch.query_all(
        f"""
        WITH {_HELD_PAIRS_CTES}
        SELECT DISTINCT entity_a, entity_b FROM held
        SETTINGS select_sequential_consistency = 1
        """,
        params={**params, "pairs": ending},
    )
    held_pairs = {(str(r["entity_a"]), str(r["entity_b"])) for r in held}
    reopen = [p for p in closed if p in held_pairs]
    if not reopen:
        return held_pairs
    await reopen_closed_by(
        ch,
        org=params["org"],
        namespace=params["ns"],
        close_ids=[params["close_id"]],
        pairs=reopen,
    )
    return held_pairs


async def reopen_closed_by(
    ch: Any, *, org: str, namespace: str, close_ids: list[str], pairs: list[tuple[str, str]]
) -> None:
    """Undo the ends the closes `close_ids` (from `end_edges`) stamped on the edges of
    `pairs`: only those rows open again, and lose the stamp, so a stated end, a weight
    or a start another row gave the pair stays as it was."""
    if not close_ids or not pairs:
        return
    for part in chunks(pairs):
        await ch.execute(
            """
            ALTER TABLE loom.entity_edges
            UPDATE valid_to = NULL, closed_by = ''
            WHERE org = {org:String} AND namespace = {ns:String}
              AND closed_by IN {close_ids:Array(String)}
              AND (entity_a, entity_b) IN {pairs:Array(Tuple(String, String))}
              AND invalid_at IS NULL
            """,
            params={"org": org, "ns": namespace, "close_ids": close_ids, "pairs": part},
        )
    graph_write_marks.note_write(org, namespace)


async def open_triples_among(
    ch: Any, *, org: str, namespace: str, triples: list[tuple[str, str, str]]
) -> set[tuple[str, str, str]]:
    """Which of `triples` are open, read on the fly: a close just made is a mutation
    that may still be pending."""
    if not triples:
        return set()
    rows = await ch.query_all(
        """
        SELECT subject, relation, object
        FROM loom.entity_triples
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND (subject, relation, object) IN {triples:Array(Tuple(String, String, String))}
          AND valid_to IS NULL AND invalid_at IS NULL
        SETTINGS select_sequential_consistency = 1, apply_mutations_on_fly = 1
        """,
        params={"org": org, "ns": namespace, "triples": triples},
    )
    return {(r["subject"], r["relation"], r["object"]) for r in rows}


# The repair read without the values a caller found no live row holding.
_HELD_ONLY = """  AND (subject, relation, object)
              NOT IN {unheld:Array(Tuple(String, String, String))}
        """


def _repair_read_settings(on_fly: bool) -> str:
    # A close still queued would read as an open value, and a current one at that.
    return "SETTINGS select_sequential_consistency = 1" + (
        ", apply_mutations_on_fly = 1" if on_fly else ""
    )


async def _repair_contradictory_triples(
    input: MemoryBulkSetInput,
    new_triples: list[dict[str, Any]],
    *,
    ch: Any,
    at: datetime,
    on_fly: bool = False,
    unheld: frozenset[tuple[str, str, str]] = frozenset(),
    rmap: RelationMap | None = None,
) -> list[IntervalRepair]:
    """Close open intervals contradicted by new single-valued triples.

    The namespace's declared relation cardinalities are consulted first (seed list
    second). Values order by `observation_key`; a new triple without its own
    `seen_at` arrived at `at`, this write's arrival. An older value closes when the
    newer starts, a late-arriving older value closes the new row, and every close
    stamps `invalid_at` (the second of `at`) so the supersession axis records when
    loom learned it. The stored values in `unheld` are not read: they close nothing
    and are not closed.

    A value stored under another form of the same verb (an alias's, written before
    the alias was registered or by a build that does not fold) is the same relation's
    and closes under its own form. `rmap` is the relation map that decides it; None
    reads the namespace's.
    """

    from server.memory.domain.graph_quality import (
        is_single_valued_relation,
        triple_interval_repairs,
        triple_start,
    )

    rmap = rmap or await relation_map_or_identity(input.org, input.namespace)
    declared = rmap.cardinality()
    same = rmap.fold_for_write
    second = at.replace(microsecond=0)  # as `invalid_at` stores it
    # Candidates: dated triples (any relation — the gate inside
    # triple_interval_repairs decides) plus UNDATED triples on single-valued
    # relations, which order by arrival time.
    dated = [
        t
        for t in new_triples
        if t.get("valid_from") is not None
        or is_single_valued_relation(str(t.get("relation") or ""), declared)
    ]
    if not dated:
        return []
    subjects = sorted({str(t["subject"]) for t in dated})
    relations = sorted(set().union(*(rmap.alias_forms(str(t["relation"])) for t in dated)))
    # select_sequential_consistency: on CH Cloud (SharedMergeTree) this
    # forces a fresh metadata snapshot so the rows this request just
    # inserted (wait_for_async_insert=1) are guaranteed visible even when
    # the SELECT lands on a different replica. No-op on plain MergeTree.
    # The rows another repair closed in this second are read too, so the re-check
    # after the close does not take them for a racing write; only open rows repair.
    existing = await ch.query_all(
        """
        SELECT subject, relation, object, valid_from, valid_to, seen_at
        FROM loom.entity_triples
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND subject IN {subjects:Array(String)}
          AND relation IN {relations:Array(String)}
          AND (valid_to IS NULL OR invalid_at = {at:DateTime})
        """
        + (_HELD_ONLY if unheld else "")
        + _repair_read_settings(on_fly),
        params={
            "org": input.org,
            "ns": input.namespace,
            "subjects": subjects,
            "relations": relations,
            "at": second,
            **({"unheld": sorted(unheld)} if unheld else {}),
        },
    )

    def other_values(triple: dict[str, Any], others: list[dict[str, Any]]) -> set[str]:
        return {
            str(t["object"])
            for t in others
            if str(t["subject"]) == str(triple["subject"])
            and same(str(t["relation"])) == same(str(triple["relation"]))
            and str(t["object"]) != str(triple["object"])
        }

    all_repairs: list[IntervalRepair] = []
    for i, triple in enumerate(dated):
        seen = triple.get("seen_at") or at
        # A later triple in this same write for the same subject + relation
        # is the value that should survive; leave its row to its own repair.
        repairs = triple_interval_repairs(
            existing=existing,
            new_subject=str(triple["subject"]),
            new_relation=str(triple["relation"]),
            new_object=str(triple["object"]),
            new_valid_at=triple_start(triple.get("valid_from"), triple.get("valid_to"), seen),
            superseded_at=second,
            declared=declared,
            later_batch_objects=other_values(triple, dated[i + 1 :]),
            new_seen_at=seen,
            same_verb=same,
        )
        all_repairs.extend(repairs)
    # One close per start of a value, at its EARLIEST end: a batch carrying the
    # whole history of a single-valued relation would otherwise close the oldest
    # value once per newer value. Each start keeps its own repair, because each
    # start is its own edge.
    earliest: dict[tuple[str, str, str, datetime | None], IntervalRepair] = {}
    for repair in all_repairs:
        key = (repair.subject, repair.relation, repair.old_object, repair.valid_from)
        prior = earliest.get(key)
        if prior is None:
            earliest[key] = repair
            continue
        # It records the newest value that closed it: a restatement has to beat that one.
        first = min(prior, repair, key=lambda r: r.valid_to)
        newest = max(prior, repair, key=lambda r: _closer_key(r, at))
        earliest[key] = replace(
            first,
            new_object=newest.new_object,
            new_valid_from=newest.new_valid_from,
            new_seen_at=newest.new_seen_at,
        )
    all_repairs = list(earliest.values())
    # valid_to is the older fact's stated end; invalid_at (when the repair
    # carries it) is the transaction time loom learned the fact was stale. The
    # triple close is per value, so the starts of one value share one close.
    closes = [(r.subject, r.relation, r.old_object, r.valid_to, r.invalid_at) for r in all_repairs]
    try:
        await close_triples(
            ch, org=input.org, namespace=input.namespace, closes=list(dict.fromkeys(closes))
        )
        return await _undo_raced_closes(
            input,
            all_repairs,
            existing,
            closed_at=second,
            declared=declared,
            ch=ch,
            on_fly=on_fly,
        )
    except Exception as e:
        # The closes may have landed: a replay finishes them.
        raise TriplesRepairFailed(at, e, list(all_repairs)) from e


async def _undo_raced_closes(
    input: MemoryBulkSetInput,
    repairs: list[IntervalRepair],
    read: list[dict[str, Any]],
    *,
    closed_at: datetime,
    declared: Mapping[str, str],
    ch: Any,
    on_fly: bool = False,
) -> list[IntervalRepair]:
    """Undo the closes of a value another write stated again while this repair ran
    ("back to London"), when it now has more restatements newer than its closer
    (`restates_current`) than the repair `read`. Returns the repairs that stand."""
    if not repairs:
        return repairs
    rows = await ch.query_all(
        """
        SELECT subject, relation, object, valid_from, seen_at
        FROM loom.entity_triples
        WHERE org = {org:String} AND namespace = {ns:String}
          AND (subject, relation, object) IN {triples:Array(Tuple(String, String, String))}
          AND (valid_to IS NULL OR invalid_at = {closed_at:DateTime})
        """
        + _repair_read_settings(on_fly),
        params={
            "org": input.org,
            "ns": input.namespace,
            "triples": sorted({(r.subject, r.relation, r.old_object) for r in repairs}),
            "closed_at": closed_at,
        },
    )

    def current(found: list[dict[str, Any]], repair: IntervalRepair) -> int:
        # The rows of the closed value that are newer than the value closing it.
        return sum(
            1
            for r in found
            if (str(r["subject"]), str(r["relation"]), str(r["object"]))
            == (repair.subject, repair.relation, repair.old_object)
            and restates_current(
                repair, r["valid_from"], r["seen_at"], closed_at=closed_at, declared=declared
            )
        )

    undone = [r for r in repairs if current(rows, r) > current(read, r)]
    if not undone:
        return repairs
    await reopen_triples(
        ch,
        org=input.org,
        namespace=input.namespace,
        closes=[(r.subject, r.relation, r.old_object, r.valid_to) for r in undone],
        closed_at=closed_at,
    )
    return [r for r in repairs if r not in undone]


def retirement_victims(
    repairs: list[IntervalRepair],
    links: list[dict[str, Any]],
    memories: list[dict[str, Any]],
    *,
    new_keys: set[str],
    same_verb: Callable[[str], str] = as_stated,
) -> list[dict[str, Any]]:
    """Pure: which memory rows retire behind repaired triples.

    `links` are entity_triple_memories rows (subject, relation, object,
    memory_key); `memories` are live loom.memory rows for the linked keys. A
    memory retires when it carried a CLOSED value (subject, relation,
    old_object) and did not also carry the surviving value, was not written by
    this batch (`new_keys`), is not pinned and is not judged alone (`memories` carry
    `memory_type`): the key of a definition, requirement, hypothesis, experiment or proven
    query is its identity. `superseded_by` is the memory
    that carried the new object, when one is known, else empty. A closed value and the
    value closing it may be stored under two forms of one verb (an alias's, written
    before the alias was registered): the values compare by `same_verb` of their
    relation (`RelationMap.fold_for_write`)."""
    closed = {(r.subject, r.relation, r.old_object) for r in repairs}
    survivors: dict[tuple[str, str], str] = {}
    for r in repairs:
        survivors[(r.subject, same_verb(r.relation))] = getattr(r, "new_object", "") or ""
    by_key: dict[str, dict[str, Any]] = {str(m["memory_key"]): m for m in memories}
    carried_closed: dict[str, tuple[str, str]] = {}
    carried_survivor: set[str] = set()
    survivor_key_for: dict[tuple[str, str], str] = {}
    for ln in links:
        key = str(ln.get("memory_key") or "")
        trip = (str(ln.get("subject")), str(ln.get("relation")), str(ln.get("object")))
        verb = (trip[0], same_verb(trip[1]))
        if trip in closed:
            carried_closed.setdefault(key, verb)
        elif survivors.get(verb) and trip[2] == survivors[verb]:
            carried_survivor.add(key)
            survivor_key_for.setdefault(verb, key)
    out: list[dict[str, Any]] = []
    for key, sr in carried_closed.items():
        if key in new_keys or key in carried_survivor:
            continue
        m = by_key.get(key)
        if m is None or bool(m.get("pinned")) or judged_alone(m):
            continue
        sk = survivor_key_for.get(sr, "")
        by = by_key.get(sk) if sk else None
        out.append(
            {
                "memory_id": str(m["memory_id"]),
                "namespace": str(m["namespace"]),
                "agent": str(m["agent"]),
                "user_id": str(m["user_id"]),
                "session_id": str(m["session_id"]),
                "memory_key": key,
                "superseded_by": str(by["memory_id"]) if by else "",
                "superseded_by_key": sk if by else "",
            }
        )
    return out


async def _retire_memories_behind_repairs(
    input: MemoryBulkSetInput,
    repairs: list[IntervalRepair],
    triple_memories: list[dict[str, Any]],
    *,
    ch: Any,
    rmap: RelationMap | None = None,
) -> int:
    """`newest_wins`: the memory rows that carried a closed
    single-valued value retire (status superseded, superseded_by, invalid_at)
    through the same version re-emit dedup uses, so recall drops them and the
    audit trail keeps them. Only under the namespace policy; never pinned rows,
    never this batch's own rows. Best effort. `rmap` is the relation map the repairs
    were judged with; None reads it."""
    if not repairs:
        return 0
    policy = await _conflicts.namespace_conflict_policy(input.org, input.namespace, ch=ch)
    if policy != "newest_wins":
        return 0
    from server.memory.store import supersede_duplicates

    rmap = rmap or await relation_map_or_identity(input.org, input.namespace)
    subjects = sorted({r.subject for r in repairs})
    # The value closing a repair's may be stored under another form of its verb.
    relations = sorted(set().union(*(rmap.alias_forms(r.relation) for r in repairs)))
    # select_sequential_consistency: the link rows for THIS batch were inserted
    # moments ago; on CH Cloud a read that lands on another replica would miss
    # them and the closed carrier would look unlinked (the repair read above
    # sets it for the same reason). No-op on plain MergeTree.
    links = await ch.query_all(
        """
        SELECT subject, relation, object, memory_key
        FROM loom.entity_triple_memories
        WHERE org = {org:String} AND namespace = {ns:String}
          AND subject IN {subjects:Array(String)} AND relation IN {relations:Array(String)}
        SETTINGS select_sequential_consistency = 1
        """,
        params={
            "org": input.org,
            "ns": input.namespace,
            "subjects": subjects,
            "relations": relations,
        },
    )
    keys = sorted({str(ln["memory_key"]) for ln in links if ln.get("memory_key")})
    if not keys:
        return 0
    from server.identity.app.request_scope import request_scope
    from server.identity.domain.read_scope import scope_and

    params: dict[str, Any] = {"org": input.org, "ns": input.namespace, "keys": keys}
    # A write retires only rows inside the writer's read scope, as the same-key judge does.
    in_scope = scope_and(request_scope(), params)
    memories = await ch.query_all(
        f"""
        SELECT toString(memory_id) AS memory_id, namespace, agent, user_id, session_id,
               memory_key, memory_type, pinned
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND memory_key IN {{keys:Array(String)}} AND tombstoned_at IS NULL
          AND status IN ('active', 'duplicate', 'conflicted'){in_scope}
        SETTINGS select_sequential_consistency = 1
        """,
        params=params,
    )
    new_keys = {str(tm.get("memory_key") or "") for tm in triple_memories}
    victims = retirement_victims(
        repairs, links, memories, new_keys=new_keys, same_verb=rmap.fold_for_write
    )
    if not victims:
        log.debug(
            "newest_wins: %d repaired triples, %d links, %d live carriers, nothing to retire",
            len(repairs),
            len(links),
            len(memories),
        )
        return 0
    from server.memory.app import standing as row_standing
    from server.memory.app.auto_resolution import (
        NEWEST_WINS_CONTRADICTION,
        RetirementTracker,
        kept_entries,
        owe_retirements,
        record_or_owe,
        refuse_outranked,
    )
    from server.memory.domain.lock import refuses_cross_key_retirement

    # The tracker also refuses a row retired since the read (it is not re-pointed), and
    # one whose standing is above the row that carries the new value: that pair goes to
    # review.
    behind = await row_standing.behind(input.org, input.namespace, victims, ch=ch)
    tracker = RetirementTracker(refuses_cross_key_retirement, behind=behind)
    agent = str(getattr(input, "agent", "") or "")
    intent = await owe_retirements(
        org=input.org,
        namespace=input.namespace,
        victims=victims,
        reason=NEWEST_WINS_CONTRADICTION,
        agent=agent,
    )
    try:
        supersede = functools.partial(supersede_duplicates, input.org, victims)
        n = await tracker.retire(supersede, org=input.org, namespace=input.namespace, ch=ch)
    finally:
        # What reached loom.memory, even when the embeddings mirror then failed.
        await record_or_owe(
            org=input.org,
            namespace=input.namespace,
            retired=tracker.retired(victims),
            reason=NEWEST_WINS_CONTRADICTION,
            agent=agent,
            intent=intent,
        )
        await refuse_outranked(
            org=input.org,
            namespace=input.namespace,
            kept=kept_entries(tracker.outranked, victims),
            path=NEWEST_WINS_CONTRADICTION,
        )
    log.info("newest_wins retired %d memories behind %d repaired triples", n, len(repairs))
    return n


async def _repair_contradictory_edges(
    input: MemoryBulkSetInput,
    repairs: list[IntervalRepair],
    *,
    ch: Any,
) -> None:
    """Close pairwise entity edges for repaired single-valued triples — one
    UPDATE per write, two when only some repairs carry an
    invalid_at. Each edge's own valid_to is looked up by its key."""

    from server.memory.domain.graph_quality import canonical_edge_pair

    seen: set[tuple[str, str, object, object]] = set()
    closes: list[tuple[str, str, datetime | None, datetime, datetime | None]] = []
    for repair in repairs:
        entity_a, entity_b = canonical_edge_pair(repair.subject, repair.old_object)
        dedupe_key = (entity_a, entity_b, repair.valid_from, repair.valid_to)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        closes.append((entity_a, entity_b, repair.valid_from, repair.valid_to, repair.invalid_at))
    for with_invalid_at in (True, False):
        group = [c for c in closes if (c[4] is not None) is with_invalid_at]
        if not group:
            continue
        keys = [_edge_key(a, b, vf) for a, b, vf, _, _ in group]
        idx = f"indexOf({{keys:Array(String)}}, {_EDGE_KEY_EXPR})"
        own_valid_to = f"arrayElement({{valid_tos:Array(DateTime)}}, {idx})"
        # As a triple close does: never before the interval starts.
        set_cols = f"valid_to = greatest({own_valid_to}, ifNull(valid_from, {own_valid_to}))"
        params: dict[str, Any] = {
            "org": input.org,
            "ns": input.namespace,
            "keys": keys,
            "valid_tos": [c[3] for c in group],
        }
        if with_invalid_at:
            set_cols += f", invalid_at = arrayElement({{invalid_ats:Array(DateTime)}}, {idx})"
            params["invalid_ats"] = [c[4] for c in group]
        # Mirror the triple-plane supersession close onto the pairwise edge.
        # The key carries the edge's valid_from (unix seconds, '' for NULL), so
        # an edge is closed only at the interval the triple repair named.
        await ch.execute(
            f"""
            ALTER TABLE loom.entity_edges
            UPDATE {set_cols}
            WHERE org = {{org:String}}
              AND namespace = {{ns:String}}
              AND {_EDGE_KEY_EXPR} IN {{keys:Array(String)}}
              AND valid_to IS NULL
            """,
            params=params,
        )


async def write_entity_vectors(
    input: MemoryBulkSetInput,
    results: list[Any],  # list[_BulkSetResult]
    embedder: Any,
    *,
    ch: Any,
    entity_embeddings: dict[str, list[float]] | None = None,
) -> None:
    """Embed each unique entity once and insert one row per
    (entity, memory_key) pair into loom.entity_vectors.

    `entity_embeddings` are vectors the caller already has (
    bulk_set embeds the entity texts in its value/key batch); only entities
    missing from it are embedded here."""
    entity_pairs: list[tuple[str, str]] = []  # (entity_text, memory_key)
    seen: set[tuple[str, str]] = set()
    for entry, result in zip(input.entries, results, strict=True):
        for ent_clean in entity_list(entry.entities or []):
            pair = (ent_clean, result.memory_key)
            if pair in seen:
                continue
            seen.add(pair)
            entity_pairs.append(pair)
    if not entity_pairs:
        return

    # Embed each unique entity once (texts repeat across memory_keys): one
    # embed_many call per bulk_set instead of N serial round-trips.
    unique_entities = sorted({pair[0] for pair in entity_pairs})
    embeddings: dict[str, list[float]] = {
        ent: list(vec)
        for ent, vec in (entity_embeddings or {}).items()
        if ent in set(unique_entities) and vec
    }
    missing = [ent for ent in unique_entities if ent not in embeddings]
    if missing:
        embedding_list = await embedder.embed_many(
            await fit_inputs(embedder, missing, path="memory")
        )
        embeddings.update(zip(missing, embedding_list, strict=True))

    now_utc = naive_utc_now()
    rows = [
        {
            "org": input.org,
            "namespace": input.namespace,
            "agent": input.agent,
            "user_id": input.user_id,
            "entity_text": ent,
            "entity_embedding": embeddings[ent],
            "embedding_model": embedder.model_name,
            "embedding_dim": embedder.dim,
            "memory_key": memory_key,
            "tombstoned_at": None,
            "created_at": now_utc,
        }
        for ent, memory_key in entity_pairs
    ]
    await class_index.write_rows("entity_vectors", rows, ch=ch)
    # Committed, not batched: a mis-sized vector fails the shared part of a
    # batched flush, and with it every other insert in that flush.
    await ch.insert(
        "loom.entity_vectors",
        rows,
        settings=committed_insert_settings(),
    )
