"""Read current evidence for the exact fact revisions served by memory.search."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine, Sequence
from datetime import datetime
from typing import Any

from server.core import label_scope, pg
from server.core.datetimes import naive_utc_now, parse_iso_dt
from server.core.hashing import hash_text
from server.core.naming import is_shadow, target_of
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import row_in_read_scope
from server.memory.api.models_kinds import kind_state
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit

# `read_receipts` as a module, not its names: it imports this package, which may be loading it.
from server.memory.app import names_replaced, read_receipts
from server.memory.app.code_link_reads import guidance_code_states, unlinked
from server.memory.app.decision_trust import (
    TrustFields,
    apply_trust,
    declared_trust_fields,
    facts_of,
    trust_fields,
)
from server.memory.app.event_ref_reads import guidance_event_flags
from server.memory.app.protected_marks import mark_protected
from server.memory.app.search.dispute_mark import (
    MARK_TIMEOUT_S,
    Mark,
    apply_marks,
    read_marks,
)
from server.memory.app.search.pg_validation import doc_key, doc_version
from server.memory.app.search.user_contradicted import (
    apply_user_contradicted,
    read_contradicted,
)
from server.memory.app.serve_line import current_serve_line, mark_hits
from server.memory.app.upstream import RowRef
from server.memory.app.use_guidance import guidance_source_states, procedure_status_for_row
from server.memory.domain import fact_scope, memory_stage, record_kinds
from server.memory.domain.code_change import UNLINKED, worst
from server.memory.domain.event_refs import EventFlag
from server.memory.domain.promotion_source import promotion_keys
from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.domain.search_parsing import _iso_date
from server.memory.domain.search_types import (
    SHARED_AGENT,
    ParkedLabelRow,
    hit_row,
    is_shared_row,
)
from server.memory.domain.temporal_sql import served_statuses
from server.memory.domain.use_guidance import UseGuidance, guidance_for_row
from server.memory.store.reads import guidance_heads, procedure_fields
from server.memory.store.rows import IdentityKey
from server.memory.store.shared import guidance_heads as shared_guidance_heads
from server.observability import degradations

log = logging.getLogger(__name__)


# A parked row the label test reads: a hit, or the stored row itself (`ParkedLabelRow`).
_LabelTested = _MemorySearchHit | ParkedLabelRow


def _fact_row(hit: _LabelTested) -> bool:
    return hit.source in ("fact", "anchor")


def _head_tested(hit: _LabelTested) -> bool:
    """Whether a parked hit's label is tested on its row's current head: a fact or anchor
    row the leg read the identity of, but a promoted copy, whose table holds no label."""
    return _fact_row(hit) and hit._row_identity is not None and not is_shared_row(hit)


def _served_digest(hit: _MemorySearchHit, parked: bool) -> str:
    return hit._guidance_content_sha256 if parked else hit._row_content_sha256


def _digest_diverges(head_digest: str, served_digest: str) -> bool:
    """Whether the head holds a different body than the one this hit served."""
    return is_content_hash(served_digest) and head_digest != served_digest


def _head_holds_hit(head_version: int, hit_version: int, digest: str, served: str) -> bool | None:
    """Whether the head is the revision the hit served: None for another revision, False
    for the same revision holding a replaced body, True for the revision as served."""
    if head_version != hit_version and not (is_content_hash(digest) and digest == served):
        return None
    return not _digest_diverges(digest, served)


def _status_kept(
    status: str, hit: _MemorySearchHit, input: MemorySearchInput, *, parked: bool
) -> bool:
    if parked and hit.status and hit.status == status:
        # Paging retains the original call's explicit diagnostic inclusion.
        return status in served_statuses(
            include_duplicates=True, include_superseded=True, include_proposed=True
        )
    return status in served_statuses(
        include_duplicates=input.include_duplicates,
        include_superseded=input.include_superseded,
        include_proposed=input.include_proposed,
    )


def _current(row: dict[str, Any], now: datetime) -> bool:
    if row.get("tombstoned_at") is not None or row.get("sensitivity") == "high":
        return False
    for field in ("expires_at", "valid_to"):
        if (value := row.get(field)) is not None:
            until = parse_iso_dt(value)
            if until is None or until <= now:
                return False
    return True


def hit_in_read_scope(
    identity: tuple[str, ...] | list[str] | None,
    *,
    allow_unidentified: bool = False,
) -> bool:
    scope = request_scope()
    if not scope.narrowed:
        return True
    if identity is None:
        return allow_unidentified
    if len(identity) != 3:
        return False
    agent, user_id, session_id = identity
    return agent == SHARED_AGENT or row_in_read_scope(scope, user_id, session_id)


async def _read_heads[K](
    query: Coroutine[Any, Any, dict[K, dict[str, Any]]], *, timeout_s: float, parked: bool
) -> dict[K, dict[str, Any]] | None:
    try:
        return await asyncio.wait_for(query, timeout_s)
    except Exception as exc:  # noqa: BLE001 — unavailable evidence confers no approval
        log.debug("Search guidance heads unavailable: %s", type(exc).__name__)
        # a parked hit is served only on its head; a fresh one keeps guidance from its own row
        effect = "parked_hits_dropped" if parked else "guidance_heads_unread"
        degradations.partial("memory.search", effect, exc)
        return None


def _memory_evidence(
    input: MemorySearchInput,
    hits: list[_MemorySearchHit],
    keys: dict[int, IdentityKey],
    rows: dict[IdentityKey, dict[str, Any]] | None,
    *,
    parked: bool,
) -> tuple[set[int], dict[int, dict[str, Any]]]:
    denied: set[int] = set()
    now = naive_utc_now()
    evidence: dict[int, dict[str, Any]] = {}
    if rows is None:
        return denied, evidence
    for i, key in keys.items():
        row = rows.get(key)
        hit = hits[i]
        version = doc_version(hit)
        if (
            row is None
            or not _current(row, now)
            or row.get("redacted_at") is not None
            or not _status_kept(str(row.get("status") or ""), hit, input, parked=parked)
        ):
            denied.add(i)
            continue
        digest = hash_text(row.get("content_sha256"))
        served_digest = _served_digest(hit, parked)
        held = _head_holds_hit(int(row.get("version") or 0), version, digest, served_digest)
        if held is False:
            denied.add(i)
        elif held:
            evidence[i] = dict(row, namespace=key[1], user_id=key[3])
            hit._memory_id = str(row.get("memory_id") or "")
            if (
                not parked
                and hit._row_chunk is None
                and is_content_hash(digest)
                and digest == served_digest
            ):
                hit._guidance_content_sha256 = digest
                hit._guidance_head_version = int(row.get("version") or 0)

    return denied, evidence


def _served_the_head(hit: _MemorySearchHit, row: dict[str, Any]) -> bool:
    served = hit._row_content_sha256
    return is_content_hash(served) and served == hash_text(row.get("content_sha256"))


def _shared_evidence(
    hits: list[_MemorySearchHit],
    keys: dict[int, tuple[str, str]],
    rows: dict[tuple[str, str], dict[str, Any]] | None,
    *,
    parked: bool,
) -> tuple[set[int], dict[int, dict[str, Any]]]:
    denied: set[int] = set()
    evidence: dict[int, dict[str, Any]] = {}
    if rows is None:
        return denied, evidence
    now = naive_utc_now()
    for i, key in keys.items():
        row = rows.get(key)
        if row is None or not _current(row, now) or row.get("superseded_by"):
            denied.add(i)
            continue
        digest = hash_text(row.get("content_sha256"))
        held = _head_holds_hit(
            int(row.get("version") or 0),
            doc_version(hits[i]),
            digest,
            _served_digest(hits[i], parked),
        )
        if held is False:
            denied.add(i)
        elif held:
            # A promoted row has its own lifecycle. The review of the rows it came
            # from does not attest the shared copy and may not be readable here.
            # `loom.shared` holds no label columns and takes no labelled copy
            # (`label_scope.copy_widens`), so a copy's columns are the defaults.
            evidence[i] = {
                "status": "active",
                "source_class": hits[i].source_class,
                "label_set_id": 0,
                "reach_removed": (),
            }
            if (
                not parked
                and hits[i]._row_chunk is None
                and is_content_hash(digest)
                and digest == hits[i]._row_content_sha256
            ):
                # Recorded here so a parked page can tell a replaced body from the one served.
                hits[i]._guidance_content_sha256 = digest
                hits[i]._guidance_head_version = int(row.get("version") or 0)
    return denied, evidence


async def _undecided_copies(
    input: MemorySearchInput,
    copies: dict[int, tuple[str, str]],
    heads: dict[tuple[str, str], dict[str, Any]] | None,
    timeout_s: float,
) -> set[int]:
    """The hits, of the shared copies `copies` (each its namespace and key) whose
    `loom.shared` rows are `heads`, promoted from a memory that is undecided and still holds
    the copied text. `loom.shared` holds no tags, so a copy by itself never reads undecided:
    one whose row or source could not be read, or whose entry names no source
    `promotion_keys` can list, counts as undecided. An entry whose fields hold a `/` can name
    several rows, and each is read. Only a pack's search, which drops them, reads any."""
    if input._serve_line is None:
        return set()
    if heads is None:
        return set(copies)
    sources = {
        i: promotion_keys(entries[:1], input.org, copy[0])
        for i, copy in copies.items()
        if (entries := heads[copy]["promoted_from"])
    }
    read = guidance_heads(sorted({key for keys in sources.values() for key in keys or ()}))
    rows = await _read_heads(read, timeout_s=timeout_s, parked=False)
    if rows is None:
        return set(sources)
    undecided = {
        (key, hash_text(row["content_sha256"]))
        for key, row in rows.items()
        if memory_stage.row_stage(row) == "undecided"
    }
    return {
        i
        for i, keys in sources.items()
        if keys is None
        or any((key, heads[copies[i]]["content_sha256"]) in undecided for key in keys)
    }


