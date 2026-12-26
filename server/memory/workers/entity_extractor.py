"""Entity extraction worker.

Scans memories with empty `entities` and calls an LLM to extract named
entities. Persists the result on both `loom.memory` and
`loom.memory_embeddings` so the search-side WHERE on `entities` doesn't
need a join back to the canonical row. Out of the hot path because
entities are an additive recall lift, never load-bearing for correctness.

A labelled row is never sent to the model: the candidate read leaves out derived shadow
namespaces and rows that carry removals, and the pass derives only from the rows
`labels.derive_from` keeps before the gate, so no entity comes from a row a reader may not
see. A graph or entity read serves a name or a fact without testing the reader's removals
of the rows behind it, so a row that carries removals stays unextracted.

On by default; `LOOM_ENTITY_EXTRACT_ENABLED=false` turns it off.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.core import org_registry
from server.core.background import bounded_gather, gather_or_cancel
from server.core.errors import LLMDisabledError
from server.identity.app.vocabulary import extraction_offer
from server.identity.domain.ontology_layers import OntologySnapshot
from server.identity.domain.ontology_offer import OFFERED_ONTOLOGY_NAMES, OfferedType
from server.llm import customer
from server.llm.fallback import request_rejected
from server.memory.app import labels as derivations
from server.memory.app.drops import record_drop
from server.memory.app.extract.prompts import offered_type_line
from server.memory.app.model_attribution import attribution_for
from server.memory.domain.entity_sentinels import NONE_SENTINEL, PARSE_FAILED_SENTINEL
from server.memory.domain.graph_quality import MAX_ROW_ENTITIES, canonical_entity_text
from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.domain.repair_walk import Key, key_of
from server.memory.domain.sensitivity import value_reads_high
from server.memory.store.rows import IDENTITY_COLUMNS, IdentityKey, identity_key
from server.memory.workers import repair_walk
from server.observability import cost_accumulator
from server.observability.budget import namespaces_over_cap
from server.observability.genai import staged
from server.settings import settings
from server.settings.budgets import llm_max_tokens
from server.workers import pass_context
from server.workers.cost_event import SpendPart, emit_split_cost_events, parts_of_rows
from server.workers.status import record_pass

_HEAL_LAST_RUN: dict[str, float] = {"at": 0.0}


def _heal_due(now: float | None = None) -> bool:
    """True once per entity_heal_interval_seconds (0 = every pass); the first
    call after boot is due. Marks the run when it says yes."""
    from server.settings import settings

    interval = float(settings.entity_heal_interval_seconds)
    t = time.monotonic() if now is None else now
    if interval > 0 and _HEAL_LAST_RUN["at"] > 0.0 and t - _HEAL_LAST_RUN["at"] < interval:
        return False
    _HEAL_LAST_RUN["at"] = t
    return True


log = logging.getLogger(__name__)


# What one value's entities are; the single and the batched prompt share it.
_CRITERIA = f"""\
Prioritize by salience:
  1. people (names), places (cities, regions), organizations / companies
  2. projects, products, tools, technologies
  3. file paths, identifiers (URLs, ticket IDs, commit shas)

Exclude generic English nouns, adjectives, verbs, pronouns, stopwords.
Deduplicate. At most {MAX_ROW_ENTITIES} entities — keeps downstream embedding cost
bounded; if more than {MAX_ROW_ENTITIES} candidates exist, keep the highest-salience ones.
"""

_EXTRACT_PROMPT = f"""\
Extract the named entities from this memory value as a JSON array of
short lowercased strings.

{_CRITERIA}
Return [] if the value has no entities meeting these criteria.

Return EXACTLY a JSON array, no surrounding prose, no code fence:
  ["alice", "postgres", "web-01"]
"""

_BATCH_PROMPT = f"""\
The input is a JSON object that maps a value id to a memory value. Extract
the named entities from each memory value as a JSON array of short
lowercased strings. Read each value on its own: an entity of one value
never goes in another value's array.

{_CRITERIA}
Give [] for a value that has no entities meeting these criteria.

Return EXACTLY one JSON object that maps every value id to its array, no
surrounding prose, no code fence:
  {{"1": ["alice", "postgres", "web-01"], "2": []}}
"""

# The batched prompt of a namespace that accepts an entity type: each entity comes with a
# listed type or none. The offered types' lines follow it (`_batch_prompt`).
_BATCH_PROMPT_TYPED = f"""\
The input is a JSON object that maps a value id to a memory value. Extract
the named entities from each memory value as a JSON array of objects, each
with the entity's name, a short lowercased string, and its type: one of the
entity types listed below, by its name, or "" when no listed type clearly
applies. Never invent a type. Read each value on its own: an entity of one
value never goes in another value's array.

{_CRITERIA}
Give [] for a value that has no entities meeting these criteria.

Return EXACTLY one JSON object that maps every value id to its array, no
surrounding prose, no code fence:
  {{"1": [{{"name": "alice", "type": ""}}, {{"name": "web-01", "type": "<a type>"}}], "2": []}}

