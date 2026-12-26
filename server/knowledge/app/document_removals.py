"""Privacy removals of documents (docs/architecture/decision-lineage.md, "Purge"): the
record first, then the tombstone through the document funnel, so the document leaves
every read at once, then the `knowledge_document_purge` worker deletes every version and
copy. A document a legal hold covers gets a `deferred` record and stays.

The other planes reach the records here: the counts of a pending change's candidates,
their cancellation, a document's latest record, the pages a hold release and a settle
walk, and the state changes the purge worker and the release write."""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping, Sequence, Set
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from server.core import ch_params, pg
from server.core.ch import decision_reads
from server.core.datetimes import utc_now
from server.core.errors import HoldsUnreadableError, LegalHoldError
from server.core.logging_config import log_value
from server.core.pg_lease import PublicationPending
from server.core.vectors.index.domain import PURGE_DUE_BY
from server.knowledge.api.models_knowledge import KnowledgeBulkDeleteInput
from server.knowledge.app import document_state, legal_holds, removal_audit, writes
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.app.removal_audit import (
    DEFERRED,
    REMOVED,
    RemovedRow,
    address_sha256,
    audit_removed,
)
from server.knowledge.domain.assigned_source import AssignedSourceRefused, assigned_config
from server.knowledge.domain.corrections import is_uuid
from server.knowledge.domain.legal_holds import HoldsUnreadable, source_names_of
from server.knowledge.domain.mcp_worker_source import WorkerSourceRefused, worker_config
from server.knowledge.domain.recording_copies import summary_address
from server.knowledge.domain.removals import (
    MAX_CANDIDATES,
    NIL_DOC_ID,
    OPEN_STATES,
    PRIVACY_CAUSES,
    PURGE_ACTOR,
    RESTORABLE_CAUSES,
    TRANSITIONS,
    Decided,
    HoldCheck,
    Mechanism,
    Removal,
    deferral_id,
    listing_digest,
    record_doc_id,
    removal_id_for,
    retirement_id,
)
from server.knowledge.domain.sources import KnowledgeSource, home
from server.knowledge.store import document_purge as purge_store
from server.knowledge.store import document_removals as store
from server.knowledge.store import sources as source_store
from server.knowledge.store.document_purge import PurgeResult
from server.memory.domain.lineage import item_time_of, item_type_of
from server.memory.domain.provenance import pipeline_actor
from server.observability import metrics

__all__ = [
    "PRIVACY_CAUSES",
    "Purged",
    "RemoveResult",
    "Removal",
    "cancel_candidates",
    "cancel_candidates_at",
    "count_candidates",
    "decided_for",
    "defer_restorable",
    "deferred_namespaces",
    "deferred_uris",
    "privacy_remove",
    "purge_batch",
    "record_candidates",
    "record_purged",
    "record_retiring",
    "refuse_unpublished",
    "removal_of",
    "removals_where",
    "removed_records_of",
    "set_state",
    "settle_retiring",
    "tombstone_again",
]

log = logging.getLogger(__name__)

MAX_ADDRESSES = 1000  # not a setting: the addresses one removal call takes
TOMBSTONE_PAGE = 500  # not a setting: the addresses one bulk delete names
REVIEW_ROUTE = "internal:privacy-removal"  # the document's owner removes it: never refused
# The states a record settles a removal request in: done, or no longer pending.
_SETTLING_STATES = frozenset({"removed", "purged", "cancelled"})


@dataclass(slots=True)
class RemoveResult:
    removed: list[str] = field(default_factory=list)
    deferred: list[str] = field(default_factory=list)
    # Addresses whose head is no longer the document `expected` named: left alone.
    moved: list[str] = field(default_factory=list)


def _unique(uris: Sequence[str], limit: int, what: str) -> list[str]:
    wanted = list(dict.fromkeys(uris))
    if len(wanted) > limit:
        raise ValueError(f"{what} takes at most {limit} addresses a call")
    return wanted


def _profile_digest(src: KnowledgeSource | None) -> str:
    """The reader profile digest a source's registration pins: a source worker's, else
    an assigned source's, each read from its stored config alone, so a removed or paused
    source still names it; '' for any other source, and for a config that does not
    decode, which is refused elsewhere. Never a request's value."""
    if src is None or src.worker_history is None:
        return ""
    config_json = src.worker_history.config_json
    try:
        return worker_config(config_json).profile_digest
    except WorkerSourceRefused:
        pass
    try:
        return assigned_config(config_json).profile_digest
    except AssignedSourceRefused:
        return ""