async def _evidence_states(
    query: Coroutine[Any, Any, list[str]],
    evidence: dict[int, dict[str, Any]],
    timeout_s: float,
    kind: str,
) -> dict[int, str]:
    try:
        states = await asyncio.wait_for(query, timeout_s)
        return dict(zip(evidence, states, strict=True))
    except Exception as exc:  # noqa: BLE001 — missing evidence is reported as unknown
        degradations.partial("use_guidance", f"{kind}_state_unknown", exc)
        log.debug("Search guidance %s state unavailable: %s", kind, type(exc).__name__)
        return {}


async def _procedure_fields(keys: list[IdentityKey], heads: list[dict[str, Any]]) -> list[str]:
    """The procedure fields of each of `heads`, the heads of `keys`, at the version the head
    read found: '' for a head that moved on since, or that holds no procedure."""
    fields = await procedure_fields(
        {k: int(h["version"]) for k, h in zip(keys, heads, strict=True)}
    )
    return [fields.get(k, "") for k in keys]


async def _no_marks() -> dict[int, Mark]:
    """The marks of a search whose caller marks its hits itself: none."""
    return {}


def attach_stage(hit: _MemorySearchHit, row: dict[str, Any]) -> None:
    """Set the hit's `said_by`, `stage`, `kind_state`, scope (`fact_scope`, `fact_branch`,
    and the tags they were read from, `_scope_tags`) and private mark from the head read
    (`row`), or, when no head was read, from the tags the hit's leg read, and the head's
    writer (`_row_actor`). The type is the head's too: a hit made from a chunk of a long
    value shows the chunk's (`_chunk_typed`). Without a head the pin, the attestation and
    that hit's type are unknown, so an attested or pinned assistant-only row, or a passage
    of one of any type, reads undecided for that read."""
    if "actor" in row:
        hit._row_actor = str(row["actor"] or "")
    tags = row["tags"] if "tags" in row else hit._row_tags
    if tags is None:
        return
    head_type = row.get("memory_type")
    hit.said_by = memory_stage.said_by_of(tags)
    hit.stage = memory_stage.row_stage(
        row | {"tags": tags, "memory_type": head_type or memory_stage.unread_type(hit)}
    )
    hit.kind_state = kind_state(head_type or hit.memory_type, tags)
    hit._scope_tags = tuple(tags)
    hit.fact_scope, hit.fact_branch = fact_scope.wire_of(tags)
    hit.mark_private(tags)