The entity types:
"""

# The `typed_at` of a type row the extractor writes: the oldest, so the vote takes any
# writer's typing of the entity in the value over it (`_type_rows`).
_EXTRACTED_AT = datetime(1970, 1, 1)


@dataclass(frozen=True)
class EntityExtractorConfig:
    """The scope a pass reads; its sizes are the `entity_extract_*` settings."""

    org_filter: str | None = None
    namespace_filter: str | None = None


@dataclass
class EntityExtractorResult:
    # The model's answers; `rows_written` says what landed (a head moved since is left).
    extracted: list[dict[str, Any]] = field(default_factory=list)
    skipped_no_value: int = 0
    healed_divergent: int = 0  # mirror rows re-emitted with memory's entities
    # Rows dropped because the namespace was over its 24h LLM cost cap.
    skipped_over_budget: int = 0
    # Rows of an org whose model calls are switched off, left for later.
    skipped_switched_off: int = 0
    # LLM replies that were not a parseable JSON array. The row is left unwritten, not
    # stamped `_none_` ("genuinely no entities" forever), and retried as "The candidate
    # read is a queue" below describes.
    parse_failures: int = 0
    # Values due a call of their own: a batched answer left them out or gave them in another
    # shape, or the provider rejected their batched call for what it carries.
    fallback_calls: int = 0
    # Values sent alone whose typed answer did not parse, each asked again for its names
    # alone: a second call for the value.
    typed_unparsed: int = 0
    # Rows that exhausted `memory_entity_extract_parse_fail_max` and were stamped `_parse_failed_`.
    parse_poisoned: int = 0
    # Rows whose value reads as high, whatever their label: never sent to the model, stamped
    # `_none_` so the scan stops picking them up.
    skipped_sensitive: int = 0
    # Rows left for a later pass: their group came due in the second half of the pass's
    # deadline, their calls had not finished at three quarters of it or were cancelled, or
    # LOOM_LLM_PROVIDER=none, applied during the pass, refused them a model.
    deferred: int = 0
    # Rows the batch write put on each table.
    rows_written: dict[str, int] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)


# Sentinel written when the LLM returned a well-formed empty array: the row
# genuinely has no entities and must leave the `empty(entities)` rescan.
_NONE_SENTINEL = NONE_SENTINEL  # "_none_"
# Sentinel written after `memory_entity_extract_parse_fail_max` consecutive unparseable replies for
# the SAME row. Distinct from `_none_` so an operator can tell "nothing to
# extract" from "the model never answered in the requested shape", and so the
# row stops burning LLM budget every pass. Reset by re-running extraction
# (any write that empties `entities`).
_PARSE_FAILED_SENTINEL = PARSE_FAILED_SENTINEL  # "_parse_failed_"

# In-process per-row parse-failure streaks. Keyed by the full identity tuple +
# memory_key. Process-local on purpose: a restart grants the row another
# `memory_entity_extract_parse_fail_max` attempts, which is the cheap and correct default (the
# alternative is a column on loom.memory for a worker-internal counter).
# Bounded so a pathological corpus can't grow it without limit.
_parse_fail_streaks: dict[tuple[str, ...], int] = {}
_PARSE_FAIL_STREAKS_CAP = 10_000  # not a setting: bounds memory; a dropped streak restarts


def _note_parse_failure(row_key: tuple[str, ...]) -> int:
    """Bump and return the row's consecutive parse-failure count."""
    if len(_parse_fail_streaks) >= _PARSE_FAIL_STREAKS_CAP and row_key not in _parse_fail_streaks:
        _parse_fail_streaks.clear()
    n = _parse_fail_streaks.get(row_key, 0) + 1
    _parse_fail_streaks[row_key] = n
    return n


class Named(NamedTuple):
    """A value's entities as an answer gives them."""

    names: list[str]  # canonical (`canonical_entity_text`), deduped, at most MAX_ROW_ENTITIES
    # name -> the type the answer gave it, as written; a name with none absent
    types: dict[str, str]


def _parse_entities(text: str) -> Named | None:
    """First JSON array in the response, canonical (`canonical_entity_text`) + deduped.

    Returns None when the reply contains no parseable JSON array — a
    PARSE FAILURE, distinct from `[]` ("the model said there are none").
    The caller must not write the `_none_` sentinel for None: doing so
    would remove the row from the `empty(entities)` rescan permanently on
    the strength of a garbled reply.
    """
    match = re.search(r"\[\s*(?:\"[^\"]*\"(?:\s*,\s*\"[^\"]*\")*)?\s*\]", text)
    if not match:
        return None
    try:
        raw = json.loads(match.group(0))
    except (ValueError, TypeError):
        return None
    return _entity_list(raw)


def _entity_list(raw: Any) -> Named | None:
    """A JSON array of entities, canonical and deduped, at most MAX_ROW_ENTITIES; None for
    anything else. Each is a name, or a typed answer's object of a `name` and a `type`."""
    if not isinstance(raw, list):
        return None
    items: list[tuple[str, str]] = []
    for v in raw:
        if (item := _item(v)) is None:
            return None
        items.append(item)
    named = Named([], {})
    for name, given in items:
        norm = canonical_entity_text(name)
        if norm and norm not in named.names:
            named.names.append(norm)
            if given:
                named.types[norm] = given
        if len(named.names) >= MAX_ROW_ENTITIES:
            break
    return named