def decided_for(
    src: KnowledgeSource | None, mechanism: Mechanism, *, listed: Collection[str] | None = None
) -> Decided:
    """How a removal of `src`'s documents was decided: `mechanism` with the source's
    profile digest, and for a listing given its item ids, the listing's count and digest
    (`listing_digest`). Compute it once per listing, never per page."""
    profile = _profile_digest(src)
    if mechanism == "listing" and listed is not None:
        ids = set(listed)
        return Decided(mechanism, len(ids), listing_digest(ids), profile)
    return Decided(mechanism, profile_digest=profile)


def _names(head: HeadFacts | None, source: KnowledgeSource | None) -> list[str]:
    """Every source a document's head names, or the deleting source's for a head gone."""
    if head is not None:
        return sorted(source_names_of(head.tags))
    return [source.name] if source is not None else []


def _new_row(
    org: str,
    namespace: str,
    uri: str,
    *,
    removal_id: str,
    kind: str,
    cause: str,
    state: str,
    head: HeadFacts | None,
    source_name: str,
    hold_ids: Sequence[int],
    pass_id: str,
    actor: str,
    decided: Decided,
    change_id: str = "",
    rule_id: str = "",
    deletes_at: datetime | None = None,
) -> dict[str, Any]:
    """A record in `state`. `removed_version` is the version of `head` on a record
    written `removed` with a head, the head its removal read, and 0 on every other."""
    now = utc_now()
    metadata = head.metadata if head is not None else {}
    return {
        "org": org,
        "namespace": namespace,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "address_sha256": address_sha256(uri),
        "removal_id": removal_id,
        "source_uri": uri,
        "doc_id": (head.doc_id if head is not None else "") or NIL_DOC_ID,
        "kind": kind,
        "cause": cause,
        "state": state,
        "source_name": source_name,
        "item_type": item_type_of(metadata),
        "item_time": item_time_of(metadata),
        "hold_ids": [int(h) for h in hold_ids],
        "change_id": change_id,
        "rule_id": rule_id,
        "pass_id": pass_id,
        "deletes_at": deletes_at,
        "actor": actor,
        "created_at": now,
        "changed_at": now,
        **decided.columns(),
        "removed_version": head.version if state == "removed" and head is not None else 0,
    }


def _audit_row(row: Mapping[str, Any]) -> RemovedRow:
    return RemovedRow(
        org=str(row["org"]),
        namespace=str(row["namespace"]),
        source_uri=str(row["source_uri"]),
        item_type=str(row["item_type"]),
        item_time=row.get("item_time"),
        cause=str(row["cause"]),
        source_name=str(row["source_name"]),
        mechanism=str(row["mechanism"]),
        listing_count=int(row["listing_count"]),
        listing_digest=str(row["listing_digest"]),
        profile_digest=str(row["profile_digest"]),
    )


def _reusable(prior: Removal | None, head: HeadFacts | None) -> Removal | None:
    """The prior record of the cause a removal writes over: an open one, or a `removed`
    one of the same document (a retry)."""
    if prior is None:
        return None
    if prior.state in OPEN_STATES:
        return prior
    if prior.state == "removed" and head is not None and prior.doc_id == record_doc_id(head.doc_id):
        return prior
    return None


async def refuse_unpublished(
    org: str, namespace: str, wanted: Sequence[str], heads: Mapping[str, HeadFacts]
) -> None:
    """409 while an address of `wanted` has a head, live or deleted, above the row
    `heads` holds of it, or a head and no row there: under the Postgres authority, a
    head ClickHouse does not hold at its version, which the facts read leaves out
    (`HeadUnpublished`), or one a write committed since that read (`HeadMoved`), as
    `writes.head_refusal` tells them apart. The read a list delete refuses by
    (`writes.unpublished_head`), once for each list of addresses a parameter carries;
    none under the ClickHouse authority."""
    for part in ch_params.chunks(wanted):
        read = {u: heads[u].version if u in heads else 0 for u in part}
        if kept := await writes.unpublished_head(org, namespace, read):
            raise await writes.head_refusal(org, namespace, kept)