async def flag_replaced(input: MemorySearchInput, hits: list[_MemorySearchHit]) -> None:
    """Set on each served row that names what a replaced or set-aside decision was about its
    newest mark and how many more there are (`names_replaced.marks`). Read after the stage
    and the tags of `attach_stage`; it moves no row and changes no guidance. A pass another
    search merges leaves its rows to that search, and a read for another time marks none."""
    if (
        not input._names_replaced
        or input._merged_into_parent
        or input.as_of is not None
        or input.known_as_of is not None
    ):
        return
    rows = {
        id(h): names_replaced.Noted(
            RowRef(*doc_key(h, input.namespace)),
            h.content_excerpt,
            h.memory_type,
            h._scope_tags or (),
            h.stage,
            dated=bool(_iso_date(h.temporal_anchor)),
        )
        for h in hits
        if _fact_row(h) and h._row_identity is not None and not is_shared_row(h)
    }
    found = await names_replaced.marks(
        input.org, list(rows.values()), scope=request_scope(), op="memory.search", short=True
    )
    for h in hits:
        if (row := rows.get(id(h))) and (marked := found.get(row.ref)):
            h.names_replaced, h.names_replaced_more = list(marked.marks), marked.more


# The trust fields a search hit serves; no quote, so no cited document is read.
_HIT_TRUST = declared_trust_fields(_MemorySearchHit)
# The same with the outcome quote, which reads the quoted documents' facts: search.query's
# memory section serves where a decision's quote was said.
_QUOTED_HIT_TRUST = _HIT_TRUST | {"quote"}