def _item(v: Any) -> tuple[str, str] | None:
    """(name, type) of one entity of an answer: a name, or an object of a `name` and a
    `type`, whose type reads as none ('') unless it is a string, so the entity stays;
    None for anything else."""
    if isinstance(v, str):
        return v, ""
    if isinstance(v, dict) and isinstance(name := v.get("name"), str):
        given = v.get("type")
        return name, given.strip() if isinstance(given, str) else ""
    return None


def _parse_batch(text: str, count: int) -> list[Named | None]:
    """Each value's entities from a batched reply, in the order sent (ids "1" to `count`):
    None for a value the reply left out or gave as something other than an array of
    names or `{name, type}` objects, and for every value when the reply holds no JSON
    object."""
    start, end = text.find("{"), text.rfind("}")
    try:
        answer = json.loads(text[start : end + 1]) if 0 <= start < end else None
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        return [None] * count
    return [_entity_list(answer.get(str(i + 1))) for i in range(count)]


# not a setting: bounds what one value adds to a call.
_SENT_CHARS = 2000


def _sent(value: str) -> str:
    """The part of `value` a call carries, by which its row's share of the bill is weighed."""
    return value[:_SENT_CHARS]


@staged("entity_extract")
async def _extract(value_str: str) -> Named | None:
    from server.llm.client import get_llm_client
    from server.memory.app.extract import with_strict_examples_preamble

    client = get_llm_client()
    result = await client.complete(
        with_strict_examples_preamble(_EXTRACT_PROMPT),
        _sent(value_str),
        max_tokens=llm_max_tokens("entity_extract"),
    )
    return _parse_entities(result.text)


@staged("entity_extract")
async def _extract_batch(
    values: list[str], types: Sequence[OfferedType] = ()
) -> list[Named | None]:
    """One call for several values, each cut as `_extract` cuts it and keyed by its place
    ("1" for the first); `_parse_batch` reads the reply. With offered `types`, the call
    asks for a listed type per entity (`_batch_prompt`)."""
    from server.llm.client import get_llm_client
    from server.memory.app.extract import with_strict_examples_preamble

    keyed = {str(i + 1): _sent(v) for i, v in enumerate(values)}
    each = llm_max_tokens("entity_extract_typed") if types else llm_max_tokens("entity_extract")
    client = get_llm_client()
    result = await client.complete(
        with_strict_examples_preamble(_batch_prompt(types)),
        json.dumps(keyed, ensure_ascii=False),
        max_tokens=each * len(values),
        response_format={"type": "json_object"},
    )
    return _parse_batch(result.text, len(values))


def _batch_prompt(types: Sequence[OfferedType]) -> str:
    """The batched call's instructions: the untyped prompt, or with offered `types` the
    typed one and a line per type."""
    if not types:
        return _BATCH_PROMPT
    return _BATCH_PROMPT_TYPED + "\n".join(offered_type_line(t) for t in types) + "\n"


# The candidate read is a queue. Every pass reads the keys of memories created in the
# last `entity_extract_recent_seconds` (a fresh row written without entities is minutes
# old; on a quiet store this is a 0.1 MB read) and then draws the rest of its batch from a
# queue of backlog keys. When the queue is empty, one step of the walk over every memory
# (`repair_walk`) fills it with the unentitied keys of one slice; the walk moves past the
# slice once the queue has drained, or reads it again when a key was left for another
# attempt. Phase two reads type and value for exactly the keys the pass will work on.
# Module state, like the entity heal's clock.
#
# A key left for another attempt (an LLM error, an unparseable reply, a failed read) is
# retried this way. A fresh row is read again only while it is inside
# `entity_extract_recent_seconds` (never at 0), and newer fresh rows, read newest first up
# to `entity_extract_pass_rows` a pass, can crowd it out before then; the walk retries it
# after that, when its slice comes round. A key the pass took from the backlog has its
# slice read again once the queue has drained, up to `memory_entity_extract_parse_fail_max`
# reads of the slice in all; past that the walk moves on and the key waits for the walk's
# next lap.
_backlog_keys: deque[dict[str, Any]] = deque()
_walk = repair_walk.Walk("entity_extractor")


@dataclass
class _QueuedSlice:
    """The walk step whose keys the backlog queue holds."""

    step: repair_walk.Step
    stopped_at: Key | None  # where its read stopped; None: at the slice's end
    reads: int = 1
    # A key was left for another attempt (an LLM error, an unparseable reply, a failed
    # read): the slice is read again once the queue has drained.
    again: bool = False
    # The keys this pass took from the queue: only their failure has the slice read again.
    in_pass: set[IdentityKey] = field(default_factory=set)


_queued: _QueuedSlice | None = None


def _swap_queued(new: _QueuedSlice | None) -> _QueuedSlice | None:
    """Make `new` the queued slice; returns the one it replaces. Apart from `_fill_backlog`
    because a function that reads a LIVE setting may not assign a global."""
    global _queued
    old, _queued = _queued, new
    return old


def _read_slice_again(row: dict[str, Any] | None = None) -> None:
    """Have the queued slice read again: `row`, one of the keys this pass took from it, was
    left for another attempt; with no row, a read of its keys failed. A fresh row from
    outside the slice does not count (see "The candidate read is a queue")."""
    if _queued is not None and (row is None or identity_key(row) in _queued.in_pass):
        _queued.again = True