async def privacy_remove(
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    cause: str,
    source: KnowledgeSource | None,
    pass_id: str,
    actor: str,
    held: HoldCheck,
    decided: Decided,
    rule_id: str = "",
    change_id: str = "",
    expected: Mapping[str, str] | None = None,
) -> RemoveResult:
    """Record first, then tombstone through the document funnel, which takes the
    documents out of every read at once; the purge worker then deletes every version and
    copy. A held document gets a `deferred` record and stays, and so does one whose
    tombstone a hold placed since `held` was read refuses (`_defer_refused`). Writes over
    the open record of the same cause, or a `removed` one of the same document, naming
    `rule_id` when given: the rule that removes it is the one a released deferral asks
    about. A new record names `decided`; one written over keeps how it was decided, and
    takes `decided` only when it names nothing. A record written `removed` holds the
    version of the head this call read at its address (`removed_version`), from the read
    that gave its `doc_id`: 0 with no row left there, and on a record left `deferred`.
    Idempotent per (change or pass, address).
    With `expected` (address -> the doc_id the caller read at its head), an address whose
    head is now another document, or that `expected` does not name, is left alone and
    answered in `moved`: what was written there since is not what the caller decided to
    remove. One it names with no row left is removed as without it. A recording source's
    transcript takes its live summary with it (`_summaries_of`). Writes the
    `knowledge.document.removed` and `.deferred` audit rows. Under the Postgres authority
    the call is refused whole (`HeadUnpublished` or `HeadMoved`, 409) before any record
    while an address of the call, the summary's address of a transcript it was given
    included, has a head above the row the facts read answered, or a head and no row
    there (`refuse_unpublished`). A summary's address with no live copy is asked about
    under the Postgres authority and never removed."""
    if cause not in PRIVACY_CAUSES:
        raise ValueError(f"not a privacy cause: {cause!r}")
    wanted = _unique(uris, MAX_ADDRESSES, "privacy_remove")
    # Summary addresses with no live copy: asked about under the Postgres authority, not removed.
    others: list[str] = []
    if source is not None and source.kind == "recording":
        taken, others = await _summaries_of(org, namespace, source, wanted)
        wanted += taken
    result = RemoveResult()
    if not wanted:
        return result
    # Under the ClickHouse authority no head is asked about, so `others` is not read.
    asked = [*wanted, *others] if pg.enabled() else wanted
    heads = await document_state.head_facts(org, namespace, asked)
    await refuse_unpublished(org, namespace, asked, heads)
    if expected is not None:
        result.moved = [
            u
            for u in wanted
            if u not in expected
            or (
                (h := heads.get(u)) is not None
                and record_doc_id(h.doc_id) != record_doc_id(expected[u])
            )
        ]
        moved = set(result.moved)
        wanted = [u for u in wanted if u not in moved]
        if not wanted:
            return result
    hashes = {uri: address_sha256(uri) for uri in wanted}
    prior = await store.records_of_cause(org, namespace, list(hashes.values()), cause)
    reused = {uri: r for uri in wanted if (r := _reusable(prior.get(hashes[uri]), heads.get(uri)))}
    kept = await store.stored(
        org, namespace, [(r.address_sha256, r.removal_id) for r in reused.values()]
    )
    rows: list[dict[str, Any]] = []
    for uri in wanted:
        head, old = heads.get(uri), reused.get(uri)
        if head is None and old is None:
            continue
        names = _names(head, source) or ([old.source_name] if old and old.source_name else [])
        holds = held.covers(names, uri)
        state = "deferred" if holds else "removed"
        stored_row = kept.get((hashes[uri], old.removal_id)) if old is not None else None
        if stored_row is not None:
            row = store.rewritten(
                stored_row,
                state=state,
                hold_ids=list(holds),
                pass_id=pass_id,
                actor=actor,
                removed_version=head.version if state == "removed" and head is not None else 0,
                **({"doc_id": head.doc_id or NIL_DOC_ID} if head is not None else {}),
                **({"rule_id": rule_id} if rule_id else {}),
                **({} if stored_row["mechanism"] else decided.columns()),
            )
        else:
            row = _new_row(
                org,
                namespace,
                uri,
                removal_id=removal_id_for(change_id or pass_id, uri),
                kind="privacy",
                cause=cause,
                state=state,
                head=head,
                source_name=names[0] if names else "",
                hold_ids=holds,
                pass_id=pass_id,
                actor=actor,
                decided=decided,
                change_id=change_id,
                rule_id=rule_id,
            )
        rows.append(row)
        (result.deferred if holds else result.removed).append(uri)
    await store.insert(rows)
    live = [u for u in result.removed if (h := heads.get(u)) is not None and not h.deleted]
    if refused := await _tombstone(org, namespace, live, actor):
        deferred = await _defer_refused(
            org, namespace, refused, rows, hashes, pass_id=pass_id, actor=actor
        )
        result.removed = [u for u in result.removed if u not in deferred]
        result.deferred += [u for u in refused if u in deferred]
    await audit_removed(
        [_audit_row(r) for r in rows if r["state"] == "removed"],
        event_type=REMOVED,
        pass_id=pass_id,
        actor=actor,
    )
    await audit_removed(
        [_audit_row(r) for r in rows if r["state"] == "deferred"],
        event_type=DEFERRED,
        pass_id=pass_id,
        actor=actor,
    )
    await _after_removals(
        org, namespace, [store.removal(r) for r in rows if r["state"] == "removed"]
    )
    return result


