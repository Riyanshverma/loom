"""Placement of a mined decision (docs/architecture/decision-lineage.md, Versions and
scopes): before the extractor writes a candidate under its own key, it searches the
extractor's decisions of the candidate's scope, asks the model whether the candidate is
one of them stated again, a change to one, or a different decision, and checks the quotes
the model cites against the source. A restatement adds a lineage edge to the decision; a
change adds a version ordered by said time (the current one, or history when it was said
before the current one), or a proposal when a person or a process stands behind the
current one; a different decision is written as the extractor always writes one. A
document that is one source of a decision and now states it otherwise places its change
onto that decision directly, with no search or model call (`place_change`).

Only the extractor's own decisions are targets: another writer's decision gets no edge,
version or proposal, and costs no model call, and neither does one a person marked wrong
(a Contract no source revives). A decision this document already holds an edge on is
skipped too, so a document mined again never restates itself. Every decision is taken on
the target read again under its review lease, which the cascade, a review and a privacy
purge take as well. Until every live server keeps one record per mined decision with its
people fields (`decision_gates.versions_ready`), every candidate is new."""

from __future__ import annotations

import contextlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, Literal

from fastapi import HTTPException

from server.core.ch import decision_reads, own_write_reads
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import NotFoundError, OverloadedError, PreconditionFailedError
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.app.removal_audit import address_sha256
from server.memory.api.models_decision import DecisionRecordInput
from server.memory.app import decision_current, decision_lineage
from server.memory.app import decisions as svc
from server.memory.app.decision_versions_read import TEXT_FIELDS
from server.memory.domain import decision_extract as dx
from server.memory.domain import decision_versions
from server.memory.domain.decision_people import People
from server.memory.domain.decision_scope import Scope, scope_value
from server.memory.domain.decision_statement import memory_value
from server.memory.domain.decision_versions import VersionStamp
from server.memory.domain.lineage import (
    EXTRACTOR_AGENT,
    EXTRACTOR_WRITER,
    SUPPORTING_STATES,
    CheckFlag,
    LineageEdge,
    MemoryKey,
    Quote,
)
from server.memory.domain.quote_turns import said_time
from server.memory.domain.search_types import hit_row_key, names_row
from server.memory.domain.trust import row_content_sha256
from server.memory.store import (
    MemoryRow,
    WriterRecord,
    active_decision_records,
    decision_proposals,
    decision_sources,
    get_by_key,
    live_writer_record,
    memory_rows_by_identity_keys,
)
from server.memory.store.decision_proposals import Proposal
from server.observability.metrics import record_decision_lineage

if TYPE_CHECKING:
    from server.memory.api.models_search import _MemorySearchHit

log = logging.getLogger(__name__)

# not a setting: the extractor's decisions one candidate is compared with
LINEAGE_CANDIDATES: Final = 5

PlacedKind = Literal["restated", "version", "history", "proposal", "deferred"]
# (system prompt, user prompt, the candidate's section) -> the model's reply text, or None
# when the call was lost.
Classify = Callable[[str, str, str], Awaitable[str | None]]
# (the fields of the version an edge supports, its quotes) -> the edge's check flags.
FlagsOf = Callable[[Mapping[str, Any], tuple[Quote, ...]], Awaitable[tuple[CheckFlag, ...]]]


@dataclass(frozen=True, slots=True)
class Placed:
    """What a candidate placed onto a decision became: `restated` (an edge on `key`),
    `version` or `history` (a version of `key`: its new current one, or one said before
    the current one), `proposal` (a change to `key` waiting for a reviewer) or `deferred`
    (left for the source's next mining: the model call was lost or its reply unreadable,
    the target or this document's edge on it moved since it was read, its lease was busy,
    or this document's stored edge on it is one a fresh edge never replaces)."""

    kind: PlacedKind
    key: str = ""
    # Why a `deferred` candidate waits for a mining of the same revision, which may place
    # it: the model's reply could not be read, its target's lease was busy, or the target
    # or this document's edge on it moved since it was read. '' for every other deferral:
    # a lost model call (the caller reports it), a change before the versions gate, and a
    # stored edge a fresh one never replaces, which another mining of the same revision
    # finds again.
    retry: str = ""