def hit_trust_row(hit: _MemorySearchHit, namespace: str, index: int) -> dict[str, Any] | None:
    """The row `trust_fields` reads for a decision hit: its identity, key, citation and its
    head's memory id (`hit:<index>` when no head was read); None for a hit that is no
    decision or whose identity was not read. Read as context.pack reads a hit: an
    attribute a hit lacks is unread."""
    if hit.memory_type != "decision" or getattr(hit, "_row_identity", None) is None:
        return None
    ns, agent, user_id, session_id, key = doc_key(hit, namespace)
    return {
        "memory_id": getattr(hit, "_memory_id", "") or f"hit:{index}",
        "namespace": ns,
        "agent": agent,
        "user_id": user_id,
        "session_id": session_id,
        "memory_key": key,
        "memory_type": "decision",
        "source_resource_id": getattr(hit, "source_resource_id", ""),
    }


async def _hit_trust(
    input: MemorySearchInput,
    hits: list[_MemorySearchHit],
    denied: set[int],
    timeout_s: float,
    *,
    parked: bool,
) -> dict[int, TrustFields]:
    """hit index -> the trust fields of each decision hit served, under `timeout_s`. Under
    the input's `_serve_quotes` each one's quote too, with the facts of the documents they
    quote, kept on the hit (`_quote`): search.query's memory section serves where the
    quote was said from it. A parked page reads no quote: its hits' `memory.get` does."""
    rows = {
        i: row
        for i, hit in enumerate(hits)
        if i not in denied and (row := hit_trust_row(hit, input.namespace, i))
    }
    quotes = input._serve_quotes and not parked
    trust = await trust_fields(
        input.org,
        list(rows.values()),
        with_links=quotes,
        want=_QUOTED_HIT_TRUST if quotes else _HIT_TRUST,
        timeout_s=timeout_s,
    )
    by_hit = {i: trust[mid] for i, r in rows.items() if (mid := str(r["memory_id"])) in trust}
    if quotes:
        for i, t in by_hit.items():
            hits[i]._quote = t
    return by_hit


def _relink_parked(hit: _MemorySearchHit, use: UseGuidance) -> None:
    """Set a parked hit's link state from the guidance just read: it can change while the
    served memory revision stays the same."""
    hit.code_state = worst([use.freshness.code])
    # the commit the first page cached may not be the one that state rests on now
    hit.code_changed_since = ""
    hit.code_moved = []
    if unlinked(hit):  # no link state, which the rewrite left blank
        hit.code_state = UNLINKED