async def _summaries_of(
    org: str, namespace: str, source: KnowledgeSource, uris: Sequence[str]
) -> tuple[list[str], list[str]]:
    """The summary addresses (`recording_copies.summary_address`) of the recording
    transcripts at `uris` that `uris` does not name, in two lists: those that hold a
    live summary copy, which the removal takes, and the others, which it asks about
    under the Postgres authority and leaves. One read of the source's copies, a
    decision statement, since its answer is removed."""
    named = set(uris)
    summaries = {a for u in uris if (a := summary_address(u)) is not None and a not in named}
    if not summaries:
        return [], []
    with decision_reads():
        live = await source_store.copies_at(org, namespace, home(source)[1], sorted(summaries))
    return sorted(live), sorted(summaries.difference(live))


async def _tombstone(org: str, namespace: str, uris: Sequence[str], actor: str) -> list[str]:
    """A tombstone for each address through the document funnel, as `knowledge.bulk_delete`
    writes one, a page at a time. A publication still pending is committed. Answers the
    addresses of the pages a legal hold refused (or holds that could not be read): they
    were not deleted."""
    refused: list[str] = []
    for start in range(0, len(uris), TOMBSTONE_PAGE):
        page = list(uris[start : start + TOMBSTONE_PAGE])
        if not await _deleted(org, namespace, page, actor):
            refused += page
    return refused


async def _deleted(org: str, namespace: str, page: list[str], actor: str) -> bool:
    """One bulk delete of `page`: False when a legal hold refused it, which deletes
    nothing of the page."""
    with pipeline_actor(actor):
        try:
            await writes.handle_knowledge_bulk_delete(
                KnowledgeBulkDeleteInput(org=org, namespace=namespace, source_uris=page),
                review_route=REVIEW_ROUTE,
            )
        except PublicationPending:  # the tombstones are committed; the worker publishes them
            pass
        except (LegalHoldError, HoldsUnreadableError):
            return False
    return True


async def _held_now(org: str, namespace: str, uris: Sequence[str]) -> dict[str, tuple[int, ...]]:
    """The holds covering each of `uris` read fresh; every address with no number when
    the holds cannot be read (the release leg judges it once they read again)."""
    try:
        return await legal_holds.held_documents(org, namespace, uris)
    except HoldsUnreadable:
        return {u: () for u in uris}


async def _defer_refused(
    org: str,
    namespace: str,
    refused: Sequence[str],
    rows: list[dict[str, Any]],
    hashes: Mapping[str, str],
    *,
    pass_id: str,
    actor: str,
) -> set[str]:
    """The records of tombstones a hold placed after the caller's read refused, written
    `deferred` (the row of `rows` rewritten in place, so its audit row reads deferred):
    the held ones with their hold numbers, the others with none once a second delete is
    refused too. Answers the addresses deferred."""
    now = await _held_now(org, namespace, refused)
    if unheld := [u for u in refused if u not in now]:
        now.update({u: () for u in await _tombstone(org, namespace, unheld, actor)})
    by_hash = {hashes[u]: u for u in now}
    deferred = []
    for i, row in enumerate(rows):
        uri = by_hash.get(row["address_sha256"])
        if uri is not None and row["state"] == "removed":
            rows[i] = store.rewritten(
                row,
                state="deferred",
                hold_ids=list(now[uri]),
                pass_id=pass_id,
                actor=actor,
                removed_version=0,
            )
            deferred.append(rows[i])
    await store.insert(deferred)
    return set(now)


async def record_candidates(
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    cause: str,
    source: KnowledgeSource | None,
    change_id: str,
    deletes_at: datetime | None,
    decided: Decided,
    rule_id: str = "",
) -> int:
    """A `candidate` record for each address whose newest record of the cause is not
    open: what a pending change would remove, counted before it applies. A rule change's
    records name its rule, which a released deferral's verdict reads. Answers the records
    written."""
    if cause not in PRIVACY_CAUSES:
        raise ValueError(f"not a privacy cause: {cause!r}")
    wanted = _unique(uris, MAX_CANDIDATES, "record_candidates")
    written = 0
    for start in range(0, len(wanted), MAX_ADDRESSES):
        part = wanted[start : start + MAX_ADDRESSES]
        heads = await document_state.head_facts(org, namespace, part)
        prior = await store.records_of_cause(
            org, namespace, [address_sha256(u) for u in part], cause
        )
        rows = []
        for uri in part:
            old = prior.get(address_sha256(uri))
            if old is not None and old.state in OPEN_STATES:
                continue
            head = heads.get(uri)
            names = _names(head, source)
            rows.append(
                _new_row(
                    org,
                    namespace,
                    uri,
                    removal_id=removal_id_for(change_id, uri),
                    kind="privacy",
                    cause=cause,
                    state="candidate",
                    head=head,
                    source_name=names[0] if names else "",
                    hold_ids=(),
                    pass_id="",
                    actor="",
                    decided=decided,
                    change_id=change_id,
                    rule_id=rule_id,
                    deletes_at=deletes_at,
                )
            )
        await store.insert(rows)
        written += len(rows)
    return written