_UNREADABLE: Final = "the model's placement reply could not be read"
_BUSY: Final = "its review lease was busy"
_MOVED: Final = "it moved since it was read"
_EDGE_MOVED: Final = "this document's edge on it moved since it was read"


@dataclass(frozen=True, slots=True)
class PlaceContext:
    """The mined source a candidate comes from and how the placement reaches the model."""

    org: str
    scope: Scope
    doc_namespace: str
    source_uri: str
    section: str
    doc_revision: int
    doc_metadata: Mapping[str, Any]
    doc_user_id: str  # the source document's writer
    item_time: datetime | None
    texts: Sequence[str]  # the window the candidate was read from: quotes are found here
    # The keys this document holds an edge on, in any state but deleted, and those its
    # run already handled: never a target.
    cited: Collection[str]
    # The model call that classifies a candidate; None places nothing but a change onto a
    # decision this document is a source of (`place_change`).
    classify: Classify | None
    # The versions gate (`decision_gates.versions_ready`), read once a run: every live
    # server keeps one record per mined decision and serves the email and issue origins.
    widened: bool
    # The check flags of this document's edge, as a mined edge of its origin gets them
    # (a meeting's words to check against the recording); None: the edge carries none.
    check_flags: FlagsOf | None = None


@dataclass(frozen=True, slots=True)
class _Found:
    key: str
    memory_id: str
    # The active record the model judged against; '' for a change placed with no verdict,
    # which takes the current version as it finds it.
    record_id: str
    statement: str
    similarity: float


@dataclass(frozen=True, slots=True)
class _Target:
    """A found decision read again under its lease."""

    row: MemoryRow
    writer: WriterRecord
    record: dict[str, Any]
    record_id: str
    stamp: VersionStamp
    edges: list[LineageEdge]
    frozen: bool

    @property
    def key(self) -> str:
        return self.row.memory_key

    @property
    def memory_key(self) -> MemoryKey:
        return decision_lineage.memory_key_of(self.row)


def _texts(inp: DecisionRecordInput) -> dict[str, Any]:
    """The candidate's text fields, those a stored version reads (`TEXT_FIELDS`)."""
    return {f: getattr(inp, f) for f in TEXT_FIELDS}


@dataclass(slots=True)
class CandidateHits:
    """The decision rows of `namespace` closest by meaning to the candidate `inp`, read
    when first asked for: every writer's (`rows`), enough for `top_k` keys and for the
    placement's, of which the extractor's restatement check takes the frozen ones and the
    placement the extractor's (`extractors`), so a candidate is searched once unless
    other writers' decisions fill that search. `rolling`: the candidate was mined from a
    document that may be a rolling source's copy (`rolling.may_be_rolling`), so the
    search's trace row and query node keep none of its words."""

    org: str
    namespace: str
    inp: DecisionRecordInput
    top_k: int
    rolling: bool
    _hits: list[_MemorySearchHit] | None = field(default=None, init=False, repr=False)
    _own: list[_MemorySearchHit] | None = field(default=None, init=False, repr=False)

    def _fetch(self) -> int:
        from server.memory.app.search.scoring import per_key_fetch

        return per_key_fetch(max(self.top_k, LINEAGE_CANDIDATES))

    async def rows(self) -> list[_MemorySearchHit]:
        """Every writer's hits, most similar first."""
        if self._hits is None:
            self._hits = await _decision_hits(
                self.org,
                self.namespace,
                self.inp,
                agent="*",
                top_k=self._fetch(),
                rolling=self.rolling,
            )
        return self._hits

    async def extractors(self, skip: Collection[str]) -> list[_MemorySearchHit]:
        """The hits that may be the extractor's decisions, outside the keys `skip`, most
        similar first: those of `rows` the search read as the extractor's or read no
        writer of. When `rows` came back full with fewer than `LINEAGE_CANDIDATES` such
        keys, other writers' decisions may have crowded the extractor's out of it, and a
        search of the extractor's rows alone, made once, answers instead."""
        from server.memory.app.search.scoring import per_key_fetch

        rows = await self.rows()
        ours = _extractors(rows, skip)
        if len(rows) < self._fetch() or len({h.memory_key for h in ours}) >= LINEAGE_CANDIDATES:
            return ours
        if self._own is None:
            fetch = per_key_fetch(LINEAGE_CANDIDATES + len(skip))
            self._own = await _decision_hits(
                self.org,
                self.namespace,
                self.inp,
                agent=EXTRACTOR_AGENT,
                top_k=fetch,
                rolling=self.rolling,
            )
        return _extractors(self._own, skip)