async def _head_evidence(
    input: MemorySearchInput,
    hits: list[_MemorySearchHit],
    keys: dict[int, IdentityKey],
    shared_keys: dict[int, tuple[str, str]],
    *,
    label_keys: dict[int, IdentityKey],
    timeout_s: float,
    parked: bool,
) -> tuple[set[int], dict[int, dict[str, Any]], dict[tuple[str, str], dict[str, Any]] | None]:
    """The indexes of the hits their heads deny, hit index -> the evidence of each hit its
    head holds, and the `loom.shared` heads of `shared_keys` (None when unread). On a
    parked page the heads of `label_keys` are read in the same statement, and every hit is
    tested against the reading caller's label condition (`_label_denied`)."""
    rows: dict[IdentityKey, dict[str, Any]] | None = None
    shared: dict[tuple[str, str], dict[str, Any]] | None = None
    if keys or shared_keys or label_keys:
        rows, shared = await asyncio.gather(
            _read_heads(
                guidance_heads(list(set(keys.values()) | set(label_keys.values()))),
                timeout_s=timeout_s,
                parked=parked,
            ),
            _read_heads(
                shared_guidance_heads(input.org, list(set(shared_keys.values()))),
                timeout_s=timeout_s,
                parked=parked,
            ),
        )
    denied_memory, evidence = _memory_evidence(input, hits, keys, rows, parked=parked)
    denied_shared, shared_evidence = _shared_evidence(hits, shared_keys, shared, parked=parked)
    denied = denied_memory | denied_shared
    if parked:
        denied |= await _label_denied(input, hits, label_keys, rows)
    evidence.update(shared_evidence)
    return denied, evidence, shared


async def label_withheld(
    input: MemorySearchInput, hits: Sequence[_LabelTested], *, timeout_s: float = MARK_TIMEOUT_S
) -> set[int]:
    """The indexes of parked `hits` the reading caller's label condition leaves out
    (`_label_denied`). A parked page counts them with the rows it withholds, not with the
    stale ones, and tests its stored rows as `search_pages.label_row` reads them. The head
    of a fact or anchor row is read only where the condition reads a label column of it:
    a row of a target the condition leaves no row of out passes, and a row of a shadow
    the caller reads no label set of fails, whatever its head holds."""
    stored = [hit_row(hit, input.namespace)[0] for hit in hits]
    if not any(
        _head_tested(hit) or hit._row_label is not None or is_shadow(ns)
        for hit, ns in zip(hits, stored, strict=True)
    ):
        return set()
    held = await label_scope.scope(input.org, sorted({target_of(ns) for ns in stored}))
    keys = {
        i: (input.org, *doc_key(hit, input.namespace))
        for i, hit in enumerate(hits)
        if _head_tested(hit)
        and (
            bool(held.shadows.get(stored[i])) or stored[i] in held.capped
            if is_shadow(stored[i])
            else held.leaves_out(stored[i])
        )
    }
    rows: dict[IdentityKey, dict[str, Any]] | None = {}
    if keys:
        rows = await _read_heads(
            guidance_heads(list(set(keys.values()))), timeout_s=timeout_s, parked=True
        )
    return await _label_denied(input, hits, keys, rows)


async def _label_denied(
    input: MemorySearchInput,
    hits: Sequence[_LabelTested],
    keys: dict[int, IdentityKey],
    rows: dict[IdentityKey, dict[str, Any]] | None,
) -> set[int]:
    """The indexes of parked `hits` the reading caller's label condition leaves out
    (`label_scope.admits`). A parked page is served to whoever sends its handle, so the
    scope that ranked its rows is not the one that reads them. A hit of `keys` (a fact or
    anchor row, `_head_tested`) is tested on its row's current head in `rows` (None when
    the read failed); any other hit on the label columns its leg read (`_row_label`: a
    chunk, a record, an observation). A hit stored in a derived shadow that neither can
    test is left out: one whose head is gone or was not read, and one whose leg read no
    label columns. A hit of a target that neither tests passes."""
    stored = [hit_row(hit, input.namespace)[0] for hit in hits]
    tested = [i for i, hit in enumerate(hits) if i in keys or hit._row_label is not None]
    if not tested and not any(is_shadow(ns) for ns in stored):
        return set()
    held = await label_scope.scope(input.org, sorted({target_of(ns) for ns in stored}))
    denied = set()
    for i, hit in enumerate(hits):
        columns: dict[str, Any] | None = None
        if i in keys:
            row = None if rows is None else rows.get(keys[i])
            columns = None if row is None else dict(row, namespace=stored[i])
        elif (label := hit._row_label) is not None:
            columns = {
                "namespace": stored[i],
                "label_set_id": label[0],
                "reach_removed": list(label[1]),
                "input_namespaces": list(label[2]),
            }
        if columns is None:
            if is_shadow(stored[i]):
                denied.add(i)
        elif not label_scope.admits(columns, held):
            denied.add(i)
    return denied