async def cancel_candidates(org: str, namespace: str, change_id: str) -> int:
    """Every `candidate` of the change written `cancelled`; other states stay. Answers the
    records cancelled."""
    cancelled = 0
    while page := await store.removals_where(
        org, namespace, state="candidate", change_id=change_id, limit=store.WHERE_MAX
    ):
        written = await store.rewrite(
            org, namespace, page, state="cancelled", hold_ids=None, pass_id=None
        )
        cancelled += len(written)
        await _after_removals(
            org, namespace, [r for r in page if (r.address_sha256, r.removal_id) in written]
        )
        if len(page) < store.WHERE_MAX:
            break
    return cancelled


async def cancel_candidates_at(
    org: str, namespace: str, uris: Set[str], *, cause: str, change_id: str
) -> int:
    """The open `candidate` of `cause` under `change_id` at any of `uris` written
    `cancelled`; a record of another change or in another state stays. Pages the change's
    open candidates, which are bounded and usually none, rather than reading every
    address. Answers the records cancelled."""
    cancelled = 0
    after = ("", "")
    while page := await store.removals_where(
        org,
        namespace,
        state="candidate",
        cause=cause,
        change_id=change_id,
        after=after,
        limit=store.WHERE_MAX,
    ):
        at = [r for r in page if r.source_uri in uris]
        cancelled += len(await set_state(org, namespace, at, "cancelled"))
        if len(page) < store.WHERE_MAX:
            break
        after = (page[-1].address_sha256, page[-1].removal_id)
    return cancelled


async def removal_of(org: str, namespace: str, source_uri: str) -> Removal | None:
    """The address's newest privacy record that is not `cancelled`: what a removal
    request waits on, whatever a source's retirement wrote since."""
    found = await store.latest(org, namespace, [address_sha256(source_uri)])
    return found.get(address_sha256(source_uri))


async def removed_records_of(
    org: str, namespace: str, uris: Sequence[str]
) -> dict[str, list[Removal]]:
    """Every `removed` or `purged` record of each address, newest first, keyed by address:
    what `privacy_removal` and `restorable_removal` read."""
    wanted = _unique(uris, MAX_ADDRESSES, "removed_records_of")
    hashes = {address_sha256(u): u for u in wanted}
    found = await store.removed_records(org, namespace, list(hashes))
    return {hashes[h]: records for h, records in found.items() if h in hashes}


async def removals_where(
    org: str,
    namespace: str,
    *,
    state: str,
    kind: str = "",
    cause: str = "",
    change_id: str = "",
    source_name: str = "",
    after: tuple[str, str] = ("", ""),
    limit: int,
) -> list[Removal]:
    """One keyset page of the namespace's records in `state` (`store.removals_where`)."""
    return await store.removals_where(
        org,
        namespace,
        state=state,
        kind=kind,
        cause=cause,
        change_id=change_id,
        source_name=source_name,
        after=after,
        limit=limit,
    )


async def count_candidates(
    org: str, namespace: str, *, cause: str, change_id: str, source_name: str
) -> int:
    """How many open candidates of the source's change and cause the namespace holds
    (`store.count_candidates`)."""
    return await store.count_candidates(
        org, namespace, cause=cause, change_id=change_id, source_name=source_name
    )


async def deferred_uris(org: str, namespace: str, *, source_name: str) -> set[str]:
    """The addresses of the source a legal hold deferred."""
    return await store.deferred_uris(org, namespace, source_name=source_name)


async def deferred_namespaces() -> dict[tuple[str, str], int]:
    """Every namespace holding a deferred record, with its newest version."""
    return await store.deferred_namespaces()


async def set_state(
    org: str,
    namespace: str,
    removals: Sequence[Removal],
    state: str,
    *,
    hold_ids: Sequence[int] = (),
    pass_id: str = "",
) -> list[Removal]:
    """Rewrite each record in `state`, every other column carried: `hold_ids` replaced
    when the state is `deferred` (kept on leaving it), `pass_id` when given. A transition
    `TRANSITIONS` does not allow raises ValueError before anything is written. A record
    whose stored state another writer changed since it was read is left, so the check
    holds for what is written. Answers the records written."""
    for r in removals:
        if state not in TRANSITIONS.get(r.state, frozenset()):
            raise ValueError(f"a {r.state} removal record does not become {state}")
    if not removals:
        return []
    written = await store.rewrite(
        org,
        namespace,
        removals,
        state=state,
        hold_ids=list(hold_ids) if state == "deferred" else None,
        pass_id=pass_id or None,
    )
    changed = [r for r in removals if (r.address_sha256, r.removal_id) in written]
    if state in _SETTLING_STATES:
        await _after_removals(org, namespace, changed)
    return changed