def _extractors(hits: Sequence[_MemorySearchHit], skip: Collection[str]) -> list[_MemorySearchHit]:
    """The `hits` outside the keys `skip` that the search read as the extractor's rows, or
    read no writer of (the record read judges those)."""
    out = []
    for h in hits:
        row = hit_row_key(h)
        if h.memory_key not in skip and (
            not names_row(h) or (row.agent, row.user_id, row.session_id) == EXTRACTOR_WRITER
        ):
            out.append(h)
    return out


async def _decision_hits(
    org: str, namespace: str, inp: DecisionRecordInput, *, agent: str, top_k: int, rolling: bool
) -> list[_MemorySearchHit]:
    """Up to `top_k` decision rows of `namespace` closest by meaning to the candidate
    `inp`, most similar first, of `agent` ('*' for every writer's), from `memory.search`
    by cosine alone. A row an instruction file carries counts: the search decides a
    write. `rolling` is `CandidateHits.rolling`."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search import handle_memory_search
    from server.memory.domain.request_repo import without_request_repo

    search = MemorySearchInput(
        org=org,
        namespace=namespace,
        agent=agent,
        query=memory_value(_texts(inp), proposed=inp.stage == "proposed"),
        top_k=top_k,
        memory_type="decision",
        namespace_scope="this",
        auto_touch=False,
        # Cosine alone: a caller compares the similarity to a cosine floor or asks the
        # model next, and the run pays for no rerank or HyDE.
        search_mode="semantic",
        rerank="none",
        hyde=False,
        retrieval_budget="fast",
    )
    # The query is the decision's text: its trace row stores the decision's class, and
    # the text only when the document cannot be a rolling copy.
    search._query_class = inp.source_class or "derived"
    search._query_storable = not rolling
    with without_request_repo():
        res = await handle_memory_search(search)
    return list(res.results)


async def place_candidate(
    ctx: PlaceContext,
    inp: DecisionRecordInput,
    quotes: tuple[Quote, ...],
    people: People | None,
    hits: CandidateHits,
    *,
    names: Sequence[str] = (),
) -> Placed | None:
    """Place the candidate `inp` (its located `quotes`, outcome first, the `people` the
    extractor checked against them and the entity `names` they write) among the
    extractor's decisions of its scope, those of its `hits`; None when it is new: the
    caller writes it under its own key."""
    classify = ctx.classify
    if not ctx.widened or classify is None:
        return None
    found = await _search(ctx, inp, hits)
    if not found:
        return _counted(None)
    verdict = await _classify(ctx, classify, inp, quotes, found)
    if isinstance(verdict, str):
        return _counted(Placed("deferred", retry=verdict))
    if verdict is None:
        return _counted(None)
    kind, hit = verdict
    return _counted(await _place(ctx, hit, kind, inp, quotes, people, names))


async def place_change(
    ctx: PlaceContext,
    row: MemoryRow,
    inp: DecisionRecordInput,
    quotes: tuple[Quote, ...],
    people: People | None,
    *,
    names: Sequence[str] = (),
) -> Placed:
    """Place what this document now states of the decision `row`, of which it is one
    source and no longer states what it stated, as a change to it: a version by said time
    or a proposal, with no search or model call. Before the versions gate holds, it is
    deferred."""
    if not ctx.widened:
        return Placed("deferred", row.memory_key)
    hit = _Found(row.memory_key, str(row.memory_id), "", "", 1.0)
    return _counted(await _place(ctx, hit, "changes", inp, quotes, people, names))


def _counted[P: Placed | None](placed: P) -> P:
    record_decision_lineage("new" if placed is None else placed.kind)
    return placed


async def _place(
    ctx: PlaceContext,
    hit: _Found,
    kind: Literal["same", "changes"],
    inp: DecisionRecordInput,
    quotes: tuple[Quote, ...],
    people: People | None,
    names: Sequence[str],
) -> Placed:
    """The candidate placed onto `hit` under its review lease, as `kind` says: a
    restatement, or a change by said time (`decision_versions.place`), whose version or
    proposal is audited once written, the audit row saying whether this document's edge
    then landed. A busy lease defers it, and so does a stored edge of this document that
    a fresh one never replaces, before anything is written. An edge that did not land
    defers it too: a version or proposal written before it then rests on no edge of this
    document, which the retire step or the next mining settles. A lease lost while its
    writes ran goes up, and so does a version or a proposal the blacklist refuses."""
    from server.memory.app.decision import version_payload
    from server.memory.app.decision_review import review_lease

    said = as_aware_utc(said_time(quotes, ctx.item_time) or utc_now())
    async with contextlib.AsyncExitStack() as stack:
        try:
            await stack.enter_async_context(review_lease(ctx.org, hit.memory_id))
        except OverloadedError:
            return Placed("deferred", hit.key, _BUSY)
        for _attempt in range(2):
            read = await _reread(ctx, hit)
            if read is None:
                return Placed("deferred", hit.key, _MOVED)
            here = decision_lineage.stored_at(read.edges, (ctx.doc_namespace, ctx.source_uri))
            if here is not None and decision_lineage.left_as_stored(here, read.row):
                return Placed("deferred", read.key)
            target = await _prepared(read, ordered=kind == "changes")
            if target is None:
                continue  # one of its edges or its record moved since the read: read it again
            if kind == "same":
                landed = await _add_edge(
                    ctx, target, quotes, said, "restates", target.record_id, target.record
                )
                return _with_edge("restated", target.key, landed=landed)
            where = decision_versions.place(
                target.stamp, VersionStamp("", said, utc_now()), frozen=target.frozen
            )
            payload = version_payload(inp, people, target.record, said_at=said)
            if where == "proposal":
                written = await _propose(ctx, target, payload, said, quotes)
            else:
                written = await _write_version(
                    target, inp, people, said, names, history=where == "history"
                )
            if written is None:
                continue  # a version or a proposal moved since the read: read it again
            landed = await _add_edge(ctx, target, quotes, said, "changes", written, payload)
            await _audited(ctx, target, where, written, edge_landed=landed)
            return _with_edge(where, target.key, landed=landed)
    return Placed("deferred", hit.key, _MOVED)


def _with_edge(kind: PlacedKind, key: str, *, landed: bool) -> Placed:
    """The placement `kind` onto `key` when this document's edge on it landed; else
    deferred for a mining of the same revision."""
    return Placed(kind, key) if landed else Placed("deferred", key, _EDGE_MOVED)


async def _search(ctx: PlaceContext, inp: DecisionRecordInput, hits: CandidateHits) -> list[_Found]:
    """The extractor's decisions of the candidate's scope that may be it, most similar
    first: the row under the candidate's own key, then the `LINEAGE_CANDIDATES` closest
    by meaning among the extractor's `hits`, each at its own row's similarity. A key this
    document holds an edge on is left out, and so is a row a person marked wrong."""
    ns = ctx.scope.store
    own = svc.decision_key(inp.category, inp.scenario)
    similarity = {own: 1.0}
    for h in await hits.extractors(ctx.cited):
        similarity.setdefault(h.memory_key, h.similarity)
    keys = [k for k in similarity if k not in ctx.cited]
    if not keys:
        return []
    ours = {
        r.memory_key: r
        for r in await active_decision_records(ctx.org, ns, keys)
        if r.identity == EXTRACTOR_WRITER
        and scope_value(svc.parse_record_json(r.record_json)) == ctx.scope.value
    }
    picked = [own] if own in ours else []
    picked += [k for k in keys if k != own and k in ours][:LINEAGE_CANDIDATES]
    recs = {k: ours[k] for k in picked}
    rows = await memory_rows_by_identity_keys(
        [(ctx.org, ns, *EXTRACTOR_WRITER, k) for k in recs], sequential=True
    )
    found = [
        _Found(
            k,
            str(row.memory_id),
            str(r.record_id),
            dx.stored_statement(svc.parse_record_json(r.record_json)),
            s,
        )
        for k, s in similarity.items()
        if (r := recs.get(k)) is not None
        and (row := rows.get((ctx.org, ns, *EXTRACTOR_WRITER, k))) is not None
        and row.status != "rejected"
    ]
    return sorted(found, key=lambda f: f.similarity, reverse=True)


async def _classify(
    ctx: PlaceContext,
    classify: Classify,
    inp: DecisionRecordInput,
    quotes: Sequence[Quote],
    found: Sequence[_Found],
) -> tuple[Literal["same", "changes"], _Found] | str | None:
    """The one model call over the found decisions: the most similar one the reply names
    `same` or `changes` with every quote found in the source window, with its verdict;
    None when there is none (the candidate is new). A call that was lost or a reply that
    could not be read leaves the candidate for the next mining, which this answers with
    the deferral's `Placed.retry`: '' for a lost call, which `classify` reports, else why
    the reply could not be read, so a mining of the same revision places it."""
    from server.llm.json_text import strip_code_fence

    # The candidate as a stored decision reads, beside the found decisions' statements.
    user = dx.lineage_prompt(
        dx.stored_statement(_texts(inp)),
        [q.text for q in quotes],
        [(f.key, f.statement) for f in found],
    )
    reply = await classify(dx.LINEAGE_SYSTEM, user, ctx.section)
    if reply is None:
        return ""
    verdicts = dx.parse_lineage(strip_code_fence(reply), [f.key for f in found])
    if verdicts is None:
        return _UNREADABLE
    by_key = {v.key: v for v in verdicts}
    for f in found:
        v = by_key.get(f.key)
        if v is None or v.kind == "different":
            continue
        if all(dx.find_span(q, ctx.texts) for q in v.quotes):
            return v.kind, f
    return None


async def _reread(ctx: PlaceContext, hit: _Found) -> _Target | None:
    """The found decision read again under its lease: its row (the one the search found),
    its active record (the one the model judged, when it judged one), its edges and who
    wrote its current text; None when it is gone, moved to another row or record, no
    longer the extractor's, or marked wrong by a person since the search."""
    ns = ctx.scope.store
    ident = decision_current.extractor_identity(ctx.org, ns)
    with decision_reads(), own_write_reads():
        writer = await live_writer_record(ctx.org, ns, hit.key)
        if writer is None or (writer.agent, writer.user_id, writer.session_id) != EXTRACTOR_WRITER:
            return None
        row = await get_by_key(ident, hit.key, scope=WHOLE_NAMESPACE, fresh=True, strong=True)
        if row is None or str(row.memory_id) != hit.memory_id or row.status == "rejected":
            return None
        rec = next(
            (
                r
                for r in await active_decision_records(ctx.org, ns, [hit.key])
                if r.identity == EXTRACTOR_WRITER
            ),
            None,
        )
        if rec is None or hit.record_id not in ("", str(rec.record_id)):
            return None
        authors = await decision_sources.content_authors(
            ctx.org, ns, [(hit.key, row_content_sha256(row))]
        )
    edges = await decision_current.key_edges(
        ctx.org, decision_lineage.memory_key_of(row), row.memory_id
    )
    edges = [e for e in edges if e.state != "deleted"]
    record = svc.parse_record_json(rec.record_json)
    kept = next((e for e in edges if e.kept_by), None)
    frozen = decision_lineage.decision_frozen_reason(
        row, record, kept, content_author=authors.get(hit.key)
    )
    return _Target(
        row=row,
        writer=writer,
        record=record,
        record_id=str(rec.record_id),
        stamp=decision_versions.stamp_of(rec),
        edges=edges,
        frozen=frozen != "",
    )