def interleave_by_namespace(keys: list[dict[str, Any]], run: int) -> list[dict[str, Any]]:
    """The backlog queue takes namespaces in turn, up to `run` keys of each at a time, each
    one's keys in the order they came (a slice's in key order, so a run mostly holds one
    user's and session's keys): one large namespace cannot hold the head of the queue, and
    a run can fill a model call."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for k in keys:
        groups.setdefault((str(k.get("org")), str(k.get("namespace"))), []).append(k)
    out: list[dict[str, Any]] = []
    queues = list(groups.values())
    while queues:
        for q in queues:
            out += q[:run]
            del q[:run]
        queues = [q for q in queues if q]
    return out


def _entity_update(
    r: dict[str, Any], entities: list[str], types: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """One row of the pass's batch write: the row's identity, the version and content hash
    read, and its entities; with the `types` an answer gave them, those and the row's id,
    which its type rows carry (`_type_rows`)."""
    read = {c: r[c] for c in (*IDENTITY_COLUMNS, "version", "content_sha256")}
    if types:
        read |= {"memory_id": r["memory_id"], "types": dict(types)}
    return read | {"entities": entities}


async def _next_candidates(cfg: EntityExtractorConfig, refused: list[str]) -> list[dict[str, Any]]:
    """The rows this pass works on: fresh rows first (the windowed one-shot
    read), then backlog keys from the queue, read in one phase-two call. Under Postgres
    only the rows the authority still serves at the version read (`served_rows`), so a
    value deleted, revised or redacted there but not yet in ClickHouse never goes to the
    model. Fresh rows it no longer serves free their slots for backlog keys; a backlog
    key it no longer serves is dropped and its slot goes unused this pass."""
    import server.memory.store as memory_repo

    if _queued is not None:
        _queued.in_pass.clear()
    limit = int(settings.entity_extract_pass_rows)
    recent = int(settings.entity_extract_recent_seconds)
    # An org whose model calls are switched off, or that is not active, keeps its rows.
    off = await customer.switched_off_orgs() | set(refused)
    rows: list[dict[str, Any]] = []
    if recent > 0:
        rows = await memory_repo.served_rows(
            await memory_repo.find_unentitied_memories(
                batch_size=limit,
                org_filter=cfg.org_filter,
                namespace_filter=cfg.namespace_filter,
                since_seconds=recent,
                exclude_orgs=off,
            )
        )
    if len(rows) >= limit:
        return rows
    taken = {identity_key(r) for r in rows}
    try:
        if not _backlog_keys:
            await _fill_backlog(cfg, off)
        keys: list[dict[str, Any]] = []
        while len(rows) + len(keys) < limit and _backlog_keys:
            k = _backlog_keys.popleft()
            key = identity_key(k)
            if _queued is not None:
                _queued.in_pass.add(key)
            if key in taken:
                continue
            taken.add(key)
            keys.append(k)
        if keys:
            rows += await memory_repo.served_rows(await memory_repo.read_unentitied_rows(keys))
    except Exception as e:  # noqa: BLE001 — the backlog never costs the fresh rows their pass
        log.warning("entity_extractor: backlog read skipped this pass: %s", e)
        pass_context.note_failure(e, "backlog_scan")
        _read_slice_again()
    return rows


async def _fill_backlog(cfg: EntityExtractorConfig, off: frozenset[str]) -> None:
    """One step of the walk: move past the slice whose keys the queue held, then queue
    the unentitied keys of the next slice. A slice whose keys were left for another
    attempt is read again instead, up to `memory_entity_extract_parse_fail_max` reads, so
    one failing key or an LLM outage cannot hold the walk. An org in `off` (model calls
    switched off, or not active) is passed over. A slice with no such key is passed at
    once."""
    import server.memory.store as memory_repo

    queued = _swap_queued(None)
    step = None
    reads = 1
    if queued is not None:
        if queued.again and queued.reads < settings.memory_entity_extract_parse_fail_max:
            step, reads = queued.step, queued.reads + 1
        else:
            await _walk.finish(queued.step, stopped_at=queued.stopped_at)
    if step is None:
        step = await _walk.next_slice(
            passed_over=off, org_filter=cfg.org_filter, namespace_filter=cfg.namespace_filter
        )
    if step is None:
        return
    limit = int(settings.repair_slice_rows)
    keys = await memory_repo.find_unentitied_keys(
        batch_size=limit,
        key_slice=step.key_slice,
        namespace_filter=cfg.namespace_filter,
        exclude_orgs=off,
    )
    # A slice holds at most `limit` keys unless rows landed in it since its end was read;
    # a read cut there goes on after its last key.
    stopped_at = key_of(keys[-1]) if len(keys) >= limit else None
    if not keys:
        await _walk.finish(step, stopped_at=stopped_at)
        return
    _backlog_keys.extend(interleave_by_namespace(keys, int(settings.entity_extract_call_rows)))
    _swap_queued(_QueuedSlice(step, stopped_at, reads))


def _call_key(r: dict[str, Any]) -> tuple[str, str, str, str]:
    """The rows one call may carry together: one namespace's, since the cost cap and the
    cost event count by namespace, and one user's and session's. An answer is stored on its
    row and served to readers scoped to that user or session (`read_scope`), so a value
    never shares a call with one those readers may not see."""
    return (str(r["org"]), str(r["namespace"]), str(r["user_id"]), str(r["session_id"]))


async def _call_groups(
    rows: list[dict[str, Any]], size: int
) -> list[tuple[customer.Attribution, list[dict[str, Any]]]]:
    """`rows` cut into model calls of at most `size` values, each of one `_call_key` and
    one identity (`customer.groups`)."""
    by_key: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    for r in rows:
        by_key.setdefault(_call_key(r), []).append(r)
    out = []
    for same in by_key.values():
        found = await customer.groups(attribution_for(r, {}) for r in same)
        for who, positions in found.items():
            group = [same[i] for i in positions]
            out += [(who, group[i : i + size]) for i in range(0, len(group), size)]
    return out


def _scope(r: Mapping[str, Any]) -> tuple[str, str]:
    return (str(r["org"]), str(r["namespace"]))


# not a setting: the per-namespace reads one pass awaits at once; the ClickHouse pool bounds
# the total
_READS_AT_ONCE: Final = 8


async def _snapshots(
    groups: list[tuple[customer.Attribution, list[dict[str, Any]]]],
) -> dict[tuple[str, str], OntologySnapshot]:
    """The ontology snapshot of each namespace the calls are for that accepts an entity
    type: its calls offer the types and ask for one per entity. Each namespace's snapshot
    is read to find out (`_snapshot`), up to `_READS_AT_ONCE` at once."""
    scopes = sorted({_scope(rows[0]) for _, rows in groups})
    snaps = await bounded_gather(_READS_AT_ONCE, (_snapshot(org, ns) for org, ns in scopes))
    return {
        scope: snap
        for scope, snap in zip(scopes, snaps, strict=True)
        if snap is not None and not snap.types.empty
    }


async def _snapshot(org: str, namespace: str) -> OntologySnapshot | None:
    """The namespace's ontology snapshot, from the process cache while it is fresh
    (`load_snapshot`), or None when it cannot be read. Its values are then extracted
    untyped and never offered again, so the failure is noted on the pass, as a failed read
    of the held types is (`_type_rows`)."""
    from server.identity.app.namespace_ontology import load_snapshot

    try:
        return await load_snapshot(org, namespace)
    except Exception as e:  # noqa: BLE001 — a type only labels; the entities stand
        log.warning("entity_extractor: the ontology of %s/%s is unread: %s", org, namespace, e)
        pass_context.note_failure(e, "entity_types")
        return None


async def _offered(
    snap: OntologySnapshot | None, rows: list[dict[str, Any]]
) -> Sequence[OfferedType]:
    """The types one call for the values of `rows` offers: none for a namespace that
    accepts none (`snap` None), else all of them in name order while they fit the offer,
    or the ones these values name first, in batch order (`extraction_offer`), so a value
    sent alone is offered its own. The types alone decide: the call offers no verb, so
    verbs past the cap leave the type lines that end its system prompt the same for every
    call of the namespace, which keeps the provider's cached prefix. Each value's sent text
    is read on its own, whole: joined, a full batch of long values would pass the length
    one text is read to (`MATCH_TEXT_CHARS`)."""
    if snap is None:
        return ()
    if len(snap.offerable.types) <= OFFERED_ONTOLOGY_NAMES:
        return snap.offerable.types
    return (await extraction_offer(snap, *(_sent(r["value"]) for r in rows), verbs=False)).types


async def _type_rows(
    updates: list[dict[str, Any]], snapshots: Mapping[tuple[str, str], OntologySnapshot]
) -> list[dict[str, Any]]:
    """The type rows of the entities the answers typed: each type that names an accepted
    type of the namespace, by its name or an alias (one outside the call's offer too),
    as the row's identity and value, stamped `_EXTRACTED_AT` so a writer's typing of the
    entity in the row always takes the vote. An entity that already has a type in the
    row's value is left out: a row equal to a writer's but for `typed_at` would collapse
    it to the extractor's stamp. One read of those types per namespace typed, up to
    `_READS_AT_ONCE` at once; a failed one types nothing there, as a type only labels."""
    from server.core.ch import get_client
    from server.memory.store import entity_type_rows

    typed: dict[tuple[str, str], list[tuple[dict[str, Any], dict[str, str]]]] = {}
    for u in updates:
        snap = snapshots.get(_scope(u))
        if snap is None or not u.get("types") or not is_content_hash(u["content_sha256"]):
            continue
        resolved = {
            name: lookup.name
            for name, given in u["types"].items()
            if (lookup := snap.types.resolve(given)).state == "accepted"
        }
        if resolved:
            typed.setdefault(_scope(u), []).append((u, resolved))
    ch = get_client()

    async def rows_of(
        org: str, ns: str, items: list[tuple[dict[str, Any], dict[str, str]]]
    ) -> list[dict[str, Any]]:
        try:
            held = await entity_type_rows.typed_names(
                ch,
                org=org,
                namespace=ns,
                values={(u["memory_id"], u["content_sha256"]) for u, _ in items},
                names={name for _, resolved in items for name in resolved},
            )
        except Exception as e:  # noqa: BLE001 — a type only labels; the entities stand
            log.warning("entity_extractor: the types in %s/%s are unread: %s", org, ns, e)
            pass_context.note_failure(e, "entity_types")
            return []
        rows: list[dict[str, Any]] = []
        for u, resolved in items:
            have = held.named.get((u["memory_id"], u["content_sha256"]), set())
            kept = {name: t for name, t in resolved.items() if name not in have}
            rows += entity_type_rows.type_rows(u, kept, typed_at=_EXTRACTED_AT)
        return rows

    each = await bounded_gather(
        _READS_AT_ONCE, (rows_of(org, ns, items) for (org, ns), items in typed.items())
    )
    return [row for rows in each for row in rows]


def _fail(rows: list[dict[str, Any]], e: Exception, result: EntityExtractorResult) -> None:
    """A failed call: its rows are left for another attempt, with no sentinel."""
    for r in rows:
        _read_slice_again(r)
        result.failures.append(
            f"{r['org']}/{r['namespace']}/{r['memory_key']}: {type(e).__name__}: {e}"
        )


@contextmanager
def _billed_call(rows: list[dict[str, Any]]) -> Iterator[None]:
    """Write what one model call for the values of `rows` spent as a ledger row for each agent
    and run among them (`_call_key` keeps the rest of the scope one). Billed call by call, a
    value pays for no call that did not carry it. The accumulator is the call's own, since
    calls run at once."""
    started = time.monotonic()
    org, namespace, user_id, session_id = _call_key(rows[0])
    with cost_accumulator.isolated_op():
        try:
            yield
        finally:
            # Also when the pass is cancelled: the provider billed what was already sent.
            emit_split_cost_events(
                lambda: parts_of_rows(rows, lambda i: [_sent(rows[i]["value"])]),
                whole=SpendPart(org, namespace, user_id=user_id, session_id=session_id),
                operation="worker.entity_extractor",
                started=started,
            )


async def _extract_one(
    who: customer.Attribution,
    r: dict[str, Any],
    result: EntityExtractorResult,
    updates: list[dict[str, Any]],
    snap: OntologySnapshot | None = None,
) -> None:
    """A call of its own for the value of `r`, offering the types it names (`_offered`);
    the outcome goes on `result`, the entities on `updates`. Offered types go through the
    batched prompt, a batch of one, as only that prompt asks for them; an answer to it that
    does not parse is asked again for names alone, so the typed shape never costs a value
    its entities."""
    try:
        types = await _offered(snap, [r])
        with _billed_call([r]), customer.attributed(who):
            named: Named | None = None
            if types:
                [named] = await _extract_batch([r["value"]], types)
                if named is None:
                    result.typed_unparsed += 1
            if named is None:  # an untyped namespace, or a typed answer that did not parse
                named = await _extract(r["value"])
    except customer.HOLDS:
        # Switched off since the scan, or the switch unread: left for later, no sentinel.
        result.skipped_switched_off += 1
        return
    except LLMDisabledError:
        # LOOM_LLM_PROVIDER=none applied since the group started: no failure.
        _defer([r], result)
        return
    except Exception as e:  # noqa: BLE001 — one call's failure must not stop the pass
        _fail([r], e, result)
        return
    _settle(r, named, result, updates)


async def _extract_group(
    who: customer.Attribution,
    rows: list[dict[str, Any]],
    result: EntityExtractorResult,
    updates: list[dict[str, Any]],
    snap: OntologySnapshot | None = None,
) -> None:
    """One call for the values of `rows`, offering the types they name (`_offered`; none:
    an untyped call), then a call of its own for each value the answer left out or gave in
    another shape (`_extract_one`). A call the provider rejected for what it carries (a
    value its filter refuses, a request too long for the model) sends each value alone, so
    the rejection fails only its own row; any other failure fails every row. Cut by the
    pass's deadline, or refused because LOOM_LLM_PROVIDER=none applied since it started,
    the group keeps the answers it has and leaves the other rows for a later pass."""
    if len(rows) == 1:
        await _extract_each(who, rows, result, updates, snap)
        return
    try:
        types = await _offered(snap, rows)
        with _billed_call(rows), customer.attributed(who):
            answers = await _extract_batch([r["value"] for r in rows], types)
    except asyncio.CancelledError:
        _defer(rows, result)
        raise
    except customer.HOLDS:
        result.skipped_switched_off += len(rows)
        return
    except LLMDisabledError:
        _defer(rows, result)
        return
    except Exception as e:  # noqa: BLE001 — one call's failure must not stop the pass
        if not request_rejected(e):
            _fail(rows, e, result)
            return
        log.info(
            "entity_extractor: a call for %d values was rejected (%s); sending each alone",
            len(rows),
            e,
        )
        answers = [None] * len(rows)
    # The answers are settled before the calls alone, which the deadline may cut.
    alone = []
    for r, entities in zip(rows, answers, strict=True):
        if entities is None:
            alone.append(r)
        else:
            _settle(r, entities, result, updates)
    result.fallback_calls += len(alone)
    await _extract_each(who, alone, result, updates, snap)


async def _extract_each(
    who: customer.Attribution,
    rows: list[dict[str, Any]],
    result: EntityExtractorResult,
    updates: list[dict[str, Any]],
    snap: OntologySnapshot | None = None,
) -> None:
    """A call of its own for each of `rows`, one after another. Cut by the pass's deadline,
    it leaves the row in the cut call and the rows after it for a later pass."""
    for i, r in enumerate(rows):
        try:
            await _extract_one(who, r, result, updates, snap)
        except asyncio.CancelledError:
            _defer(rows[i:], result)
            raise


async def _extract_unless_off(
    who: customer.Attribution,
    rows: list[dict[str, Any]],
    result: EntityExtractorResult,
    updates: list[dict[str, Any]],
    snap: OntologySnapshot | None = None,
) -> None:
    """The model calls for one group of `rows` (`_extract_group`), unless their org's model
    calls are switched off."""
    try:
        off = await customer.switched_off(who.org)
    except asyncio.CancelledError:
        _defer(rows, result)
        raise
    if off:
        # Backlog keys queued before the switch: left for later, no sentinel.
        result.skipped_switched_off += len(rows)
        return
    await _extract_group(who, rows, result, updates, snap)


async def _run_calls(
    groups: list[tuple[customer.Attribution, list[dict[str, Any]]]],
    stop_at: float,
    cut_at: float,
    result: EntityExtractorResult,
    updates: list[dict[str, Any]],
    snapshots: Mapping[tuple[str, str], OntologySnapshot],
) -> None:
    """The model calls for `groups`, up to `entity_extract_call_concurrency` at once, each
    of a namespace in `snapshots` offering its types. No group starts at `stop_at` or later, or
    once LOOM_LLM_PROVIDER=none applies, and the calls still running at `cut_at` are cut;
    the rows of all three wait for a later pass."""
    calls = iter(groups)

    async def take_calls() -> None:
        for who, group in calls:
            # Under a `none` applied mid-pass, a group no call has taken builds no client,
            # which would refuse, and reads no model-call switch, whose failed read would
            # end the pass.
            if time.monotonic() >= stop_at or settings.llm_disabled():
                _defer(group, result)
            else:
                snap = snapshots.get(_scope(group[0]))
                await _extract_unless_off(who, group, result, updates, snap)

    width = min(int(settings.entity_extract_call_concurrency), len(groups))
    try:
        async with asyncio.timeout(cut_at - time.monotonic()) as cut:
            await gather_or_cancel(*(take_calls() for _ in range(width)))
    except TimeoutError:
        if not cut.expired():
            raise
        # The cut calls left their rows for a later pass; so do the groups no call took.
        for _, group in calls:
            _defer(group, result)
        log.warning(
            "entity_extractor: calls still running near the pass's deadline were cut; "
            "%d rows left for a later pass",
            result.deferred,
        )


def _defer(rows: list[dict[str, Any]], result: EntityExtractorResult) -> None:
    """Rows the pass had no time left for, whose call was cancelled, or that a `none`
    applied during the pass refused a model: they wait for a later pass, with no
    sentinel."""
    for r in rows:
        _read_slice_again(r)
    result.deferred += len(rows)


def _settle(
    r: dict[str, Any],
    named: Named | None,
    result: EntityExtractorResult,
    updates: list[dict[str, Any]],
) -> None:
    """What a call answered for one row: its entities and the types it gave them, a
    sentinel, or a parse failure. A parse failure is always the names-alone call of a value
    sent alone: a batched or typed answer with no array for a value asks again."""
    types: dict[str, str] = {}
    if named is None:
        # Parse failure, NOT "no entities": leave the row for another attempt (see
        # "The candidate read is a queue"); after `memory_entity_extract_parse_fail_max`
        # consecutive failures stamp the distinct `_parse_failed_` sentinel so it
        # stops costing an LLM call.
        result.parse_failures += 1
        row_key = identity_key(r)
        streak = _note_parse_failure(row_key)
        record_drop(
            r["org"],
            r["namespace"],
            "entity.extract",
            "parse_failed",
            item=r["memory_key"],
        )
        if streak < settings.memory_entity_extract_parse_fail_max:
            _read_slice_again(r)
            log.warning(
                "entity_extractor: unparseable LLM reply for %s/%s/%s "
                "(attempt %d/%d); leaving row for another attempt",
                r["org"],
                r["namespace"],
                r["memory_key"],
                streak,
                settings.memory_entity_extract_parse_fail_max,
            )
            return
        record_drop(
            r["org"],
            r["namespace"],
            "entity.extract",
            "parse_poisoned",
            item=r["memory_key"],
        )
        log.warning(
            "entity_extractor: %d consecutive unparseable replies for "
            "%s/%s/%s; writing %r sentinel",
            streak,
            r["org"],
            r["namespace"],
            r["memory_key"],
            _PARSE_FAILED_SENTINEL,
        )
        _parse_fail_streaks.pop(row_key, None)
        result.parse_poisoned += 1
        entities = [_PARSE_FAILED_SENTINEL]
    elif not named.names:
        # Sentinel so the empty() filter stops re-scanning a row
        # that genuinely has no entities.
        entities = [_NONE_SENTINEL]
    else:
        entities, types = named.names, named.types
    updates.append(_entity_update(r, entities, types))
    result.extracted.append(
        {
            "org": r["org"],
            "namespace": r["namespace"],
            "memory_key": r["memory_key"],
            "entities": entities,
        }
    )


async def run_pass(
    cfg: EntityExtractorConfig | None = None,
) -> EntityExtractorResult:
    """One batch: find memories with empty entities, extract, update."""
    cfg = cfg or EntityExtractorConfig()
    result = EntityExtractorResult()

    import server.memory.store as memory_repo
    from server.workers.registry import pass_deadline_seconds

    # No new group of values goes to the model in the second half of the pass's deadline,
    # and the calls still running at three quarters of it are cut: the last quarter is the
    # batch write's, so a slow pass writes what its finished calls extracted.
    deadline = pass_deadline_seconds("entity_extractor")
    started = time.monotonic()
    stop_at, cut_at = started + deadline / 2, started + deadline * 3 / 4

    with record_pass("entity_extractor") as rec:
        refused = await org_registry.work_refused()
        # None: a shut cell gate, nothing may be taken. Under LOOM_LLM_PROVIDER=none no
        # value goes to a model, so none is read; the heal below calls no model and keeps
        # its clock. Each row is checked again after the read: an org suspended since
        # then waits.
        rows = (
            []
            if refused is None or settings.llm_disabled()
            else await _next_candidates(cfg, refused)
        )
        rows = [r for r in rows if org_registry.takes_work(r["org"], refused)]
        # Never past the gate: a graph or entity read serves what a row with removals gave
        # to a reader the removals hide the row from.
        rows = derivations.derive_from("entity_extractor", rows, gated=False)
        if not rows:
            # Nothing to extract — the supervisor sleeps the
            # idle interval; the first pass with a row brings the interval back.
            pass_context.mark_idle()

        # The 24 h cost-cap verdict for every namespace of
        # this pass's rows in ONE statement, before the LLM loop — not two
        # point reads per namespace per pass (a `sum(upstream_cost_usd)` scan
        # of agent_events each).
        with_value = [r for r in rows if (r.get("value") or "").strip()]
        result.skipped_no_value += len(rows) - len(with_value)
        over_cap = (
            await namespaces_over_cap({(r["org"], r["namespace"]) for r in with_value})
            if with_value
            else {}
        )
        # The rows this pass extracted; written once, after the calls, in
        # five statements for the batch instead of five per row.
        updates: list[dict[str, Any]] = []
        to_extract: list[dict[str, Any]] = []
        for r in with_value:
            if value_reads_high(r["value"]):
                # A row whose value reads as high, whatever its label, never goes to the
                # model; the sentinel keeps the next pass from picking it up.
                updates.append(_entity_update(r, [_NONE_SENTINEL]))
                result.skipped_sensitive += 1
            elif over_cap.get((r["org"], r["namespace"]), False):
                result.skipped_over_budget += 1
            else:
                to_extract.append(r)

        groups = await _call_groups(to_extract, int(settings.entity_extract_call_rows))
        snapshots = await _snapshots(groups) if groups else {}
        await _run_calls(groups, stop_at, cut_at, result, updates, snapshots)
        if updates:
            result.rows_written = await memory_repo.apply_entities_batch(
                updates,
                type_rows=await _type_rows(updates, snapshots) if snapshots else (),
                types_failed=lambda e: pass_context.note_failure(e, "entity_types"),
            )
        # Self-heal the mirror: a pass that finds nothing new to extract is
        # still the right moment to close the divergence the gauge reports —
        # but the join behind it costs 268 MB of reads, so on its own clock
        # (entity_heal_interval_seconds), not every pass.
        if _heal_due():
            try:
                result.healed_divergent = await memory_repo.heal_divergent_entities(limit=200)
                if result.healed_divergent:
                    log.info(
                        "entity_extractor: re-emitted %d divergent mirror rows",
                        result.healed_divergent,
                    )
            except Exception as e:  # noqa: BLE001 — heal is additive, never fatal
                log.warning("entity_extractor: divergence heal failed: %s", e)
                pass_context.note_failure(e, "heal")
        rec.outcome = {
            "extracted": len(result.extracted),
            "skipped_no_value": result.skipped_no_value,
            "skipped_over_budget": result.skipped_over_budget,
            "parse_failures": result.parse_failures,
            "fallback_calls": result.fallback_calls,
            "typed_unparsed": result.typed_unparsed,
            "parse_poisoned": result.parse_poisoned,
            "skipped_sensitive": result.skipped_sensitive,
            "failed": len(result.failures),
            "deferred": result.deferred,
            "healed_divergent": result.healed_divergent,
            "memory_rows_written": int(result.rows_written.get("memory", 0)),
            "mirror_rows_written": int(result.rows_written.get("memory_embeddings", 0)),
            "type_rows_written": int(result.rows_written.get("entity_type_rows", 0)),
            "idle": not rows,
        }

    if result.extracted or result.failures or result.parse_failures or result.fallback_calls:
        log.info(
            "entity_extractor: extracted=%d skipped=%d parse_failed=%d parse_poisoned=%d "
            "fallback=%d typed_unparsed=%d failed=%d",
            len(result.extracted),
            result.skipped_no_value,
            result.parse_failures,
            result.parse_poisoned,
            result.fallback_calls,
            result.typed_unparsed,
            len(result.failures),
        )
    return result


__all__ = ["EntityExtractorConfig", "EntityExtractorResult", "run_pass"]