async def _after_removals(org: str, namespace: str, removals: Sequence[Removal]) -> None:
    """The removal requests waiting on these records settle
    (`removal_requests.after_removals`). A failure is logged: the removal stands."""
    if not removals:
        return
    from server.knowledge.app import removal_requests  # in-body: it imports this module

    try:
        await removal_requests.after_removals(org, namespace, removals)
    except Exception as e:  # noqa: BLE001 — a document removal never fails on its report
        log.warning(
            "removal requests on %d records of %s not settled: %s",
            len(removals),
            log_value(namespace),
            type(e).__name__,
        )


async def defer_restorable(
    org: str,
    namespace: str,
    docs: Mapping[str, tuple[int, ...]],
    *,
    cause: str,
    source_name: str,
    pass_id: str,
    actor: str,
    decided: Decided,
    change_id: str = "",
) -> int:
    """A `restorable` record in state `deferred` for each held address and its hold
    numbers: a retirement a legal hold keeps back, one record per address and cause,
    naming how it was decided. Writes the `knowledge.document.deferred` audit rows.
    Answers the records written."""
    if cause not in RESTORABLE_CAUSES:
        raise ValueError(f"not a restorable cause: {cause!r}")
    wanted = _unique(list(docs), MAX_ADDRESSES, "defer_restorable")
    if not wanted:
        return 0
    heads = await document_state.head_facts(org, namespace, wanted)
    rows = [
        _new_row(
            org,
            namespace,
            uri,
            removal_id=deferral_id(cause),
            kind="restorable",
            cause=cause,
            state="deferred",
            head=heads.get(uri),
            source_name=source_name,
            hold_ids=docs[uri],
            pass_id=pass_id,
            actor=actor,
            decided=decided,
            change_id=change_id,
        )
        for uri in wanted
    ]
    await store.insert(rows)
    await audit_removed(
        [_audit_row(r) for r in rows], event_type=DEFERRED, pass_id=pass_id, actor=actor
    )
    return len(rows)


async def record_retiring(
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    cause: str,
    source_name: str,
    pass_id: str,
    actor: str,
    decided: Decided,
) -> list[dict[str, Any]]:
    """A `restorable` record in state `candidate` for each address of one page about to
    be retired, in one insert written before the deletes: a crash between the two leaves
    a candidate, which no reader takes for a removal (`restorable_removal` reads
    `removed` alone). One id per (pass, address), apart from the pass's privacy records
    (`retirement_id`). Answers the rows for `settle_retiring`."""
    if cause not in RESTORABLE_CAUSES:
        raise ValueError(f"not a restorable cause: {cause!r}")
    wanted = _unique(uris, MAX_ADDRESSES, "record_retiring")
    if not wanted:
        return []
    heads = await document_state.head_facts(org, namespace, wanted)
    rows = [
        _new_row(
            org,
            namespace,
            uri,
            removal_id=retirement_id(pass_id, uri),
            kind="restorable",
            cause=cause,
            state="candidate",
            head=heads.get(uri),
            source_name=source_name,
            hold_ids=(),
            pass_id=pass_id,
            actor=actor,
            decided=decided,
        )
        for uri in wanted
    ]
    await store.insert(rows)
    return rows


async def settle_retiring(rows: Sequence[Mapping[str, Any]], retired: Collection[str]) -> None:
    """The records `record_retiring` wrote, in one insert: `removed` for each address in
    `retired`, `cancelled` for the rest (no longer the source's, or kept by a hold)."""
    if not rows:
        return
    await store.insert(
        [
            store.rewritten(r, state="removed" if r["source_uri"] in retired else "cancelled")
            for r in rows
        ]
    )


async def tombstone_again(
    org: str, namespace: str, removals: Sequence[Removal], *, actor: str, pass_id: str
) -> list[str]:
    """The repair of a purge's `unremoved` addresses: a tombstone for each live head that
    still carries the `doc_id` its record removed, as `privacy_remove` writes one, and
    its `knowledge.document.removed` audit row. A head with another `doc_id`, or deleted,
    is left. A page a legal hold refused (one placed since the caller read the holds)
    deleted nothing: its records are written `deferred` with the holds covering each,
    and its addresses are left out of the answer and the audit. Answers the addresses
    tombstoned."""
    wanted = _unique([r.source_uri for r in removals], MAX_ADDRESSES, "tombstone_again")
    heads = await document_state.head_facts(org, namespace, wanted)
    # An address may hold several records (two causes, two doc_ids): the one that
    # removed the live head's doc_id decides and names the audit row.
    removed_by = {(r.source_uri, r.doc_id): r for r in removals}
    live = {
        uri: r
        for uri in wanted
        if (h := heads.get(uri)) is not None
        and not h.deleted
        and (r := removed_by.get((uri, record_doc_id(h.doc_id)))) is not None
    }
    if refused := await _tombstone(org, namespace, list(live), actor):
        now, kept = await _held_now(org, namespace, refused), set(refused)
        by_holds: dict[tuple[int, ...], list[Removal]] = {}
        for r in removals:
            if r.source_uri in kept:
                by_holds.setdefault(now.get(r.source_uri, ()), []).append(r)
        for nos, records in by_holds.items():
            await set_state(org, namespace, records, "deferred", hold_ids=nos, pass_id=pass_id)
        live = {u: r for u, r in live.items() if u not in kept}
    await audit_removed(
        [RemovedRow.of(org, namespace, r) for r in live.values()],
        event_type=REMOVED,
        pass_id=pass_id,
        actor=actor,
    )
    return list(live)