def _dispute_marks(
    input: MemorySearchInput,
    hits: list[_MemorySearchHit],
    usable: dict[int, dict[str, Any]],
    *,
    timeout_s: float,
    reviewed_only: bool,
) -> Coroutine[Any, Any, dict[int, Mark]]:
    """The read, not yet awaited, of each definition hit's dispute mark by hit index; one
    that reads no marks when the input does not ask for them."""
    # The version of the head that holds the body each hit served: what a definition's
    # dispute mark compares with the claim it read.
    served_versions = {i: int(row["version"]) for i, row in usable.items() if "version" in row}
    return (
        read_marks(input, hits, served_versions, timeout_s=timeout_s, reviewed_only=reviewed_only)
        if input._dispute_mark
        else _no_marks()
    )


async def _guidance_states(
    input: MemorySearchInput,
    hits: list[_MemorySearchHit],
    keys: dict[int, IdentityKey],
    usable: dict[int, dict[str, Any]],
    marking: Coroutine[Any, Any, dict[int, Mark]],
    *,
    timeout_s: float,
) -> tuple[dict[int, str], dict[int, str], dict[int, EventFlag | None], dict[int, Mark]]:
    """hit index -> the code state, the source state and the event flag of each `usable`
    hit, and the dispute marks `marking` reads. Off Postgres, the row in `usable` of each
    procedural hit in `keys` gets its `procedure_fields`; a shared copy's row gets none."""
    if usable:
        eligible = list(usable.values())
        # A procedural hit's fields are read apart from its head, which leaves out the
        # stored body they come from; the heads Postgres serves carry them.
        procedural = (
            {}
            if pg.enabled()
            else {
                i: row
                for i, row in usable.items()
                if i in keys and hits[i].memory_type == "procedural"
            }
        )
        # The event read bounds and catches itself: it never fails the others.
        code_states, source_states, flags, marks, fields = await asyncio.gather(
            _evidence_states(guidance_code_states(input.org, eligible), usable, timeout_s, "code"),
            _evidence_states(
                guidance_source_states(input.org, eligible), usable, timeout_s, "source"
            ),
            guidance_event_flags(input.org, eligible, timeout_s=timeout_s),
            marking,
            _evidence_states(
                _procedure_fields([keys[i] for i in procedural], list(procedural.values())),
                procedural,
                timeout_s,
                "procedure",
            ),
        )
        event_flags = dict(zip(usable, flags, strict=True))
        for i, row in procedural.items():
            row["procedure_fields"] = fields.get(i, "")
        return code_states, source_states, event_flags, marks
    # A governed definition has no head read here and may be the only hit to mark.
    return {}, {}, {}, await marking