async def _prepared(target: _Target, *, ordered: bool) -> _Target | None:
    """The target ready for this document's edge or a new version beside it. Each of its
    edges that names no version is pinned to the current version, which it supports: a
    document that stated the decision then reads as one of several sources, and keeps
    supporting what it stated. For a change (`ordered`), a current version that stores no
    said time (mined before versions were kept) takes the one its author edge holds
    (`decision_current.stamp_said`), so the change is placed on the clock every reader
    orders the versions by. None when an edge or the record moved since the read."""
    org = target.row.org
    todo = [e for e in target.edges if not e.record_ids]
    if todo and await decision_sources.pin_edges(org, todo, target.record_id) != len(todo):
        return None
    if not ordered or target.stamp.said_at is not None:
        return target
    authored = decision_versions.authored_at(target.edges, target.record_id)
    if authored is None:
        return target
    said = await decision_current.stamp_said(
        org, target.row.namespace, target.key, target.record_id, authored
    )
    if said is None:
        return None
    return replace(target, stamp=replace(target.stamp, said_at=said))


async def _write_version(
    target: _Target,
    inp: DecisionRecordInput,
    people: People | None,
    said: datetime,
    names: Sequence[str],
    *,
    history: bool,
) -> str | None:
    """The version written over the target as read, the row of a current one naming the
    candidate's entity `names`; None when a writer outside the lease moved the decision
    since (the caller reads it again once)."""
    from server.memory.app.decision import write_version

    try:
        return await write_version(
            target.row, target.writer, inp, people, said_at=said, history=history, names=names
        )
    except HTTPException as e:
        if e.status_code != 409:
            raise
    except (PreconditionFailedError, NotFoundError):
        pass
    return None