# ============================================================
# Purge of removed records
# ============================================================


def _doc_ids_by_uri(group: Sequence[Removal]) -> dict[str, set[str]]:
    """The doc_ids each address's records removed; '' for a record of a row with none."""
    out: dict[str, set[str]] = {}
    for r in group:
        out.setdefault(r.source_uri, set()).add(r.doc_id)
    return out


def _removed_at(group: Sequence[Removal]) -> dict[str, datetime]:
    """Each address's newest removal time: an ingestion or a draft written since is a new
    write, which the purge leaves."""
    out: dict[str, datetime] = {}
    for r in group:
        at = r.changed_at
        if at is not None and (r.source_uri not in out or at > out[r.source_uri]):
            out[r.source_uri] = at
    return out


def _merged(first: PurgeResult, second: PurgeResult) -> PurgeResult:
    """A batch's purge with its second call for the addresses tombstoned again."""
    return PurgeResult(
        done=first.done + second.done,
        left=[u for u in first.left if u not in first.unremoved] + second.left,
        statements=first.statements + second.statements,
        unremoved=second.unremoved,
    )


def _rows(org: str, namespace: str, group: Sequence[Removal], uris: set[str]) -> list[RemovedRow]:
    seen: set[str] = set()
    rows = []
    for r in group:
        if r.source_uri in uris and r.source_uri not in seen:
            seen.add(r.source_uri)
            rows.append(RemovedRow.of(org, namespace, r))
    return rows


async def _defer_held(
    org: str, namespace: str, group: list[Removal], pass_id: str, deferrals: list[int]
) -> tuple[list[Removal], int]:
    """The records of `group` no active hold covers, and the addresses deferred: a record
    a hold covers (by its address, by the record's source, or by every source tag of its
    head, which is read as a decision statement) is written `deferred` with the holds'
    numbers and its `knowledge.document.deferred` audit row. Each hold's count also goes
    to `deferrals` once its records are written, before the next hold's and the audit
    row. HoldsUnreadable when the holds cannot be read."""
    held = await legal_holds.held_set(org, namespace)
    if held.empty() or not group:
        return group, 0
    with decision_reads():
        facts = await document_state.head_facts(
            org, namespace, sorted({r.source_uri for r in group})
        )
    by_holds: dict[tuple[int, ...], list[Removal]] = {}
    for r in group:
        head = facts.get(r.source_uri)
        names = set(source_names_of(head.tags if head is not None else ()))
        if nos := held.covers(names | ({r.source_name} if r.source_name else set()), r.source_uri):
            by_holds.setdefault(nos, []).append(r)
    if not by_holds:
        return group, 0
    deferred: list[Removal] = []
    covered: set[str] = set()
    for nos, records in by_holds.items():
        deferred += await set_state(
            org, namespace, records, "deferred", hold_ids=nos, pass_id=pass_id
        )
        uris = {r.source_uri for r in records} - covered
        covered |= uris
        deferrals.append(len(uris))
    await removal_audit.audit_removed(
        _rows(org, namespace, deferred, {r.source_uri for r in deferred}),
        event_type=removal_audit.DEFERRED,
        pass_id=pass_id,
        actor=PURGE_ACTOR,
    )
    return [r for r in group if r.source_uri not in covered], len(covered)


@dataclass(frozen=True, slots=True)
class Purged:
    """A batch after its purge (`purge_batch`), its records not yet written (`record_purged`):
    `group`, the records no hold deferred before the purge; `deferred`, the addresses a hold
    deferred, `more` of them between the purge and its repair; `left`, the addresses of a
    batch that raised before its purge ended; `holds_unread`, the namespace's holds could
    not be read, so nothing was purged and every address counts deferred."""

    org: str
    namespace: str
    group: list[Removal] = field(default_factory=list)
    result: PurgeResult = field(default_factory=lambda: PurgeResult([], [], 0))
    deferred: int = 0
    more: int = 0
    left: int = 0
    holds_unread: bool = False