async def attach_search_guidance(
    input: MemorySearchInput,
    hits: list[_MemorySearchHit],
    *,
    parked: bool = False,
    timeout_s: float = MARK_TIMEOUT_S,
    snapshot_only: bool = False,
    same_parked_scope: bool = False,
    reviewed_only: bool = False,
) -> list[_MemorySearchHit]:
    """Project authorization-scoped evidence for the served window.

    Parked fact bodies are retained only when the current head still serves that revision.
    The caller has already checked namespace membership and governed definitions.
    `reviewed_only` is set for a parked page of a search that kept reviewed rows only:
    its dispute marks carry no unreviewed claim's body (`read_marks`).
    """
    denied = {
        i
        for i, hit in enumerate(hits)
        if (parked or hit._row_identity is not None)
        and not hit_in_read_scope(
            hit._row_identity, allow_unidentified=same_parked_scope and not _fact_row(hit)
        )
    }
    keys: dict[int, IdentityKey] = {
        i: (input.org, *doc_key(hit, input.namespace))
        for i, hit in enumerate(hits)
        if _fact_row(hit)
        and not is_shared_row(hit)
        and hit._row_identity is not None
        and doc_version(hit) > 0
        and i not in denied
    }
    shared_keys = {
        i: (hit.namespace or input.namespace, hit.memory_key)
        for i, hit in enumerate(hits)
        if _fact_row(hit) and is_shared_row(hit) and not hit.governed and doc_version(hit) > 0
    }
    # A parked row was admitted for the caller whose search ranked it: on its page each
    # row is tested against the label condition of the caller who reads it, a fact or
    # anchor row on its head.
    label_keys: dict[int, IdentityKey] = {
        i: (input.org, *doc_key(hit, input.namespace))
        for i, hit in enumerate(hits)
        if parked and _head_tested(hit) and i not in denied
    }
    denied_heads, evidence, shared = await _head_evidence(
        input,
        hits,
        keys,
        shared_keys,
        label_keys=label_keys,
        timeout_s=timeout_s,
        parked=parked,
    )
    denied |= denied_heads
    authorized = evidence.keys()
    if snapshot_only:
        return [hit for i, hit in enumerate(hits) if i not in denied]
    copies = {i: key for i, key in shared_keys.items() if i not in denied}
    undecided_copies = await _undecided_copies(input, copies, shared, timeout_s)
    usable = {
        i: row
        for i, row in evidence.items()
        if not hits[i]._chunk_typed
        and hits[i]._row_chunk is None
        and (not parked or hits[i]._guidance_content_sha256)
        # Review is the head's: it applies only to the body this hit served.
        and (parked or _served_the_head(hits[i], row))
    }
    marking = _dispute_marks(input, hits, usable, timeout_s=timeout_s, reviewed_only=reviewed_only)
    # Never raises: an early exit leaves no failure unread.
    contradicted = asyncio.create_task(read_contradicted(input, timeout_s))
    trusting = asyncio.create_task(_hit_trust(input, hits, denied, timeout_s, parked=parked))
    # Whichever version a hit served: the protection holds the memory.
    protecting = asyncio.create_task(
        mark_protected(
            input.org,
            [(hits[i], row) for i, row in evidence.items() if i in keys],
            timeout_s=timeout_s,
        )
    )
    code_states, source_states, event_flags, marks = await _guidance_states(
        input, hits, keys, usable, marking, timeout_s=timeout_s
    )
    trust, _ = await asyncio.gather(trusting, protecting)
    kept = []
    for i, hit in enumerate(hits):
        if i in denied or (parked and _fact_row(hit) and not hit.governed and i not in authorized):
            continue
        if _fact_row(hit):
            hit_trust = trust.get(i)
            apply_trust(hit, hit_trust)
            row = usable.get(i, {"status": hit.status, "source_class": hit.source_class})
            # The stage is the row's, whatever passage of it the hit shows.
            attach_stage(hit, evidence.get(i, row))
            if i in undecided_copies:
                hit.stage = "undecided"
            hit.event = event_flags.get(i)
            hit.use_guidance = guidance_for_row(
                row,
                code_state=code_states.get(i, "unknown"),
                source_state=source_states.get(i, "unknown"),
                procedure_status=procedure_status_for_row(row | {"memory_type": hit.memory_type}),
                stage=hit.stage,
                event_state="closed" if hit.event else "not_applicable",
                upstream_state=hit._upstream_flag,
                pursuit=record_kinds.pursuit(hit.kind_state),
                discussion=facts_of(hit_trust),
            )
            if parked:
                _relink_parked(hit, hit.use_guidance)
            if i in authorized:
                # The hash the head confirms, for the version the hit's receipt names
                # (`hit_item`): not every leg notes its own. A shared copy's evidence holds
                # no hash, and the default label columns (`_shared_evidence`).
                head = evidence[i]
                read_receipts.note_memory(
                    *hit_row(hit, input.namespace),
                    version=hit._row_version or hit.version,
                    sha256=hash_text(head.get("content_sha256")) or hit._guidance_content_sha256,
                    label_set_id=head.get("label_set_id"),
                    reach_removed=head.get("reach_removed"),
                    by_version=True,
                )
        kept.append(hit)
    apply_marks(hits, marks)
    apply_user_contradicted(kept, await contradicted, input.namespace)
    mark_hits(input.org, kept, await current_serve_line(input.org, input.namespace))
    return kept