async def _audited(
    ctx: PlaceContext, target: _Target, where: str, record_id: str, *, edge_landed: bool
) -> None:
    """The audit row of a version or a proposal this document placed onto the target, and
    whether this document's edge on it landed. The document is named by its address's
    hash, as `decision.cascade` names one: an audit row outlives the document's erasure."""
    await decision_current.audit_version(
        ctx.org,
        target.row.namespace,
        {
            "memory_key": target.key,
            "action": where,
            "record_id": record_id,
            "base_record_id": target.record_id,
            "doc_namespace": ctx.doc_namespace,
            "address_sha256": address_sha256(ctx.source_uri),
            "edge_landed": edge_landed,
        },
    )


async def _propose(
    ctx: PlaceContext,
    target: _Target,
    payload: dict[str, Any],
    said: datetime,
    quotes: tuple[Quote, ...],
) -> str | None:
    """Store the change, the record `payload`, as a proposal over the target's current
    version: pending when it was said after every pending proposal of the key (ingest
    time breaking a tie), which turn `superseded` first, so the key never holds two; else
    `superseded` at once. Answers its id; None, with nothing stored, when a pending
    proposal moved since its read (the caller reads the target again). A record the
    blacklist refuses raises before anything is written, as its current version would."""
    from server.memory.app.decision import check_version_blacklist

    org = ctx.org
    await check_version_blacklist(org, target.row.namespace, payload)
    pending = await _pending(org, target.memory_key)
    now = utc_now()
    later = [
        p for p in pending if (as_aware_utc(p.said_at), as_aware_utc(p.created_at)) > (said, now)
    ]
    if not later and not await _superseded(org, pending):
        return None
    proposal = Proposal(
        key=target.memory_key,
        proposal_id=str(uuid.uuid4()),
        base_record_id=target.record_id,
        record_json=json.dumps(payload, sort_keys=True, default=str),
        said_at=said,
        doc_namespace=ctx.doc_namespace,
        source_uri=ctx.source_uri,
        doc_user_id=ctx.doc_user_id,
        quotes=quotes,
        state="superseded" if later else "pending",
        decided_by="",
        decided_at=None,
        created_at=now,
        version=0,
    )
    await decision_proposals.insert(org, proposal)
    return proposal.proposal_id