async def purge_batch(
    org: str,
    namespace: str,
    group: list[Removal],
    pass_id: str,
    *,
    due_by: datetime | None = None,
    deferrals: list[int] | None = None,
) -> Purged:
    """One batch of `removed` records of a namespace: defer what a legal hold covers,
    purge, repair what is still live. The vector copies' window closes by `due_by`, or
    when None by the oldest record's removal plus `PURGE_DUE_BY`. A namespace whose holds
    cannot be read purges nothing and counts its addresses deferred. Each count of
    addresses a hold deferred also goes to `deferrals`, for a batch that raises later."""
    if deferrals is None:
        deferrals = []
    try:
        group, deferred = await _defer_held(org, namespace, group, pass_id, deferrals)
    except HoldsUnreadable as e:
        log.warning(
            "document purge: legal holds of %s/%s unread, nothing purged there: %s",
            log_value(org),
            log_value(namespace),
            e,
        )
        return Purged(
            org, namespace, deferred=len({r.source_uri for r in group}), holds_unread=True
        )
    if not group:
        return Purged(org, namespace, deferred=deferred)
    uris = sorted({r.source_uri for r in group})
    removed_ids, removed_at = _doc_ids_by_uri(group), _removed_at(group)
    if due_by is None:
        stamps = [r.changed_at for r in group if r.changed_at is not None]
        due_by = min(stamps) + PURGE_DUE_BY if stamps else None
    result = await purge_store.purge_documents(
        org,
        namespace,
        uris,
        removed_doc_ids=removed_ids,
        removed_at=removed_at,
        vectors="window",
        due_by=due_by,
        sagas=_erasures(group),
    )
    more = 0  # addresses a hold placed since the batch began defers before the repair
    if result.unremoved:
        unremoved = set(result.unremoved)
        again = [r for r in group if r.source_uri in unremoved]
        try:
            again, more = await _defer_held(org, namespace, again, pass_id, deferrals)
        except HoldsUnreadable:
            again = []  # left `removed` for the next walk
        if again and await tombstone_again(
            org, namespace, again, actor=PURGE_ACTOR, pass_id=pass_id
        ):
            second = await purge_store.purge_documents(
                org,
                namespace,
                sorted({r.source_uri for r in again}),
                removed_doc_ids=removed_ids,
                removed_at=removed_at,
                vectors="window",
                due_by=due_by,
                sagas=_erasures(again),
            )
            result = _merged(result, second)
    return Purged(org, namespace, group, result, deferred=deferred + more, more=more)


def _erasures(records: Sequence[Removal]) -> list[str]:
    """The erasures that wrote `records` (cause `erasure`, the erasure's id as `pass_id`):
    their receipts count the keys a purge of the records deletes, whichever pass runs it."""
    return sorted({r.pass_id for r in records if r.cause == "erasure" and is_uuid(r.pass_id)})


async def record_purged(batch: Purged, pass_id: str) -> tuple[int, int, int]:
    """Check a purged batch's residue and write the addresses that read clean `purged`, with
    their audit rows. Answers (purged, left, deferred)."""
    org, namespace, group = batch.org, batch.namespace, batch.group
    removed_ids, removed_at = _doc_ids_by_uri(group), _removed_at(group)
    left = await purge_store.residue_by_uri(
        org, namespace, batch.result.done, removed_doc_ids=removed_ids, removed_at=removed_at
    )
    clean = {u for u in batch.result.done if not any(left.get(u, {}).values())}
    # a record another writer moved since the walk read it (a hold's deferral) is left
    written = await set_state(
        org, namespace, [r for r in group if r.source_uri in clean], "purged", pass_id=pass_id
    )
    purged = {r.source_uri for r in written}
    await removal_audit.audit_removed(
        _rows(org, namespace, group, purged),
        event_type=removal_audit.PURGED,
        pass_id=pass_id,
        actor=PURGE_ACTOR,
    )
    unpurged = len({r.source_uri for r in group}) - len(purged) - batch.more
    metrics.record_document_purge(purged=len(purged), left=unpurged)
    return len(purged), unpurged, batch.deferred


async def record_org(run: Sequence[Purged], pass_id: str) -> list[tuple[int, int, int] | Exception]:
    """Write the records of a run of one org's purged batches: each batch's
    `record_purged` answer, (purged, left, deferred), or the error that left its records
    `removed` for the next pass; a batch that purged nothing answers its addresses left
    and deferred."""
    answers: list[tuple[int, int, int] | Exception] = []
    for b in run:
        if not b.group:
            answers.append((0, b.left, b.deferred))
        else:
            try:
                answers.append(await record_purged(b, pass_id))
            except Exception as e:  # noqa: BLE001 — one batch must not hold back the next one's records
                answers.append(e)
    return answers