async def _pending(org: str, key: MemoryKey) -> list[Proposal]:
    """The pending proposals of the decision `key`, which a new proposal supersedes or
    joins as superseded, and the decision's delete supersedes."""
    namespace, memory_key = key[0], key[4]
    with decision_reads(), own_write_reads():
        pending = await decision_proposals.pending_of(org, namespace, [memory_key])
    return [p for p in pending.get(memory_key, []) if p.key == key]


async def _superseded(org: str, pending: Sequence[Proposal]) -> bool:
    """Turn each of `pending` `superseded` over its read version; whether every one landed."""
    landed = [await decision_proposals.set_state(org, p, "superseded") for p in pending]
    return all(landed)


async def supersede_pending(org: str, key: MemoryKey) -> None:
    """Turn every pending proposal of the decision `key`, which the caller deleted under
    its review lease, `superseded`: none waits on a decision that is gone. A proposal
    that moved since its read is read again once; one still pending then raises."""
    for _attempt in range(2):
        if await _superseded(org, await _pending(org, key)):
            return
    raise PreconditionFailedError(
        f"a proposal of decision {key[4]!r} changed while it was superseded; mine it again"
    )


async def _add_edge(
    ctx: PlaceContext,
    target: _Target,
    quotes: tuple[Quote, ...],
    said: datetime,
    stance: str,
    record_id: str,
    fields: Mapping[str, Any],
) -> bool:
    """This document's edge on the target, supporting `record_id` (whose record is
    `fields`, which its check flags are found in), then the key's lineage folded to
    `memory_decision_lineage_max_sources` unfolded edges. False, with nothing folded,
    when the edge did not land: this document's stored edge moved since its read (an
    erasure stamp, or another writer's rewrite), so the write missed it or left it as it
    is."""
    from server.settings import settings

    tagged = tuple(replace(q, record_id=record_id) for q in quotes)
    fresh = decision_lineage.fresh_edge(
        ctx.org,
        target.row,
        doc_namespace=ctx.doc_namespace,
        source_uri=ctx.source_uri,
        section=ctx.section,
        doc_revision=ctx.doc_revision,
        doc_metadata=ctx.doc_metadata,
        quotes=tagged,
        check_flags=await ctx.check_flags(fields, tagged) if ctx.check_flags else (),
        widened=ctx.widened,
    )
    edge = replace(
        fresh,
        doc_user_id=ctx.doc_user_id,
        said_at=said,
        speaker=tagged[0].speaker if tagged else "",
        record_ids=(record_id,),
        scope=ctx.scope.value,
        stance=stance,
    )
    # A stored edge of this document (it is a source of the decision and now states it
    # otherwise) is rewritten to support what it states now, its stance with it.
    if await decision_lineage.record_mined(ctx.org, [(target.row, edge)], form="placed"):
        return False
    edges = await decision_current.key_edges(ctx.org, target.memory_key, target.row.memory_id)
    # The write answers only rewrites that missed: read back that the edge at this address
    # is a live one naming the version, not a stored edge the write declined to replace.
    here = decision_lineage.stored_at(edges, edge.address)
    if not (
        here
        and here.state == "live"
        and decision_lineage.replaceable(here)
        and record_id in here.record_ids
    ):
        return False
    cap = settings.memory_decision_lineage_max_sources
    _kept, folding = decision_versions.fold([e for e in edges if e.state in SUPPORTING_STATES], cap)
    if folding:
        await decision_sources.fold_edges(ctx.org, folding)
    return True


__all__ = [
    "CandidateHits",
    "PlaceContext",
    "Placed",
    "place_candidate",
    "place_change",
    "supersede_pending",
]
