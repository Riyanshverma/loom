"""knowledge.search over one namespace or the caller's namespaces, the addressed one
and the private ones first: in hybrid mode the vector, BM25 and exact-key legs fused
by weighted reciprocal rank, each under the request's filters, under `literal: "auto"`
the literal leg, whose matches rank first, and under `rewrite: "on"` the rewrite leg.
The hits fused are then ranked by the request's preferences (`prefer`).
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import heapq
import logging
import time
from collections.abc import Collection
from contextlib import contextmanager, nullcontext, suppress
from typing import TYPE_CHECKING, Any, NamedTuple

from server.auth import fanout, reach, sharing
from server.auth.context import current_auth
from server.auth.fanout import AudienceCut, Split
from server.core import cut_deadline, ifc, leg_work, request_work, scan_slots
from server.core.background import gather_or_cancel
from server.core.cursor_envelope import filters_digest
from server.core.datetimes import utc_now
from server.core.diagnostics import private_work
from server.core.errors import ValidationError
from server.core.evidence import hit_ref, ordered_matches
from server.core.read_envelope import (
    Applied,
    Coverage,
    LegCoverage,
    RerankLeg,
    TrimmedReason,
    audience_marked,
    current_budget,
    fanout_leg,
    present_coverage,
    rerank_leg,
)
from server.core.vectors.index import domain as vi
from server.core.vectors.private_first import search_private_first
from server.embedding import get_embedder
from server.embedding.bound import bounded_embed
from server.embedding.documents import fit_inputs
from server.identity.app import namespace_visibility
from server.identity.app.namespace_lifecycle import reach_of
from server.knowledge.api.models_docset import LiteralOutcome
from server.knowledge.api.models_knowledge import (
    KNOWLEDGE_HIT_FIELDS,
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
    VectorIndexSkip,
    _SearchHit,
)
from server.knowledge.api.models_live_search import (
    KnowledgeLiveHit,
    KnowledgeLiveResults,
    LiveSourceOutcome,
    LiveSourceRef,
)
from server.knowledge.app import (
    coverage_tally,
    discussion_hits,
    document_rules,
    facet_reads,
    field_masking,
    hit_copies,
    hit_documents,
    hit_evidence,
    hit_marks,
    hit_priors,
    item_labels,
    lexical_leg,
    lifecycle,
    link_filters,
    links_expand,
    links_read,
    live_search,
    permission_recheck,
    rewrite_leg,
    source_filter,
    source_publication,
    vector_index_read,
)
from server.knowledge.app import gaps as gaps_app
from server.knowledge.app.coverage_sources import Sources, SourcesUnread, beside
from server.knowledge.app.link_filters import LinkFilterTerms
from server.knowledge.app.marks_read import Key
from server.knowledge.app.readable import readable_namespaces, readable_subset
from server.knowledge.app.source_access import (
    ReadPlan,
    audience_mirrors_unasked,
    note_audience_mirrors,
)
from server.knowledge.app.source_corpus import LostCorpus
from server.knowledge.app.source_filter import SourceSelection
from server.knowledge.app.source_search_proofs import SearchProofs
from server.knowledge.domain import exact_keys, mark_notes, search_cursor
from server.knowledge.domain import lifecycle as lifecycle_domain
from server.knowledge.domain.chunking import embedding_text
from server.knowledge.domain.date_range import created_kinds, date_filters, date_range
from server.knowledge.domain.docset import DocSetFilter, FacetPredicate
from server.knowledge.domain.document_review import ReviewRules
from server.knowledge.domain.documents import check_search_limits
from server.knowledge.domain.hit_folding import CopyKey, Document
from server.knowledge.domain.search_cursor import PageEdge, Position
from server.knowledge.domain.search_match import check_every_token, joined_tokens
from server.knowledge.domain.search_order import (
    UNSCORED_SOURCE,
    RecentClamp,
    check_recent,
    clamp_recent,
    copy_position,
    listing_filters,
    newest_first,
    recent_words,
    relevance_key,
)
from server.knowledge.store.documents import PageDocument
from server.llm import endpoint_posture
from server.memory.app.log_once import LogOnce
from server.memory.app.read_receipts import note_document
from server.memory.domain.use_guidance import document_guidance
from server.observability import degradations, metrics
from server.operations import read_projection
from server.settings import local_rerank_alias, settings

log = logging.getLogger(__name__)

# The edge of a page whose every read reached its end: no document follows it.
_READ_TO_THE_END = PageEdge()

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Callable,
        Collection,
        Coroutine,
        Iterable,
        Iterator,
        Mapping,
        Sequence,
    )

    from server.embedding import Embedder
    from server.knowledge.api.models_facets import FacetCondition
    from server.knowledge.app.search import ChunkHit, HybridSearchQuery
    from server.knowledge.app.search_legs import Fusion, LegPools
    from server.knowledge.app.source_ranking import RankedHit
    from server.knowledge.app.source_search_passes import SearchPasses

# A hit this close (cosine similarity) answers the query: as a first-pass hit it ends a
# private-first search before its public pass, and it ranks ahead of noise sections.
PRIVATE_HIT_THRESHOLD = 0.30

# A rejected deployment default is logged once per value, not once per search.
_BAD_DEFAULT_LOGGED = LogOnce()
# A reranker head past the index path is logged once per value of the setting.
_WIDE_HEAD_LOGGED = LogOnce()
# not a setting: the least time a search.query section must have left to call its
# reranker; with no more, the call would only hold the section until its cut. A page of
# mirrored copies adds the proof checks it takes after the call (`_SearchRenderer._ranked`).
_RERANK_RESERVE_S = 0.05


class _Head(NamedTuple):
    """What the reads of a ranking's head found (`_SearchRenderer._head`)."""

    # The document rows read, by stored address; None when none was read.
    found: dict[Key, PageDocument] | None
    # The archives and grades the page serves.
    lifecycles: lifecycle_domain.LifecycleMap | None
    # Each replaced document's replacer among the head's, as served.
    replaced: dict[Document, Document]
    # The stored documents a live document replaces.
    superseded: frozenset[Document]


class RerankStep(NamedTuple):
    """What the reranker did to a page's hits (`_rerank`)."""

    # The hits, their head in the reranker's order when it was applied.
    hits: list[_SearchHit]
    # The hits the reranker ordered, each with the score it gave; none when it was skipped.
    reranked: list[_SearchHit]
    # The reranker's leg of the coverage.
    leg: RerankLeg
    # Whether the reranker received a call (`RerankOutcome.called`), one the section's cut
    # stopped included.
    called: bool


@dataclasses.dataclass(frozen=True)
class _SearchRenderer:
    input: KnowledgeSearchInput
    embedder: Embedder
    query_vec: list[float]
    endpoint: str
    pool: int
    skipped: list[str]
    marked: bool
    document_fields: bool
    # Where the ordinary pass of a search ordered by date stopped: the edge of a render
    # that is given none, as the fallback without the mirrored copies is.
    ordinary_edge: PageEdge = _READ_TO_THE_END
    # What ranked the search's vector legs, as the passes behind every render recorded it.
    vector: vector_index_read.Report = dataclasses.field(default_factory=vector_index_read.Report)
    # The pages the search's lexical legs returned, recorded the same way.
    lexical: lexical_leg.Report = dataclasses.field(default_factory=lexical_leg.Report)
    # The namespaces of the search: `rows` lists each one it read, hits or none.
    namespaces: Sequence[str] = ()
    # Whether a render that answers nothing records a miss (`_missed`).
    gaps: bool = True
    # The literal leg's terms the search ran (`literal_terms_for`); () for none.
    literals: tuple[str, ...] = ()
    # What a search ordered by date served otherwise than sent; None for any other.
    clamp: RecentClamp | None = None
    # The rewrite leg as the search resolved it (`rewrite_leg.resolve`).
    rewrite: rewrite_leg.Rewrite = rewrite_leg.NOT_ASKED
    # The preferences the search serves; () for none.
    preferred: Sequence[str] = ()
    # The weights and k the search's legs fused by, which `prefer` `recent` weighs by too.
    fusion: Fusion = dataclasses.field(kw_only=True)

    async def render(
        self,
        rows: list[tuple[str, list[ChunkHit]]],
        dropped: int,
        proofs: SearchProofs | None = None,
        edge: PageEdge | None = None,
    ) -> KnowledgeSearchOutput:
        """`edge` is where the reads behind `rows` stopped, for a search ordered by date;
        None for the ordinary pass's own."""
        with private_work() if self.marked else nullcontext():
            return await self._render(rows, dropped, proofs, edge or self.ordinary_edge)

    async def _render(
        self,
        rows: list[tuple[str, list[ChunkHit]]],
        dropped: int,
        proofs: SearchProofs | None,
        edge: PageEdge,
    ) -> KnowledgeSearchOutput:
        literal = self.input.contains is not None
        if self.input.order == "recent":
            all_hits = _newest_first([_as_search_hits([group], literal=literal) for group in rows])
        else:
            all_hits = _as_search_hits(rows, literal=literal)
            all_hits.sort(key=relevance_key, reverse=True)
        option = self.input.lifecycle
        reach = reach_of(self.input.org)
        # Another option reads the archives of every hit before ranking them; the default
        # reads the page's beside its other reads.
        lmap = (
            None if option == "include" else await lifecycle.read(self.input.org, all_hits, reach)
        )
        head = await self._head(all_hits, lmap)
        if prefer := self.preferred:
            # Before the reranker, which orders the head they leave.
            hit_priors.apply_priors(
                all_hits,
                prefer,
                lifecycles=head.lifecycles,
                superseded=head.superseded,
                weights=self.fusion.weights,
                k=self.fusion.k,
                half_life_days=settings.search_prior_recent_half_life_days,
                max_boost=settings.search_prior_max_boost,
                now=utc_now(),
            )
        all_hits, leg, archived, applied = await self._ranked(all_hits, lmap, proofs)
        reranked_by = leg.endpoint if leg and leg.state == "applied" else ""
        if self.input.collapse_sections:
            all_hits = _collapse_by_section(all_hits)
        ordered = literal_first(noise_last(all_hits))
        seen = hit_copies.seen_copies(self.input, ordered)
        page, cut, position, no_created_at = self._served_page(
            ordered, edge, head.replaced, head.lifecycles, seen
        )

        async def dress(hits: list[_SearchHit], recheck: int = 0) -> list[_SearchHit]:
            # The copies a page ordered by date serves again are narrowed and dressed as
            # the page is.
            if self.input.narrow_spans and hits:
                await _narrow_spans(self.embedder, self.query_vec, hits, proofs=proofs)
            return await dressed_hits(
                self.input,
                hits,
                documents=self.document_fields,
                lmap=head.lifecycles,
                read_lifecycles=option == "include" and head.lifecycles is lmap,
                proofs=proofs,
                keep_order=self.input.order != "relevance",
                filled=head.found,
                recheck=recheck,
            )

        rechecked = top = await dress(page, recheck=self.input.recheck_permissions)
        denied: set[Key] = set()
        if self.input.order == "recent" and self.input.recheck_permissions:
            # Read once, for the copies served again and the cursor alike.
            gone, denied = permission_recheck.left_out(page, rechecked, current_auth())
            top = await _with_readable_copies(self.input, cut, gone, denied, rechecked, dress)
        missed = _missed(
            self.input, top, skipped=bool(self.skipped), dropped=bool(dropped or archived)
        )
        if self.gaps and missed:
            gaps_app.record_miss(
                op="knowledge.search",
                org=self.input.org,
                namespace=self.input.namespace,
                query=self.input.query,
            )
        # Last before the answer is built: no record taken from it holds a hidden value.
        await field_masking.mask_search_hits(self.input.org, top)
        output = KnowledgeSearchOutput(
            results=top,
            code_note=mark_notes.once_per_reply(top),
            embedding_model=self.embedder.model_name,
            namespaces_skipped=self.skipped,
            reranked_by=reranked_by,
            stale_dropped=dropped,
            vector_methods=self.vector.vector_methods(),
            vector_index_skipped=[
                VectorIndexSkip(namespace=namespace, reason=reason)
                for namespace, reason in self.vector.vector_index_skipped()
            ],
            lexical_methods=self.lexical.lexical_methods(),
            tie_shortlisted_legs=self.lexical.tie_shortlisted_legs(),
            applied=[
                *(self.clamp.applied if self.clamp is not None else ()),
                *applied,
                *_literal_applied(self.input),
                *self.vector.applied(),
                *hit_priors.unapplied(self.input, self.preferred, documents=self.document_fields),
                *rewrite_leg.applied(self.rewrite, dropped=self.lexical.rewrite_dropped),
            ],
            dedupe_collapsed=hit_copies.folds(top),
        )
        output._vector = self.vector.vector_legs()
        output._lexical = self.lexical.lexical_path()
        output._tier = self.vector.tier()
        output._literal = self._literal_outcome()
        reached = {ns for ns, _ in rows}
        output._unreached = tuple(ns for ns in self.namespaces if ns not in reached)
        output._archived_trimmed = archived
        output._no_created_at = no_created_at
        output._rerank = self.clamp.rerank if self.clamp is not None else leg
        if self.input.order == "recent":
            # Set, null included, only by a search ordered by date: the answer of a
            # ranked search, which is not paged, carries no such key.
            output.next_cursor = _next_cursor(self.input, cut, denied, position)
        output._query_vec, output._missed = self.query_vec, missed
        output._seen_copies = seen
        if self.input.recheck_permissions:
            output._coverage_notes.add(
                permission_recheck.page_notes(self.input.recheck_permissions, top, current_auth())
            )
        return output

    def _served_page(
        self,
        ordered: list[_SearchHit],
        edge: PageEdge,
        replaced: Mapping[Document, Document],
        lifecycles: lifecycle_domain.LifecycleMap | None,
        seen: frozenset[CopyKey],
    ) -> tuple[list[_SearchHit], list[_SearchHit], Position | None, int]:
        """The page of `ordered` served, the hits it was cut to before their copies fold
        (in relevance order, the page itself), the position a search ordered by date
        continues from (`_page`) and the documents with no creation time it left out for
        good (`_uncreated_skipped`). In relevance order the copies fold, the seen hits drop and
        the documents collapse over the whole head before the cut, so the page still
        fills (`hit_copies.serve`), and the passages bots or agents wrote are ordered
        (`machine_order`) before the documents with no creation time are taken off, so
        each of those is counted against the order served. In an order by date the seen
        hits, and with `dedupe` the copies of those among `ordered` (`seen`), drop before
        the cut and the copies fold within the page: a copy past its cursor is served on
        the next page, never folded into this one and served again there."""
        input = self.input
        creation_filter, recent = by_creation(input), input.order == "recent"
        if not recent:
            ordered = hit_copies.serve(
                input,
                ordered,
                seen=seen,
                replaced=replaced,
                lifecycles=lifecycles,
                # A document with no creation time is left out below: it is no one's copy.
                takes_part=(lambda hit: hit.created_at is not None) if creation_filter else None,
            )
            ordered = machine_order(ordered, input.machine_authored)
        elif input.exclude:
            ordered = hit_copies.drop_seen(ordered, input.exclude, seen)
        uncreated: list[tuple[int, _SearchHit]] = []
        if creation_filter:
            ordered, uncreated = _created_only(ordered)
        cut, position = _page(input, ordered, edge)
        no_created_at = _uncreated_skipped(input, uncreated, cut, len(ordered), position)
        top = hit_copies.serve_page(input, cut) if recent else cut
        return top, cut, position, no_created_at

    async def _head(
        self, hits: list[_SearchHit], lmap: lifecycle_domain.LifecycleMap | None
    ) -> _Head:
        """The reads of the ranking's head that the page takes before it is cut, at once:
        its documents, filled into `hits` (`hit_documents.fill`, which takes off a copy
        past the withhold bound), for a creation-date filter, for the links, dates and
        grades `dedupe` compares and for the dates and grades `prefer` ranks by; in
        relevance order, for `dedupe`, and `prefer` `current` or `authoritative`, also the
        archives and grades of its namespaces when the ranking read none (`lmap` None
        under `include`); and one read of the replaces links naming its documents, for
        `dedupe` in relevance order the replacers among them and for `prefer` `current`
        the documents a live document replaces. An order by date compares neither: its
        fold keeps the first copy."""
        input = self.input
        dedupe = input.dedupe and self.document_fields
        prefer = set(self.preferred)
        if not dedupe and not prefer and not by_creation(input):
            return _Head(None, lmap, {}, frozenset())
        ranked = dedupe and input.order != "recent"
        graded = ranked or bool(prefer & {"current", "authoritative"})
        # The reads below take the head as it is before `fill` takes a copy off it.
        head = list(hits)

        async def archives() -> lifecycle_domain.LifecycleMap | None:
            if not graded or lmap is not None or input.lifecycle != "include":
                return lmap
            return await lifecycle.read(input.org, head, reach_of(input.org))

        async def replaces() -> tuple[dict[Document, Document], frozenset[Document]]:
            current = "current" in prefer
            stored = list(dict.fromkeys(hit_documents.stored_at(h) for h in head))
            # A fold takes two of the head's documents; `current` reads one's links too.
            if not (current or (ranked and len(stored) > 1)):
                return {}, frozenset()
            edges = await links_read.replaces_naming(input.org, stored)
            replaced = hit_copies.replaced_among_hits(head, edges) if ranked else {}
            if not current:
                return replaced, frozenset()
            return replaced, await links_read.superseded(input.org, edges)

        found, lifecycles, (replaced, superseded) = await asyncio.gather(
            hit_documents.fill(input.org, hits), archives(), replaces()
        )
        # A replacer `fill` took off is no hit: it replaces nothing among them.
        held = {(h.namespace, h.source_uri) for h in hits}
        kept = {old: new for old, new in replaced.items() if new in held}
        return _Head(found, lifecycles, kept, superseded)

    def _literal_outcome(self) -> LiteralOutcome | None:
        """What the search's literal passes did (`KnowledgeSearchOutput._literal`)."""
        if self.input.contains is not None:
            return "filter"
        if not self.literals:
            return None
        return "dropped" if self.lexical.literal_dropped else "ran"

    async def _ranked(
        self,
        all_hits: list[_SearchHit],
        lmap: lifecycle_domain.LifecycleMap | None,
        proofs: SearchProofs | None,
    ) -> tuple[list[_SearchHit], RerankLeg | None, int, list[Applied]]:
        """`all_hits` in their served order under the request's `lifecycle` option and
        the reranker, each saying what ranked it (`hit_evidence.label_ranking`); with the
        reranker's leg (None with no reranker), how many archived hits were left out and
        the option's `applied` entries. `lmap` is None for `include` and for a read that
        failed, which serves the option as `include`."""
        option = self.input.lifecycle
        applied = [lifecycle_domain.unread(option)] if option != "include" and lmap is None else []
        archived = 0
        if option == "exclude_archived" and lmap is not None:
            # before the rerank: a hit left out is no reranker's input
            all_hits, archived, applied = lifecycle_domain.apply(
                all_hits, option, functools.partial(lifecycle.archive_for, lmap=lmap)
            )
        reserve_s = _RERANK_RESERVE_S
        if proofs is not None:
            began = time.monotonic()
            await proofs.check()
            # A rerank call the section's cut stops leaves the page two more proof checks,
            # each reading what this one read: after the call, and once its documents are
            # read (`dressed_hits`).
            reserve_s += 2 * (time.monotonic() - began)
        leg: RerankLeg | None = None
        reranked: list[_SearchHit] = []
        if self.endpoint:
            step = await _rerank(
                self.endpoint,
                self.input.query,
                all_hits,
                self.pool,
                org=self.input.org,
                reserve_s=reserve_s,
            )
            all_hits, reranked, leg = step.hits, step.reranked, step.leg
            if proofs is not None and step.called:
                await proofs.check()
        if self.input.order != "recent":
            hit_evidence.label_ranking(all_hits, self.endpoint, reranked)
        if option == "down_rank" and lmap is not None:
            # after the rerank: no reranker lifts an archived hit again
            all_hits, _, applied = lifecycle_domain.apply(
                all_hits,
                option,
                functools.partial(lifecycle.archive_for, lmap=lmap),
                ranked=self.input.order != "recent",
                reranked=bool(reranked),
            )
        return all_hits, leg, archived, applied


async def dressed_hits(
    input: KnowledgeSearchInput,
    top: list[_SearchHit],
    *,
    documents: bool,
    lmap: lifecycle_domain.LifecycleMap | None,
    read_lifecycles: bool,
    proofs: SearchProofs | None,
    keep_order: bool,
    filled: dict[Key, PageDocument] | None = None,
    recheck: int = 0,
) -> list[_SearchHit]:
    """The hits of a page as a search serves them. With `documents`, each gets its
    document's fields, its code marks and their note, its lifecycle and its evidence,
    from reads of its stored address: the lifecycles `lmap` a ranking already read (None
    when that read failed), or with `read_lifecycles` those read here beside the others,
    and the document rows `filled` a ranking already read and filled them from (None to
    read them here), then the snippet `snippet_chars` asks; without `documents`, its use
    guidance alone. With `keep_order` every hit keeps its place; without, a hit an open
    mark ranks lower moves below its fresh peers, as in a relevance order. `proofs`, the
    publication check of a page of mirrored copies, is rechecked once the reads end.
    `recheck` (`recheck_permissions`) then rechecks the caller's access to the first that
    many per-item hits of the page in served order live (`permission_recheck.recheck_page`),
    so a render a stale proof discards asks no source. With `documents` and `fields`
    naming `facets`, each hit also gets its item's facet values (`fill_hit_facets`), and
    with `documents` each served hit its information-flow label (`item_labels`)."""
    found: dict[Key, PageDocument] = {}
    marked: hit_marks.ServedPage | None = None
    rules: dict[str, ReviewRules] | None = None
    if documents:
        # Before the reads: a cut hit's discussion describes the part a snippet serves.
        hit_evidence.place_snippets(
            top,
            chars=input.snippet_chars,
            contains=input.contains,
            whole=input.contains_whole,
            terms=query_words(input),
        )
        # The reads go to the stored addresses: a hit `fill` drops is not applied. Facets
        # are read only when `fields` names them.
        page = asyncio.gather(
            _documented(input, top) if filled is None else _discussed(input, top, filled),
            hit_marks.read(input.org, top, op="knowledge.search"),
            hit_marks.reader_rules(input.org, top, op="knowledge.search"),
            facet_reads.fill_hit_facets(input.org, top if "facets" in (input.fields or ()) else []),
        )
        if read_lifecycles:
            # The page's archives, read beside its other reads.
            (found, marked, rules, _), lmap = await asyncio.gather(
                page, lifecycle.read(input.org, top, reach_of(input.org))
            )
        else:
            found, marked, rules, _ = await page
    elif recheck:
        found = await permission_recheck.rows_to_recheck(
            input.org, top, n=recheck, auth=current_auth()
        )
    if proofs is not None:
        await proofs.check()
    if marked is not None:
        # `apply` moves a lowered hit in relevance order alone.
        order = "recent" if keep_order else "relevance"
        # Over MCP a copied repository path is named by its field, which the reply fences.
        fenced = current_budget().fences_copied_text
        top = hit_marks.apply(top, found, marked, order=order, rules=rules, fenced=fenced)
    else:
        for hit in top:
            # Publication checks establish access to this revision, independent of
            # factual review.
            hit.use_guidance = document_guidance(hit.source_class, hit._source_state)
    if recheck:
        # On the page in its served order: the hits rechecked are the first it serves.
        top = await permission_recheck.recheck_page(
            input.org,
            top,
            found,
            n=recheck,
            auth=current_auth(),
            deadline=permission_recheck.deadline(),
        )
    if marked is not None:
        hit_marks.note_lowered(top)
    if documents:
        if lmap is not None:
            lifecycle.label(top, lmap)
        hit_evidence.fill(top, found, lmap)
        hit_evidence.snip(top)
        await item_labels.label_hits(input.org, top)
    return top


def knowledge_leg(
    lexical: str | None,
    unread: Sequence[str],
    *,
    sources_unread: bool,
    hits: int | None = None,
    tier: str | None = None,
) -> LegCoverage:
    """The documents leg of an answer, once its every read ended: partly searched when
    the namespace limit left the readable `unread` names out (`fanout_limit`, which
    names them), when its keyword ranking read a sample (`lexical` is `capped`:
    `lexical_capped`) or when its source states could not be read (`sources_unread`),
    the first that holds; else searched. It names how the keyword ranking scored
    (`lexical`, of the searches merged into the answer the one that read least:
    `lexical_leg.first_path`) and whether its vector reads were warm or cold (`tier`,
    `leg_work.colder` of those searches); its caller names what the literal passes
    did once the answer is final (`literal_coverage`)."""
    leg = fanout_leg("knowledge", unread, hits=hits)
    if leg.state == "searched" and lexical == "capped":
        leg = LegCoverage(leg="knowledge", state="partial", reason="lexical_capped", hits=hits)
    elif leg.state == "searched" and sources_unread:
        leg = LegCoverage(leg="knowledge", state="partial", reason="sources_unread", hits=hits)
    leg.lexical = lexical
    leg.tier = tier
    return leg


def literal_coverage(outcome: LiteralOutcome | None, first_matched_by: Sequence[str]) -> str | None:
    """The documents leg's `literal`, from what the passes did and how the first hit
    served matched: `filter` (every hit holds the request's `contains`), `first` (the
    passes ran and a literal match leads), `none` (they ran and none leads), `dropped`
    (they failed); None when no literal applied."""
    if outcome != "ran":
        return outcome
    return "first" if "literal" in first_matched_by else "none"


def literal_terms_for(input: KnowledgeSearchInput) -> tuple[str, ...]:
    """The literal leg's terms for `input`: the query's identifiers (`literal_terms`)
    under `literal: "auto"` in a hybrid search ranked by relevance; () in one mode, by
    date, and with `contains`, which every hit already holds."""
    if input.literal != "auto" or input.contains is not None:
        return ()
    if input.search_mode != "hybrid" or input.order != "relevance":
        return ()
    from server.knowledge.app.literal_terms import literal_terms

    return literal_terms(input.query)


def _literal_applied(input: KnowledgeSearchInput) -> list[Applied]:
    """`literal: "auto"` served as `off` where no literal leg runs: one mode alone, or an
    order by date."""
    if input.literal == "auto" and (input.search_mode != "hybrid" or input.order != "relevance"):
        return [Applied(field="literal", requested="auto", served="off")]
    return []


def literal_first(hits: list[_SearchHit]) -> list[_SearchHit]:
    """`hits` with the literal matches first, each group in its order, so a reranker or
    the noise filter moves none below another hit; as given when none or every hit is
    one (`_literal_split`)."""
    pinned, rest = _literal_split(hits)
    return pinned + rest if pinned else hits


def _literal_split(hits: list[_SearchHit]) -> tuple[list[_SearchHit], list[_SearchHit]]:
    """The literal matches of `hits` and the other hits, each in its order; no match and
    `hits` when none or every hit is one, so that none leads another."""
    pinned = [h for h in hits if "literal" in h.matched_by]
    if not pinned or len(pinned) == len(hits):
        return [], hits
    return pinned, [h for h in hits if "literal" not in h.matched_by]


def _covered(
    input: KnowledgeSearchInput,
    output: KnowledgeSearchOutput,
    expanded: LegCoverage | None,
) -> Coverage:
    """The coverage (`input.coverage`) of a knowledge.search answer, read once its every
    read ended: its documents leg (`knowledge_leg`) with how its vector leg ranked each
    namespace (`vector_index_read.Report.vector_legs`) and the leg of its hits' linked
    items when it has one (`links_expand`), the facet counts' leg when they left readable
    items out or could not be read, the sources of the namespaces it read, the copies its
    reads left out for their state and the chunks they left out for the audience
    (`coverage_tally`), the namespaces the request withheld for their default label,
    counted apart from any copy (`reach.withheld_counts`), and the notes its producers
    added to the output, naming only the hits it serves. The documents leg reads partly
    searched for the audience only when part of what the audience cost it went uncounted:
    its reads count every namespace the audience cut from its scope, and the mirrored
    copies it cost them, which no count covers, mark the tally (`note_audience_mirrors`)."""
    leg = knowledge_leg(
        output._lexical,
        output.namespaces_skipped,
        # A mirror check the facet counts lost drops the hits' mirrored copies too.
        sources_unread=output._sources_unread or output._facet_mirrors_unread,
        hits=len(output.results),
        tier=output._tier,
    )
    leg.literal = literal_coverage(
        output._literal, output.results[0].matched_by if output.results else ()
    )
    leg.rerank = output._rerank
    leg.vector = output._vector or None
    live = output.live.results if output.live is not None else []
    counts: tuple[tuple[TrimmedReason, int], ...] = (
        ("archived", output._archived_trimmed),
        ("no_created_at", output._no_created_at),
    )
    trimmed = {reason: n for reason, n in counts if n}
    legs = [audience_marked(leg, coverage_tally.audience_uncounted())]
    if expanded is not None:
        legs.append(expanded)
    if output._facet_leg is not None:
        legs.append(output._facet_leg)
    coverage = present_coverage(
        legs,
        sources=output._sources,
        withheld=coverage_tally.withheld() | reach.withheld_counts(),
        trimmed=trimmed or None,
        empty=not output.results and not live,
        view=input.coverage,
        notes=permission_recheck.served_notes(
            output._coverage_notes, [hit.ref for hit in output.results]
        ),
        narrowed=reach.narrowed(),
    )
    if output.facet_counts is not None:
        coverage.facet_counts_scope = "filters"
    return coverage


def _sourced(output: KnowledgeSearchOutput, sources: Sources | None) -> KnowledgeSearchOutput:
    """`output` holding the coverage sources read beside its search (`_covered`)."""
    if isinstance(sources, SourcesUnread):
        output._sources, output._sources_unread = [], True
    elif sources is not None:
        output._sources, output._sources_unread = list(sources), False
    return output


async def _documented(
    input: KnowledgeSearchInput, hits: list[_SearchHit]
) -> dict[Key, PageDocument]:
    """`hit_documents.fill`, then the `discussion` of each hit of a meeting or chat, from
    the kind `fill` read: the rows read, by stored address."""
    return await _discussed(input, hits, await hit_documents.fill(input.org, hits))


async def _discussed(
    input: KnowledgeSearchInput, hits: list[_SearchHit], found: dict[Key, PageDocument]
) -> dict[Key, PageDocument]:
    """The `discussion` of each of `hits` of a meeting or chat, from the kind
    `hit_documents.fill` read into `found`, the rows it read by stored address; `found`."""
    await discussion_hits.attach_discussion(
        input.org, hits, include_turns=input.include_turns, narrow=input.narrow_spans
    )
    return found


@dataclasses.dataclass
class CheckedSearch:
    output: KnowledgeSearchOutput
    proofs: SearchProofs | None
    _renderer: _SearchRenderer
    _ordinary: list[tuple[str, list[ChunkHit]]]
    _ordinary_dropped: int
    lost: bool = False
    ordinary_rerank_possible: bool = False
    # The coverage sources of the namespaces searched, when the caller read them beside
    # the search (`checked_knowledge_search`).
    sources: Sources | None = None
    # What the request's facet counts answered, which a render without the mirrored
    # hits keeps only while they hold no mirrored copy (`Counted.without_mirrors`), and
    # the request's resolved facet conditions.
    counted: facet_reads.Counted = facet_reads.Counted()
    facets: facet_reads.FacetAsk = facet_reads.FacetAsk()
    # The served render's notes; the ordinary fallback swaps in its own.
    held: degradations.Held = dataclasses.field(default_factory=lambda: degradations.hold([]))
    # The rewrite leg as the search resolved it, which a wider page reuses
    # (`SearchRequest.rewrite`).
    rewrite: rewrite_leg.Rewrite = rewrite_leg.NOT_ASKED
    _noted: list[degradations.Entry] = dataclasses.field(init=False)
    _failed: bool = dataclasses.field(default=False, init=False)
    _checking: asyncio.Lock = dataclasses.field(
        default_factory=asyncio.Lock, init=False, repr=False
    )

    def __post_init__(self) -> None:
        self._noted = list(self.held.entries)

    @property
    def marked(self) -> bool:
        return self._renderer.marked

    @property
    def metadata_uses_mirrors(self) -> bool:
        """Private routing can change retained metadata after all its hits are displaced."""
        return self.proofs is not None and (
            bool(self.output.reranked_by)
            or self.ordinary_rerank_possible
            or self.output.stale_dropped != self._ordinary_dropped
        )

    async def _fallback(self) -> KnowledgeSearchOutput:
        if self._failed:
            raise LostCorpus()
        if self.proofs is not None:
            source_publication.discard(self.proofs)
            self.proofs, self.lost = None, True
            try:
                self.output, self._noted = await _attempt(
                    self._renderer.render(self._ordinary, self._ordinary_dropped)
                )
                self.counted = self.counted.without_mirrors()
                _set_counts(self.output, self.counted, self.facets)
            except BaseException:
                self._failed = True
                self.discard()  # nothing of it is served; the caller names the failure
                raise
        return self._served()

    def _served(self) -> KnowledgeSearchOutput:
        # the served render's notes, in place of a discarded render's
        self.held.swap(self._noted)
        return self.output

    def discard(self) -> None:
        """Take the served render's notes back: the caller serves nothing of this search
        until it reads it again."""
        self.held.swap([])

    async def ordinary(self) -> KnowledgeSearchOutput:
        async with self._checking:
            with private_work() if self.marked else nullcontext():
                return await self._fallback()

    async def current(self) -> KnowledgeSearchOutput:
        """Return the renewed reply, rebuilding one ordinary fallback after access loss."""
        async with self._checking:
            with private_work() if self.marked else nullcontext():
                if self._failed:
                    raise LostCorpus()
                if self.proofs is not None:
                    try:
                        await self.proofs.check()
                    except LostCorpus:
                        return await self._fallback()
                return self._served()


def _selects_nothing(sources: SourceSelection | None, namespaces: Sequence[str]) -> bool:
    """Whether the source filter's selection `sources` leaves no document to read in
    `namespaces`: no source selected, or none in a namespace the search reads."""
    return sources is not None and not (sources.homes and namespaces)


@dataclasses.dataclass(frozen=True)
class SearchRequest:
    input: KnowledgeSearchInput
    namespaces: tuple[str, ...]
    skipped: tuple[str, ...]
    # Whether each hit gets its document's title, link and date and its `synced_from`
    # (`hit_documents`). A caller that serves no hit turns it off: the search then
    # reads no document.
    document_fields: bool = True
    # The position the request's `cursor` names; None for a first page.
    after: Position | None = None
    # Whether a search that answers nothing records a miss. Off for a pass the search
    # runs for itself, such as the glossary's, and for a search whose caller judges the
    # miss on its own answer (`KnowledgeSearchOutput.missed`).
    gaps: bool = True
    # The query's vector, when the request reuses one instead of embedding its own: its
    # search's, for a pass, or the one a search shares with the repository search joined
    # to it (`repo_docs.run_repo_search`).
    query_vec: tuple[float, ...] = ()
    # The rewrite leg resolved before the search runs, so it asks no model: an earlier
    # page's (`CheckedSearch.rewrite`), which a wider page reuses, or the one a search
    # shares with the repository search joined to it (`repo_docs.run_repo_search`); None
    # resolves it.
    rewrite: rewrite_leg.Rewrite | None = None
    # The sources `sources` and `kinds` select; None when the request sends neither.
    sources: SourceSelection | None = None
    # What a search ordered by date serves otherwise than sent; None for any other.
    clamp: RecentClamp | None = None
    # The caller's namespaces of the search's scope that the request's audience cut: an
    # answer that counts reads them in its ranked statements to count their chunks, and
    # serves none (`HybridSearchQuery.audience_withheld`).
    audience_cut: AudienceCut = AudienceCut()
    # The request's facet conditions, which every leg filters by, and the fields its
    # counts read (`facet_reads.resolve`).
    facets: facet_reads.FacetAsk = facet_reads.FacetAsk()

    def selects_nothing(self) -> bool:
        """Whether the source filter leaves no document to read (`_selects_nothing`)."""
        return _selects_nothing(self.sources, self.namespaces)

    def kind_keys(self) -> tuple[str, ...]:
        """The keys `<kind>:<term>` of the source filter's key kinds and the query's terms
        (`kind_keys_of`), one of which every leg keeps a chunk by; () without a key
        kind."""
        return kind_keys_of(self.input.query, self.sources)

    def docset(self) -> DocSetFilter:
        """The document-set filter every leg of the search reads: the request's literal
        filter and its facet conditions (`docset_of`)."""
        return docset_of(self.input, self.facets.filters)


async def handle_knowledge_search(input: KnowledgeSearchInput) -> KnowledgeSearchOutput:
    # Before any read; the transport projects the hits once their receipts are committed.
    read_projection.resolve_names(KNOWLEDGE_HIT_FIELDS, input.fields)
    if input.include_hidden:  # before any read
        document_rules.require_person("include_hidden")
    check_search_limits(
        top_k=input.top_k, sources=input.sources, kinds=input.kinds, exclude=input.exclude
    )
    # Under the Postgres authority every ClickHouse read below counts on one of the org's
    # scan slots, as a memory search's do.
    with scan_slots.counting(input.org):
        if input.page.strip():
            return await _parked_page(input)
        output = await _knowledge_search(input)
    # Once per answer, from the hits it serves: a search can render more than once.
    hit_copies.record_folds(output.results)
    return output


async def _parked_page(input: KnowledgeSearchInput) -> KnowledgeSearchOutput:
    """The page `input.page` names of the hits a reply budget cut from an earlier search:
    each read again by its key under the caller's current access, in parked order, those
    that fail counted `changed_since_page`. No search runs. A handle that is unknown,
    expired, of another op or parked for another principal answers no hits with
    `page_expired`."""
    # Imported here: `parked` reads documents through `parked_reads`, which imports this
    # module.
    from server.knowledge.app import parked_reads
    from server.memory.app.loom_search import parked

    found = await parked.read_page("knowledge.search", input.org, input.namespace, input.page)
    answer = await parked.serve_page(op="knowledge.search", found=found)
    if answer is None:
        return KnowledgeSearchOutput(
            results=[],
            embedding_model=get_embedder().model_name,
            coverage=parked.expired_coverage("knowledge", view=input.coverage),
            abstain_code="page_expired",
        )
    hits = answer.hits("knowledge")
    coverage = parked.page_coverage(answer, view=input.coverage)
    metrics.record_coverage("knowledge.search", coverage)
    output = KnowledgeSearchOutput(
        results=hits,
        code_note=parked_reads.served_note(hits),
        embedding_model=get_embedder().model_name,
        coverage=coverage,
        applied=answer.applied,
        dedupe_collapsed=hit_copies.folds(hits),
    )
    output._parked_page = answer.parked_page()
    return output


async def _knowledge_search(input: KnowledgeSearchInput) -> KnowledgeSearchOutput:
    if input.known_as_of is not None:
        from server.knowledge.app import past_time

        refuse_past_facets(input.facets, input.facet_counts)

        past = await past_time.search_past(input)
        if input.lifecycle != "include":
            # The archives are today's: a read at another time ranks and labels by none.
            past.applied.append(
                Applied(
                    field="lifecycle",
                    requested=input.lifecycle,
                    served="include",
                    reason="known_as_of",
                )
            )
        if input.literal != "off":
            # A read at another time runs no literal leg.
            past.applied.append(
                Applied(
                    field="literal", requested=input.literal, served="off", reason="known_as_of"
                )
            )
        # Nor a preference or the rewrite leg: its ranking is the legs' fusion alone.
        if input.prefer:
            past.applied.append(
                Applied(field="prefer", requested=input.prefer, served=[], reason="known_as_of")
            )
        if input.rewrite != "off":
            past.applied.append(
                Applied(field="rewrite", requested="on", served="off", reason="known_as_of")
            )
        return past
    # The renderer reads the served value from the input it is built from.
    rechecks, recheck_applied = permission_recheck.clamp(input.recheck_permissions)
    if recheck_applied is not None:
        input = input.model_copy(update={"recheck_permissions": rechecks})
    expanding = await links_expand.prepare(
        input.org,
        input.namespace,
        input.expand,
        op="knowledge.search",
        reads=functools.partial(_expansion_reads, input),
    )
    # Every read below counts the copies it leaves out for their state into the answer's
    # coverage, and the rechecks of every render of the page count their asks together.
    with coverage_tally.collect() as tally, permission_recheck.one_page():
        if input.glossary:
            from server.knowledge.app import glossary_search

            output = await glossary_search.search(
                input, functools.partial(_ordinary_search, gaps=False)
            )
        else:
            output = await _ordinary_search(input)
        if recheck_applied is not None:
            output = output.model_copy(update={"applied": [*output.applied, recheck_applied]})
    # After the glossary's passages, and outside the tally: the linked items move no hit,
    # and the copies their reads leave out count nowhere in the answer.
    with private_work() if request_work.mirror_marked() else nullcontext():
        expanded = await links_expand.decorate(
            input.org, input.namespace, expanding, output.results, op="knowledge.search"
        )
    # The coverage reads the search's own tally again.
    with coverage_tally.collect(tally):
        coverage = _covered(input, output, expanded)
    metrics.record_coverage("knowledge.search", coverage)
    # on the reply, not the render: a checked search can render again, and the glossary
    # adds and drops hits
    request_work.note_served_hits(hit_marks.served_key(hit) for hit in output.results)
    applied = [*output.applied, *(expanding.applied if expanding is not None else ())]
    return output.model_copy(update={"coverage": coverage, "applied": applied})


async def _ordinary_search(
    input: KnowledgeSearchInput, *, gaps: bool = True
) -> KnowledgeSearchOutput:
    if input.live_sources:
        return await _search_with_live_sources(input)  # records no miss (`_missed`)
    checked = await checked_knowledge_search(input, gaps=gaps)
    source_publication.retain(checked.proofs)
    return _sourced(checked.output, checked.sources)


def _check_live_request(input: KnowledgeSearchInput) -> None:
    """Refuse what the live search cannot honour beside `live_sources`: a query over
    1,000 characters, a filter on stored chunks, or one source named twice, as `@me`
    and by its personal collection's name."""
    from server.auth.gateway import personal_namespace

    if len(input.query) > 1000:
        raise ValidationError("live_sources takes a query of at most 1,000 characters")
    for name in _STORED_CHUNK_FILTERS:
        if _narrows(input, name):
            raise ValidationError(
                f"live_sources cannot be combined with {name}: a live source is not filtered by it"
            )
    auth = current_auth()
    named: set[tuple[str, str]] = set()
    for ref in input.live_sources:
        try:
            namespace = personal_namespace(auth, input.org, ref.namespace)
        except ValueError:
            namespace = ref.namespace  # `@me` from no end user names no collection
        if (namespace, ref.name) in named:
            raise ValidationError(
                "live_sources names a source more than once: `@me` is the caller's "
                "personal collection"
            )
        named.add((namespace, ref.name))


async def _search_with_live_sources(input: KnowledgeSearchInput) -> KnowledgeSearchOutput:
    """The indexed search and, beside it, a live search of the sources the request
    names, over the namespaces the request reads. The answer's `live` section holds
    their hits and one outcome per source; an indexed search that fails or is cancelled
    cancels and joins the live one."""
    from server.knowledge.app.source_access import prepare

    _check_live_request(input)
    request = await resolve_search(input)
    task = asyncio.create_task(
        live_search.search(
            input.org,
            list(request.namespaces),
            input.query,
            top_k=input.top_k,
            selection=[(ref.namespace, ref.name) for ref in input.live_sources],
        ),
        name="knowledge.search.live",
    )
    try:
        plan = await prepare(
            request.input.org, list(request.namespaces), keeps_stale=True, counts_left_out=True
        )
        checked, sources = await beside(
            run_checked_search(request, plan),
            plan.org,
            request.namespaces,
            mirrors=plan.searched_sources,
            selection=request.sources,
        )
        source_publication.retain(checked.proofs)
        found = await task
        with private_work() if request_work.mirror_marked() else nullcontext():
            found = await live_search.publish(found)
        output = checked.output.model_copy(update={"live": _live_section(found)})
        output._live_legs = () if found is None else found.legs
        return _sourced(output, sources)
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


def _live_section(found: live_search.LiveResult | None) -> KnowledgeLiveResults:
    """The wire form of a named live search: its hits in source order, each under the
    names the request gave its source, and the outcomes."""
    if found is None or found.outcomes is None:
        raise RuntimeError("a named live search answers its outcomes")
    return KnowledgeLiveResults(
        results=[
            KnowledgeLiveHit(
                id=hit.id,
                title=hit.title,
                url=hit.url,
                provider=hit.provider,
                content=hit.content,
                source=LiveSourceRef(namespace=part.named[0], name=part.named[1]),
            )
            for part in found.contributions
            if part.named is not None
            for hit in part.hits
        ],
        sources=[LiveSourceOutcome(**dataclasses.asdict(outcome)) for outcome in found.outcomes],
        reason=found.reason,
    )


async def shared_passages(org: str, namespace: str, query: str, top_k: int) -> list[ChunkHit]:
    """The passages of the namespace's shared documents that answer `query`, of the
    `top_k` that rank first: the vector, BM25 and exact-key legs fused, each reading
    only chunks of documents written for no one user, and each hit one its source's head
    serves. A passage answers by the rule that keeps a search from being recorded as a
    miss (`_missed`): it is as close as `_close`, or an exact-key match. A read made
    for the namespace and not for a caller: it records no miss and no receipt."""
    from server.knowledge.app import bm25 as knowledge_bm25
    from server.knowledge.app import pg_serving
    from server.knowledge.app.search import HybridSearchQuery
    from server.knowledge.app.search_legs import collect, read_fusion
    from server.knowledge.domain.exact_keys import query_keys

    embedder = get_embedder()
    base = HybridSearchQuery(
        org=org,
        namespaces=(namespace,),
        embedding_model=embedder.model_name,
        query_vec=await embedder.embed(query),
        top_k=top_k,
        tokens=knowledge_bm25.tokenize(query),
        keys=query_keys(query),
        shared_only=True,
    )

    captured: list[LegPools] = []
    fusion = read_fusion(1.0)

    async def fetch(width: int) -> list[ChunkHit]:
        legs = await collect(dataclasses.replace(base, top_k=width), "hybrid", fusion=fusion)
        captured[:] = [legs]
        return await legs.ranked()

    hits, _ = await pg_serving.served_search(org, fetch, top_k)
    hits, _ = await captured[0].read(hits, functools.partial(pg_serving.keep_served_chunks, org))
    close = _close()
    return [h for h in hits[:top_k] if 1.0 - h.distance >= close or h.keys_matched]


async def _collection_and_inside(org: str, collection: str) -> tuple[Split, AudienceCut]:
    """What a search of `collection` reads under `namespace_scope: "this"`: the collection
    and the collections inside it the caller reads, as a search of a folder reads its
    sub-folders, level by level. One the caller may not read, or whose check could not
    run, is left out and never refuses the search. Past `knowledge_search_max_namespaces`
    besides the collection, the rest are skipped. Beside it, those inside that the
    request's audience cut, up to that many."""
    # ponytail: one gate check a collection inside; a wide tree pays one cached check each.
    inside = (await sharing.tree(org)).below(collection)
    read = await readable_subset(org, collection, inside)
    cap = settings.knowledge_search_max_namespaces
    cut = reach.withheld_namespaces()
    return Split(read[: cap + 1], read[cap + 1 :]), AudienceCut.of(
        [ns for ns in inside if ns in cut], cap
    )


@dataclasses.dataclass(frozen=True)
class SearchScope:
    """What a search reads (`resolve_scope`): its namespaces, the readable ones its
    namespace limit left unread, the sources its filter selected, if any, and those of
    its scope the request's audience cut."""

    namespaces: tuple[str, ...]
    skipped: tuple[str, ...]
    sources: SourceSelection | None = None
    # The caller's namespaces of the search's scope that the request's audience cut.
    audience_cut: AudienceCut = AudienceCut()


async def resolve_search(
    input: KnowledgeSearchInput, *, scope: SearchScope | None = None
) -> SearchRequest:
    """The request `input` searches with: its checks run, its namespaces resolved under
    the caller's reach (`scope`, resolved here when not given), its link filters and its
    facet conditions and counted fields compiled over it unless a caller compiled them
    (`compile_links`, `compile_facets`), and under `order: "recent"` the options a search
    by date serves otherwise (`search_order.clamp_recent`). The link filters compile
    after every refusal and onto `input` too, so a later pass that copies it (the
    glossary's) compiles them no second time."""
    given = input
    date_range(input.since, input.until)  # refuses `until` earlier than `since`
    if input.cursor is not None:
        search_cursor.check_order(input.order)
    tokens = query_words(input)
    if input.match == "all":
        check_every_token(tokens)
    clamp = None
    if input.order == "recent":
        check_recent(tokens=tokens, filters=listing_filters(input))
        clamp = clamp_recent(
            search_mode=input.search_mode,
            endpoint=_rerank_endpoint(input),
            rerank_sent=input.rerank,
            narrow_spans=input.narrow_spans,
        )
        input = input.model_copy(update={"search_mode": "lexical", "narrow_spans": False})
    input = _scoped_for_caller(input.model_copy(deep=True))
    # Refused before any read. The cursor names a position only: the namespaces below
    # come from the token on every page.
    after = None
    if input.cursor is not None:
        after = search_cursor.decode(input.cursor, _cursor_digest(input))
    if scope is None:
        scope = await resolve_scope(input)
    if input._links is None:
        await compile_links(input, scope=scope)
        given._links = input._links
    if input._facets is None:
        await compile_facets(input, scope=scope)
    return SearchRequest(
        input,
        scope.namespaces,
        scope.skipped,
        after=after,
        sources=scope.sources,
        clamp=clamp,
        audience_cut=scope.audience_cut,
        facets=input._facets,
    )


def refuse_past_facets(
    facets: Mapping[str, FacetCondition] | None, facet_counts: Sequence[str] | None
) -> None:
    """Refuse facets or facet counts at another time, before any read: the facet rows hold
    the values items carry now."""
    if facets or facet_counts:
        raise ValidationError(
            "facets and facet_counts read current facets; leave out known_as_of",
            reason="facet_past_time",
        )


def query_words(input: KnowledgeSearchInput) -> list[str]:
    """The query's words as a search of `input` matches them: under `order: "recent"` its
    `search_order.recent_words`, else the lexical leg's (`bm25.tokenize`)."""
    from server.knowledge.app import bm25 as knowledge_bm25

    if input.order == "recent":
        return recent_words(input.query)
    return knowledge_bm25.tokenize(input.query)


# The refusal of a key kind in `kinds` beside a query with no term to look up.
KEY_KIND_NEEDS_QUERY = (
    "a key kind in kinds matches the query's terms against exact keys; add a term to the "
    "query or leave the key kind out"
)


def kind_keys_of(query: str, selection: SourceSelection | None) -> tuple[str, ...]:
    """The keys `<kind>:<term>` of `query`'s terms under the key kinds of `selection`
    (`exact_keys.kind_keys`), one of which every leg keeps a chunk by; () without a key
    kind. Key kinds beside a query with no term are refused (`key_kind_needs_query`), by
    a search and by a document set alike."""
    key_kinds = selection.key_kinds if selection is not None else ()
    keys = tuple(exact_keys.kind_keys(query, key_kinds))
    if key_kinds and not keys:
        raise ValidationError(KEY_KIND_NEEDS_QUERY, reason="key_kind_needs_query", field="kinds")
    return keys


async def resolve_scope(input: KnowledgeSearchInput, *, refuse: bool = True) -> SearchScope:
    """The namespaces a search of `input` reads under the caller's reach, and the readable
    ones its namespace limit left unread. `sources` and `kinds` select sources among those
    of all of them (`source_filter.resolve`, which refuses a name it does not find unless
    `refuse` is off), and narrow the namespaces to the selected sources' before the limit
    applies, so a selected source past it is read in place of a namespace that holds
    none. The selection then keeps the sources of the namespaces read alone. A key kind
    among `kinds` with no term in the query is refused (`key_kind_needs_query`): it
    keeps the chunks that hold the query's terms as its keys."""
    input = _scoped_for_caller(input)
    (namespaces, skipped), cut = await _search_scope(input)
    readable = [*namespaces, *skipped]
    selection = await source_filter.resolve(
        input.org, readable, sources=input.sources, kinds=input.kinds, refuse=refuse
    )
    kind_keys_of(input.query, selection)  # refuses a key kind beside a query with no term
    if selection is not None:
        # The limit is what was read: every readable namespace when none was left unread.
        limit = len(namespaces)
        kept = [ns for ns in readable if ns in selection.namespaces]
        namespaces, skipped = kept[:limit], kept[limit:]
        selection = selection.within(namespaces)
        # The selection holds no source of a namespace the audience cut, so no read can
        # count what it cut there.
        cut = AudienceCut(uncounted=bool(cut.names) or cut.uncounted)
    return SearchScope(tuple(namespaces), tuple(skipped), selection, cut)


def link_filtered(input: KnowledgeSearchInput) -> bool:
    """Whether `input` sends a link filter."""
    return input.linked_to is not None or input.not_linked is not None


def faceted(input: KnowledgeSearchInput) -> bool:
    """Whether `input` sends a facet condition or a field to count."""
    return bool(input.facets or input.facet_counts)


async def compile_facets(
    input: KnowledgeSearchInput, *, scope: SearchScope, counts: bool = True
) -> None:
    """Resolve `input`'s facet conditions and, with `counts`, its counted fields against
    the fields the sources of `scope` declare, those its source filter selected when it
    sent one (`facet_reads.resolve`), onto it (`input._facets`), so a caller refuses them
    before any section reads and the search resolves them no second time. A source
    filter that selects nothing reads nothing, so no facet field is compared with what
    the sources declare: each asked field counts empty."""
    input._facets = await facet_reads.resolve(
        input.org,
        scope.namespaces,
        input.facets,
        input.facet_counts if counts else None,
        input.facet_values,
        sources=None if scope.sources is None else scope.sources.named(),
        selects_nothing=_selects_nothing(scope.sources, scope.namespaces),
    )


async def compile_links(
    input: KnowledgeSearchInput,
    *,
    scope: SearchScope | None = None,
    among: Collection[tuple[str, str]] | None = None,
) -> None:
    """Compile `input`'s link filters over the documents its search reads (`scope`,
    resolved here when not given) onto it (`input._links`), so a caller refuses a filter
    before any section reads and the search compiles it no second time. With `among`, the
    documents a later page serves again, `not_linked` reads theirs alone
    (`link_filters.compile_link_filters`)."""
    if scope is None:
        scope = await resolve_scope(input)
    input._links = await link_filters.compile_link_filters(
        input, scope.namespaces, scope.sources, among=among
    )


def _scoped_for_caller(input: KnowledgeSearchInput) -> KnowledgeSearchInput:
    """`input` as the caller's search reads it: an end user's search reads what it names
    (`namespaces`), not every collection the user reaches, so another agent's files stay
    out of it."""
    from server.auth.gateway import is_end_user

    if is_end_user(current_auth()) and "namespace_scope" not in input.model_fields_set:
        return input.model_copy(update={"namespace_scope": "this"})
    return input


async def _expansion_reads(input: KnowledgeSearchInput) -> list[str]:
    """Every readable namespace of the scope of a search of `input` (`_search_scope`),
    those its namespace limit left unread among them, since a source filter reads a
    selected source there in place of a namespace that holds none (`resolve_scope`): the
    namespaces whose hits its expansion may decorate, and maybe more."""
    (read, skipped), _cut = await _search_scope(_scoped_for_caller(input))
    return [*read, *skipped]


async def _search_scope(input: KnowledgeSearchInput) -> tuple[Split, AudienceCut]:
    """The namespaces a search of `input` reads, the readable ones its namespace limit left
    unread, and those of its scope the request's audience cut. A namespace the request
    names is refused when the audience cut it, so a named list cuts none."""
    if input.namespaces:
        named = await readable_namespaces(input.org, input.namespace, input.namespaces)
        return Split(named, []), AudienceCut()
    if (
        input.namespace_scope == "this"
        and input.known_as_of is None
        and sharing.is_collection(input.namespace)
    ):
        return await _collection_and_inside(input.org, input.namespace)
    fanned = await fanout.fanout_to_search(
        input.org,
        input.namespace_scope,
        cap=settings.knowledge_search_max_namespaces,
        kinds=settings.knowledge_search_fanout_kinds,
    )
    if fanned is None:
        return Split([input.namespace], []), AudienceCut()
    return fanned.split(input.namespace), fanned.audience_cut


async def checked_knowledge_search(
    input: KnowledgeSearchInput, *, gaps: bool = True
) -> CheckedSearch:
    from server.knowledge.app.source_access import prepare

    request = dataclasses.replace(await resolve_search(input), gaps=gaps)
    plan = await prepare(
        request.input.org, list(request.namespaces), keeps_stale=True, counts_left_out=True
    )
    # The source states of the coverage are read while the search runs.
    checked, sources = await beside(
        run_checked_search(request, plan),
        plan.org,
        request.namespaces,
        mirrors=plan.searched_sources,
        selection=request.sources,
    )
    checked.sources = sources
    return checked


async def run_checked_search(request: SearchRequest, plan: ReadPlan) -> CheckedSearch:
    # Under a plan prepared to count, the search counts what the request's per-item scope
    # leaves out, none when it reads no left-out source, so the answer carries the scope's
    # entry (`applied_entry`), with no number when the search does not finish
    # (`ReadPlan.counting`).
    with _reading(request, plan), plan.counting():
        return await _run_search(request, plan)


@contextmanager
def _reading(request: SearchRequest, plan: ReadPlan) -> Iterator[None]:
    """The scope of `request`'s reads under its source access `plan`, refused for a plan
    of another org: private when the plan reads mirrors, and counted on the org's scan
    slots for the ops that search documents without the knowledge.search op
    (loom_search, memory.ask, source passages)."""
    if request.input.org != plan.org:
        raise ValueError("document read scope changed")
    with private_work() if plan.marked else nullcontext(), scan_slots.counting(plan.org):
        yield


async def embed_query(embedder: Embedder, query: str) -> list[float]:
    """The query's vector, bound as in memory search so a stalled provider releases the
    request."""
    from server.observability.otel import traced

    with traced("embed.compute.query", model=embedder.model_name):
        return await bounded_embed(embedder, query)


async def _run_search(request: SearchRequest, plan: ReadPlan) -> CheckedSearch:
    """The search `request` asks for, under `plan`. Under an audience, whether the
    namespaces it reads, those the audience cut included, hold mirrored copies the
    audience cost it, which no count covers, is asked beside it, each namespace once an
    answer (`note_audience_mirrors`)."""
    asked = audience_mirrors_unasked([*request.namespaces, *request.audience_cut.names])
    if not asked:
        return await _search_and_render(request, plan)
    found, _ = await coverage_tally.count_beside(
        _search_and_render(request, plan),
        functools.partial(note_audience_mirrors, request.input.org, asked),
        provider="knowledge",
        slots=1,
    )
    return found


async def _search_and_render(request: SearchRequest, plan: ReadPlan) -> CheckedSearch:
    embedder = get_embedder()
    docset = request.docset()
    # The counts read the filters alone, so they run while the query is embedded and
    # ranked, in this context's private scope and scan slots.
    counting = _counting(request, plan, embedder.model_name, docset)
    try:
        checked_search = await _ranked_search(request, plan, embedder, docset)
    except BaseException:
        await facet_reads.stop_counts(counting)  # a failed search leaves no count running
        raise
    counted = await facet_reads.joined(counting, plan)
    # A render that lost its mirrored hits serves no count of a mirrored copy.
    checked_search.counted = counted.without_mirrors() if checked_search.lost else counted
    checked_search.facets = request.facets
    _set_counts(checked_search.output, checked_search.counted, checked_search.facets)
    return checked_search


def _counting(
    request: SearchRequest, plan: ReadPlan, model: str, docset: DocSetFilter
) -> asyncio.Task[facet_reads.CountsRead] | None:
    """`request`'s facet counts as a task over its filters alone (`count_query`): the
    document-set filter `docset` and the source filter among them, counting chunks of the
    embedding `model`; None when nothing is counted."""
    if not request.facets.count_fields:
        return None
    query = count_query(request, model, docset)
    return asyncio.create_task(
        facet_reads.counts(query, request.facets, plan), name="knowledge.search.facet_counts"
    )


async def counted_alone(request: SearchRequest, plan: ReadPlan) -> facet_reads.Counted:
    """`request`'s facet counts read with no search, under its source access `plan`:
    those a page of a listing answers when it reads no document past its cursor."""
    with _reading(request, plan):
        counting = _counting(request, plan, get_embedder().model_name, request.docset())
        return await facet_reads.joined(counting, plan)


def _set_counts(
    output: KnowledgeSearchOutput, counted: facet_reads.Counted, facets: facet_reads.FacetAsk
) -> None:
    """Sets on `output` the request's facet counts, the leg that says what they left out,
    its `facet_values` served at the ceiling and the facet conditions it was filtered by."""
    output.facet_counts = counted.counts
    output._facet_leg = counted.leg
    output._facet_mirrors_unread = counted.mirrors_unread
    output._facet_filters = facets.filters
    output.applied = [*output.applied, *facets.applied]


async def _ranked_search(
    request: SearchRequest, plan: ReadPlan, embedder: Embedder, docset: DocSetFilter
) -> CheckedSearch:
    from server.knowledge.app.search_legs import read_fusion
    from server.knowledge.app.source_search_passes import SearchPasses

    input = request.input
    namespaces, skipped = list(request.namespaces), list(request.skipped)
    nothing = request.selects_nothing()
    checked = SearchPasses(plan) if plan.marked and not nothing else None
    # A search ordered by date embeds nothing and takes no reranker, the deployment's
    # default included: its statement reads no vector and its page is in date order. A
    # source filter that selects nothing reads nothing at all.
    recent = input.order == "recent"
    query_vec, rewrite = await _vector_and_rewrite(
        request, embedder, recent=recent, nothing=nothing
    )
    # Read once: every pass of the search fuses by it, and its preferences weigh by it.
    fusion = read_fusion(input.lexical_weight)
    # Decided once: the legs fetch rows for them, the render applies them and `applied`
    # names the rest (`hit_priors.unapplied`). A source filter that selects nothing ranks
    # no hit, over which every preference is served as asked: the answer names none
    # served otherwise, as it names no rewrite. A search whose hits are served as text
    # (`document_fields` off) serves none: they weigh documents it does not read.
    preferred: list[str]
    if nothing:
        preferred = list(input.prefer)
    elif request.document_fields:
        preferred = served_preferences(input, rewrite=bool(rewrite.vec))
    else:
        preferred = []
    endpoint = "" if recent else _rerank_endpoint(input)
    pool = _rerank_pool(endpoint)
    dropped = _Dropped()
    literals = literal_terms_for(input)
    search = _namespaces_search(
        input,
        embedder,
        query_vec,
        pool,
        dropped,
        checked=checked,
        left_out=plan if plan.left_out_sources else None,
        after=request.after,
        literals=literals,
        rewrite_vec=list(rewrite.vec),
        fusion=fusion,
        preferred=preferred,
        source_homes=request.sources.homes if request.sources is not None else (),
        kind_keys=request.kind_keys(),
        audience_cut=request.audience_cut,
        docset=docset,
    )
    proofs: SearchProofs | None = None
    # What the audience withheld is counted once its passes end, against the page they
    # serve together: a private-first pass alone ranks against a page of its own.
    with (
        vector_index_read.reporting() as vector,
        lexical_leg.reporting() as lexical,
        coverage_tally.passes(),
    ):
        if nothing:
            results_per_ns: list[tuple[str, list[ChunkHit]]] = []
            ordinary, ordinary_dropped = results_per_ns, 0
        elif checked is not None:
            results_per_ns, ordinary, ordinary_dropped = await _search_marked(
                input, namespaces, search, checked, dropped, literals=literals
            )
            proofs = checked.proofs if checked.proofs.mirrored else None
        else:
            results_per_ns = await _search_private_first(
                input, namespaces, search, literals=literals
            )
            ordinary, ordinary_dropped = results_per_ns, dropped.count
    if lexical.lexical_path() == "capped":
        # Once a request: its passes record their pages in one report, and the other
        # searches of its answer (a repository's, a wider one) count nothing more.
        leg_work.count_lexical_capped()
    if checked is not None and recent:
        # The fused list is cut at the leg's width, like each pass behind it.
        cut = sum(len(hits) for _, hits in results_per_ns) >= input.top_k * 3
        dropped.served = dropped.ordinary.with_mirrored(checked.mirrored_through(), cut=cut)
    renderer = _SearchRenderer(
        input,
        embedder,
        query_vec,
        endpoint,
        pool,
        skipped,
        plan.marked,
        request.document_fields,
        dropped.ordinary,
        vector,
        lexical,
        namespaces=() if nothing else namespaces,
        gaps=request.gaps,
        literals=literals,
        clamp=request.clamp,
        rewrite=rewrite,
        preferred=preferred,
        fusion=fusion,
    )
    lost = False
    try:
        output, noted = await _attempt(
            renderer.render(results_per_ns, dropped.count, proofs, dropped.served)
        )
    except LostCorpus:
        output, noted = await _attempt(renderer.render(ordinary, ordinary_dropped))
        proofs, lost = None, True
    return CheckedSearch(
        output,
        proofs,
        renderer,
        ordinary,
        ordinary_dropped,
        lost=lost,
        ordinary_rerank_possible=bool(endpoint) and sum(len(hits) for _, hits in ordinary) > 1,
        held=degradations.hold(noted),
        rewrite=rewrite,
    )


async def _vector_and_rewrite(
    request: SearchRequest, embedder: Embedder, *, recent: bool, nothing: bool
) -> tuple[list[float], rewrite_leg.Rewrite]:
    """The query's vector and its rewrite, each the request's own when it carries one. A
    search ordered by date (`recent`) or whose source filter selects nothing (`nothing`)
    embeds nothing."""
    input = request.input

    async def query_vector() -> list[float]:
        if recent or nothing or request.query_vec:
            return list(request.query_vec)
        return await embed_query(embedder, input.query)

    async def rewritten() -> rewrite_leg.Rewrite:
        if request.rewrite is not None:
            return request.rewrite
        # A source filter that selects nothing reads nothing: no model is asked either,
        # and the answer names no rewrite served otherwise.
        return rewrite_leg.NOT_ASKED if nothing else await rewrite_leg.resolve(input)

    # The rewrite's model call runs beside the query's embedding, not after it, and an
    # embedding that fails the search cancels it.
    reads: tuple[Coroutine[Any, Any, Any], ...] = (query_vector(), rewritten())
    query_vec: list[float]
    rewrite: rewrite_leg.Rewrite
    query_vec, rewrite = await gather_or_cancel(*reads)
    return query_vec, rewrite


async def _attempt(
    render: Awaitable[KnowledgeSearchOutput],
) -> tuple[KnowledgeSearchOutput, list[degradations.Entry]]:
    """A render's answer and the notes it took, as its scoped list stands (with its held
    groups and `unkeepable` mark). A render that raises, one that lost a mirrored
    document among them, takes its notes with it: a rerank or span fallback of an answer
    not served must not be named."""
    with degradations.scoped() as noted:
        output = await render
    return output, noted


# The fields that narrow a knowledge.search to part of the namespace's documents.
# `tags_every` is not one: it narrows only a search that names `tags`.
_HARD_FILTERS = (
    "tags",
    "exclude_tags",
    "since_seconds",
    "since",
    "until",
    "namespaces",
    "uri_prefix",
    "session_ids",
    "source_classes",
    "formats",
    "block_types",
    "match",
    "contains",
    "sources",
    "kinds",
    "linked_to",
    "not_linked",
    "facets",
)

# The filters a live source cannot honour. `namespaces` is not one: it is how a request
# names the collection a source is in.
_STORED_CHUNK_FILTERS = tuple(f for f in _HARD_FILTERS if f != "namespaces")


def _narrows(input: KnowledgeSearchInput, name: str) -> bool:
    """Whether the request sets the hard filter `name`. A literal is set whatever its
    text: `-` is a string to find, where `gaps_app.filtered` reads it as an unset
    identity field."""
    if name == "contains":
        return input.contains is not None
    if name == "facets":
        return bool(input.facets)  # an empty mapping keeps every item
    return gaps_app.filtered(input, (name,))


def docset_of(input: KnowledgeSearchInput, facets: tuple[FacetPredicate, ...] = ()) -> DocSetFilter:
    """The document-set filter the request names, which every leg applies: its literal
    filter and the facet conditions `facets` (`facet_reads.resolve`). The
    whole-identifier flag without a literal has no effect, so it is dropped."""
    whole = input.contains_whole and input.contains is not None
    return DocSetFilter(contains=input.contains, contains_whole=whole, facets=facets)


def _missed(
    input: KnowledgeSearchInput, top: list[_SearchHit], *, skipped: bool, dropped: bool
) -> bool:
    """No hit answers an unfiltered query: none as close as the noise filter's threshold,
    none an exact-key match, and in lexical mode none at all (its hits are BM25's,
    whatever their cosine). A fan-out that stopped short, or hits the authority dropped or
    `lifecycle: exclude_archived` left out (`dropped`), is no gap, and neither is a request
    that names live sources: what they answer is not stored. A later page of a search
    ordered by date is no gap either: its first page held the hits; nor is a search that
    left out refs already seen (`exclude`), which may have answered it."""
    if not settings.knowledge_gaps_enabled or skipped or dropped or input.live_sources:
        return False
    if input.cursor is not None or input.exclude:
        return False
    if any(_narrows(input, name) for name in _HARD_FILTERS):
        return False
    if input.search_mode == "lexical" and top:
        return False
    return not answered(top)


def answered(hits: Sequence[_SearchHit]) -> bool:
    """Whether a hit answers its query (`_answers`)."""
    close = _close()
    return any(_answers(h.similarity, h.keys_matched, h.matched_by, close) for h in hits)


def answering(hits: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The hits of a search's answer, as its JSON holds them, that answer their query
    (`_answers`). A hit listed by date (`UNSCORED_SOURCE`) matched the query's words and
    has no closeness to judge, so it stands."""
    close = _close()
    return [
        h
        for h in hits
        if h.get("source") == UNSCORED_SOURCE
        or _answers(
            h.get("similarity") or 0.0,
            h.get("keys_matched") or (),
            h.get("matched_by") or (),
            close,
        )
    ]


def _answers(
    similarity: float, keys_matched: Collection[str], matched_by: Collection[str], close: float
) -> bool:
    """Whether a hit answers its query: it is as close as the noise filter's threshold
    (`close`), an exact-key match or a literal match."""
    return similarity >= close or bool(keys_matched) or "literal" in matched_by


def noise_last(hits: list[_SearchHit]) -> list[_SearchHit]:
    """`hits` with the noise sections moved below the last hit close to the query
    (`_close`): every hit ranked above that one, close or not, comes before them, and
    every other hit keeps its order. A query about the noise itself still finds it when
    no close hit ranks below it. As given when `knowledge_noise_filter` is off."""
    if not settings.knowledge_noise_filter:
        return hits
    close = _close()
    last = max((i for i, h in enumerate(hits) if not h.noise and h.similarity >= close), default=-1)
    head = hits[: last + 1]
    return [h for h in head if not h.noise] + [h for h in head if h.noise] + hits[last + 1 :]


def machine_order(hits: list[_SearchHit], mode: str) -> list[_SearchHit]:
    """`hits` under the `machine_authored` option: `demote` keeps the passages bots or
    agents wrote in their order after the others (a stable partition), `exclude` leaves
    them out, `include` keeps every hit where it ranks."""
    if mode == "include":
        return hits
    machine = [h for h in hits if ifc.machine_authored(h.author_kind)]
    if not machine:
        return hits
    rest = [h for h in hits if not ifc.machine_authored(h.author_kind)]
    return rest if mode == "exclude" else rest + machine


def not_noise() -> Callable[[Any], bool] | None:
    """The predicate that drops noise sections from what an agent is handed unasked
    (context.pack, memory.stack); None, keeping every hit, with the filter off."""
    return (lambda h: not h.noise) if settings.knowledge_noise_filter else None


def _close() -> float:
    """The similarity of a hit that answers the query: `PRIVATE_HIT_THRESHOLD`, or the
    embedder's calibrated noise floor where unrelated text scores higher."""
    from server.memory.app.embedder_calibration import effective_noise_floor

    return max(PRIVATE_HIT_THRESHOLD, effective_noise_floor(PRIVATE_HIT_THRESHOLD))


def _rerank_endpoint(input: KnowledgeSearchInput) -> str:
    """The reranker this call uses: the request's, else the deployment default; '' for
    none ("none" turns the default off). An LLM-free read reranks only as its request
    names, and never with the builtin LLM reranker, which LOOM_LLM_PROVIDER=none drops
    too; a default that is not a reranker a request may name (a URL, an unconfigured
    name, Cohere behind a gateway) is none."""
    from server.core.llm_free import no_llm_call, reads_llm_free
    from server.memory.domain.rerank_names import BUILTIN_OPENAI, check_rerank_name

    endpoint = input.rerank
    if not endpoint and not reads_llm_free():
        try:
            endpoint = check_rerank_name(settings.knowledge_search_rerank_default)
        except ValueError as e:
            if _BAD_DEFAULT_LOGGED.first(settings.knowledge_search_rerank_default):
                log.warning("knowledge_search_rerank_default is not used: %s", e)
            endpoint = ""
    if endpoint == "none" or (endpoint.startswith(BUILTIN_OPENAI) and no_llm_call()):
        return ""
    return endpoint


def _rerank_pool(endpoint: str) -> int:
    """The fused hits handed to the reranker `endpoint`, which the legs fetch at least;
    builtin:local scores at most the first 30 of them (`LOCAL_RERANK_TOP`), the rest
    following in fused order. 0 with no reranker. A head past `index_head_max` is served as
    set, and logged once per value: its searches' vector leg scans instead of reading the
    index."""
    if not endpoint:
        return 0
    top = settings.knowledge_search_rerank_top
    if top > index_head_max() and _WIDE_HEAD_LOGGED.first(top):
        log.warning(
            "knowledge_search_rerank_top %s asks the vector leg for more candidates than the "
            "index's candidate ceiling allows; the index is skipped for reranked searches",
            top,
        )
    return top


def index_head_max() -> int:
    """The largest reranker head whose search keeps its vector leg on the index path: the
    candidates the leg asks the index for (`candidate_count` of `fused_rows` of the rows a
    search with no other field asks for, `page_rows`, at `vector_hnsw_rescore_multiplier`
    per row) stay within `vector_index_candidate_ceiling`. Both settings are live, so it
    is counted once for each pair of their values."""
    return _index_head_max(
        settings.vector_hnsw_rescore_multiplier, settings.vector_index_candidate_ceiling
    )


@functools.cache
def _index_head_max(per_row: float, ceiling: int) -> int:
    from server.knowledge.app.search_legs import fused_rows

    asked = KnowledgeSearchInput(org="-", namespace="-", query="")
    head = 0
    # The candidates grow with the head, so the first head past the ceiling ends the count.
    while vi.candidate_count(fused_rows(page_rows(asked, head + 1)), per_row) <= ceiling:
        head += 1
    return head


async def _rerank(
    endpoint: str,
    query: str,
    hits: list[_SearchHit],
    top: int,
    *,
    org: str,
    reserve_s: float = _RERANK_RESERVE_S,
) -> RerankStep:
    """`hits` with their head in the reranker's order: the first `top` fused hits after
    the literal matches, which lead as the page serves them (`literal_first`) and are not
    sent; when every hit is a literal match (a `contains` search), none leads another and
    the head is the first `top` hits. With the hits the reranker ordered, each with the
    score it gave (`rerank_score`), as many as it ordered (`RerankOutcome.ordered_count`);
    none when it was skipped. Then the reranker's leg of the coverage, and whether the
    reranker received a call.

    Each candidate shows the chunk's context (title, description, breadcrumb) before its
    text. The call waits the endpoint's own timeout, else the setting's. A search.query
    section with `reserve_s` or less left, the time the page still takes after a stopped
    call, skips the rerank of a head it would send (two candidates or more) as timed out
    and sends nothing. The call is a provider wait, which the section's budget leaves out,
    so what the section has left falls during it only while the section's least window
    outlasts that budget (`sections.BudgetDeadline`): it is read again as the call runs,
    and a call still running at `reserve_s` left is cancelled and skipped as timed out, so
    the section serves the fused order before its cut (`cut_deadline.ahead`); either skip
    is named in `degraded`, as an endpoint's own timeout is, and counted against no
    endpoint. A held or refused model call fails the search; a failure, a timeout or a call
    refused before it was sent keeps the fused order. `org` is the org the search
    addresses, whose turn builtin:local takes."""
    from server.memory.app.rerank import RerankCandidate, endpoint_timeout_s, rerank_outcome

    pinned, rest = _literal_split(hits)
    head, tail = rest[:top], rest[top:]
    # A head of one hit or none is sent nowhere (`rerank_outcome` skips it as `too_few`),
    # so no time left stops it.
    sends = len(head) > 1
    if sends and cut_deadline.left_s() <= reserve_s:
        degradations.partial("rerank", "input_order_kept", "section cut")
        return RerankStep(hits, [], rerank_leg(endpoint, "skipped", "timeout"), False)
    chars = settings.knowledge_search_rerank_excerpt_chars
    candidates = []
    for i, h in enumerate(head):
        # At most half the excerpt is context: a long description must not crowd out
        # the chunk's own text, or every chunk of a document reads the same.
        context = h._context[: chars // 2]
        text = embedding_text(context, h.content)
        candidates.append(
            RerankCandidate(
                memory_key=str(i),
                namespace="",
                content_excerpt=text[:chars],
                memory_type="document",
                similarity=h.similarity,
            )
        )
    # A slow provider costs the page its rerank, never the search its answer. The call is
    # judged by the namespace storing each candidate, a mirror's included. builtin:local
    # bounds its own slot wait and inference by the timeout; `own_deadline` makes its cut
    # inference no provider failure.
    with endpoint_posture.carrying(hit_documents.stored_at(h)[0] for h in head):
        call = rerank_outcome(
            endpoint=endpoint,
            prompt_template="",
            query=query,
            candidates=candidates,
            org=org,
            excerpt_chars=chars,
            timeout_s=endpoint_timeout_s(endpoint, settings.knowledge_search_rerank_timeout_s),
            own_deadline=local_rerank_alias(endpoint) is not None,
        )
        try:
            outcome = await (cut_deadline.ahead(call, reserve_s) if sends else call)
        except TimeoutError:
            # The section's cut, not the endpoint's failure: no metric or health record.
            degradations.partial("rerank", "input_order_kept", "section cut")
            log.info("knowledge rerank through %s stopped at its section's cut", endpoint)
            return RerankStep(hits, [], rerank_leg(endpoint, "skipped", "timeout"), True)
    if outcome.state == "skipped":
        leg = rerank_leg(endpoint, "skipped", outcome.reason)
        return RerankStep(hits, [], leg, outcome.called)
    reranked = []
    for c in outcome.ordered:
        hit = head[int(c.memory_key)]
        hit.rerank_score = c.rank_score
        reranked.append(hit)
    leg = rerank_leg(endpoint, "applied", None)
    return RerankStep(pinned + reranked + tail, reranked[: outcome.ordered_count], leg, True)


@dataclasses.dataclass
class _Dropped:
    """The candidates a search dropped as not served (`pg_serving`). For a search
    ordered by date it also records where the page's reads stopped: the ordinary pass
    alone, and what is served."""

    count: int = 0
    ordinary: PageEdge = _READ_TO_THE_END
    served: PageEdge = _READ_TO_THE_END


def _cursor_digest(input: KnowledgeSearchInput) -> str:
    """The digest a cursor of this request carries: the query's words as the search
    matches them (`query_words`), the scope the request names and every filter on the
    stored chunks. `top_k` and `live_sources` are not in it: a later page may change its
    size and leave the live sources out."""
    scope = ("org", "namespace", "namespace_scope", "namespaces")
    filters = ("tags", "tags_every", "since_seconds", "since", "until", "uri_prefix")
    kinds = ("session_ids", "source_classes", "formats", "block_types")
    # In the digest only when the request sets one, so a cursor of a request that sets
    # none reads the same on a build without these fields.
    exact = tuple(name for name in ("match", "contains", "exclude_tags") if _narrows(input, name))
    exact += ("contains_whole",) if docset_of(input).contains_whole else ()
    exact += ("literal",) if input.literal != "off" else ()
    exact += ("include_hidden",) if input.include_hidden else ()
    exact += tuple(name for name in ("sources", "kinds") if getattr(input, name))
    exact += ("date",) if input.date is not None else ()
    exact += ("prefer",) if input.prefer else ()
    exact += ("rewrite",) if input.rewrite != "off" else ()
    # The kinds an unset date compares by creation: a listing whose dated arm differs never
    # pages on the same cursor.
    by_creation = created_kinds(input)
    links = {
        name: sent.model_dump(mode="json")
        for name in ("linked_to", "not_linked")
        if (sent := getattr(input, name)) is not None
    }
    # As JSON, since a range condition is a model; a value set is digested as a set.
    facets = input.model_dump(mode="json", include={"facets"}) if _narrows(input, "facets") else {}
    return filters_digest(
        {
            "tokens": query_words(input),
            **{name: getattr(input, name) for name in (*scope, *filters, *kinds, *exact)},
            **({"created_kinds": list(by_creation)} if by_creation else {}),
            **links,
            **facets,
        }
    )


def _position(hit: _SearchHit) -> Position:
    """A served hit's place in a search ordered by date, under the namespace and address
    it is served at: the row of the chunk it serves, or for a mirrored copy the place of
    every copy of that address and second."""
    if hit._stored_at is not None:
        return copy_position(hit._dated_at, hit.namespace, hit.source_uri)
    return newest_first(hit._dated_at, hit.namespace, hit.source_uri, hit._doc_version)


def _page(
    input: KnowledgeSearchInput, hits: list[_SearchHit], edge: PageEdge
) -> tuple[list[_SearchHit], Position | None]:
    """The `top_k` hits served and, for a search ordered by date, the position its next
    page continues from (`search_cursor.cut_page`); None when no document follows, and in
    relevance order. A relevance page comes with the passages bots or agents wrote
    already ordered (`machine_order` in `_served_page`), so none takes a person's place on
    it; a page ordered by date keeps its order and only leaves them out under `exclude`,
    after the cut, so its next page still continues from the last row it read."""
    if input.order != "recent":
        return hits[: input.top_k], None
    top, position = search_cursor.cut_page(hits, input.top_k, edge, _position)
    if input.machine_authored == "exclude":
        top = machine_order(top, "exclude")
    return top, position


async def _with_readable_copies(
    input: KnowledgeSearchInput,
    cut: list[_SearchHit],
    gone: list[_SearchHit],
    denied: set[Key],
    rechecked: list[_SearchHit],
    dress: Callable[[list[_SearchHit]], Awaitable[list[_SearchHit]]],
) -> list[_SearchHit]:
    """`rechecked`, what the recheck of a search ordered by date left of its page, the
    hits of `cut` with their copies folded, with the rows of `cut` folded into `gone`, the
    hits it left out, that are of no item at an address in `denied`
    (`permission_recheck.left_out`, `permission_recheck.readable_copies`) served again:
    folded among themselves, narrowed and dressed by `dress` as the page was, rechecked by
    none, each in its own place. The page's cursor continues from the last row of `cut`
    it serves, so a row it left unserved before that would never be listed. Under
    `collapse_documents` the rows of one document fold into the newest of them, whether
    that is a copy served again or the page's own hit."""
    copies = permission_recheck.readable_copies(cut, gone, denied)
    if not copies:
        return rechecked
    again = await dress(hit_copies.serve_page(input, copies))
    place = {id(hit): i for i, hit in enumerate(cut)}
    hits = sorted([*rechecked, *again], key=lambda hit: place[id(hit)])
    return hit_copies.one_per_document(hits) if input.collapse_documents else hits


def _next_cursor(
    input: KnowledgeSearchInput, cut: list[_SearchHit], denied: set[Key], after: Position | None
) -> str | None:
    """The cursor of the page a search ordered by date serves of `cut`, its hits before
    their copies fold, once its recheck left out the items at the addresses in `denied`
    (`permission_recheck.left_out`) and the readable copies of the hits it left out were
    served again (`_with_readable_copies`); `after` the position `cut` ends at, None when
    no document follows. Once the recheck left hits of `cut` out
    (`permission_recheck.kept_of`), it names none of them (`search_cursor.served_through`).
    The hits left out are read from the recheck alone: a copy served again can fold a kept
    hit of its document, which is still served."""
    kept = permission_recheck.kept_of(cut, denied)
    if kept is not None:
        after = search_cursor.served_through(cut, kept, after, _position)
    return None if after is None else search_cursor.encode(after, _cursor_digest(input))


def by_creation(input: KnowledgeSearchInput) -> bool:
    """Whether `since` and `until` compare the documents' creation times: `date:
    "created"` with a bound set."""
    return input.date == "created" and (input.since is not None or input.until is not None)


def _created_only(
    hits: list[_SearchHit],
) -> tuple[list[_SearchHit], list[tuple[int, _SearchHit]]]:
    """`hits`, filled from their documents, less those whose document records no creation
    time, which the statement let through for this check; and the hits left out, each
    with how many kept hits rank above it. Every hit is one the caller may read, so only
    those are counted."""
    kept: list[_SearchHit] = []
    uncreated: list[tuple[int, _SearchHit]] = []
    for hit in hits:
        if hit.created_at is None:
            uncreated.append((len(kept), hit))
        else:
            kept.append(hit)
    return kept, uncreated


def _uncreated_skipped(
    input: KnowledgeSearchInput,
    uncreated: list[tuple[int, _SearchHit]],
    top: list[_SearchHit],
    kept: int,
    position: Position | None,
) -> int:
    """The documents with no creation time a page left out for good, of the `uncreated`
    hits `_created_only` took off beside the `kept` it served `top` from. In date order,
    those that sort at or ahead of `position`, where the next page continues: it reads
    only the rows after it, so such a hit is never read again; every one at the end
    (None). In relevance order, which is not paged, those ranked above the last hit
    served, and every one when every kept hit is served."""
    if input.order == "recent":
        skipped = [h for _, h in uncreated if position is None or _position(h) >= position]
    else:
        served_all = len(top) == kept
        skipped = [h for above, h in uncreated if served_all or above < len(top)]
    return len({(h.namespace, h.source_uri) for h in skipped})


async def _unanswered(org: str, legs: LegPools, hits: list[ChunkHit]) -> list[ChunkHit]:
    """`hits` of a later page without the documents an earlier page answered: those
    that hold a matching version the head check serves at or before the position
    (`search.answered_before`). The leg's pool loses them too, so none shadows a
    mirrored copy. `hits` as given on a first page."""
    from server.knowledge.app import pg_serving
    from server.knowledge.app.search import answered_before

    addresses = list(dict.fromkeys((h.namespace, h.source_uri) for h in hits))
    earlier = await answered_before(legs.query, addresses)
    if not earlier:
        return hits
    served, _gone = await pg_serving.keep_served(org, earlier)
    answered = {(h.namespace, h.source_uri) for h in served}
    legs.pools = {
        leg: [h for h in pool if (h.namespace, h.source_uri) not in answered]
        for leg, pool in legs.pools.items()
    }
    return [h for h in hits if (h.namespace, h.source_uri) not in answered]


def served_preferences(input: KnowledgeSearchInput, *, rewrite: bool) -> list[str]:
    """The preferences a search of `input` serves (`hit_priors.served`), `recent` only
    where more than one leg runs and `search_legs.collect` fuses them: in a hybrid search
    with a query word, an exact key or a literal term (`literal_terms_for`), and in any
    that runs the rewrite leg (`rewrite`). The search decides it once, before its legs
    run: they fetch rows for what it serves (`page_rows`), and the render applies it and
    names the rest in `applied` (`hit_priors.unapplied`)."""
    from server.knowledge.domain.exact_keys import query_keys

    if "recent" not in input.prefer:  # the one preference fusion decides
        return hit_priors.served(input, fused=False)
    terms = input.search_mode == "hybrid" and bool(
        query_words(input) or query_keys(input.query) or literal_terms_for(input)
    )
    return hit_priors.served(input, fused=rewrite or terms)


def page_rows(input: KnowledgeSearchInput, pool: int, *, preferred: Sequence[str] = ()) -> int:
    """The rows a search asks its legs for. Collapsing sections, folding copies and
    collapsing documents leave out hits after the statement: ask for three times the
    page, so it still fills when at most twice the page folds, and one more row for each
    ref `exclude` names. The preferences the search serves (`preferred`,
    `served_preferences`) ask for as many, so a preferred hit ranked past the page can
    move onto it. `pool` is a reranker's head when one applies (0 when none does): the
    legs fetch at least that many, not that many times three."""
    if input.order == "recent":
        # One row per document version comes back and one hit per document is served:
        # three times the page leaves room for the versions the head check drops and
        # for a document's other live versions.
        rows = input.top_k * 3
    else:
        folds = input.collapse_sections or input.dedupe or input.collapse_documents
        wide = folds or input.exclude or preferred
        rows = max(input.top_k * 3 if wide else input.top_k, pool)
    # Twice that under a creation-date filter, whose statement lets through the documents
    # that record no creation time for the render to leave out, so the page still fills.
    return (rows * 2 if by_creation(input) else rows) + len(input.exclude)


def default_vector_leg_rows(org: str, namespace: str) -> int:
    """The rows the vector leg of a search of the namespace is asked for when the
    request sets no field but its query: the page of `page_rows`, with the reranker
    this caller's search takes, as a hybrid search widens its fused legs."""
    from server.knowledge.app.search_legs import fused_rows

    asked = KnowledgeSearchInput(org=org, namespace=namespace, query="")
    return fused_rows(page_rows(asked, _rerank_pool(_rerank_endpoint(asked))))


def scoped_query(
    input: KnowledgeSearchInput,
    namespaces: Sequence[str],
    *,
    model: str,
    query_vec: list[float],
    top_k: int,
    words: list[str],
    docset: DocSetFilter | None = None,
    **legs: Any,
) -> HybridSearchQuery:
    """The query a search of `input` over `namespaces` reads with: its scope and every
    filter it asks for, `words` being the query's words (`query_words`) and `docset` its
    document-set filter (`SearchRequest.docset`; None takes its literal filter alone,
    `docset_of`), and the legs' inputs `legs`, a source filter's homes among them
    (`source_homes`)."""
    from server.knowledge.app.search import HybridSearchQuery

    return HybridSearchQuery(
        org=input.org,
        namespaces=tuple(namespaces),
        embedding_model=model,
        query_vec=query_vec,
        top_k=top_k,
        tags=list(input.tags or []),
        tags_every=input.tags_every,
        exclude_tags=list(input.exclude_tags),
        since_seconds=input.since_seconds,
        **date_filters(input),
        # A search ordered by date with neither a word nor a literal lists every document
        # its filters keep.
        list_all=input.order == "recent" and not words and input.contains is None,
        uri_prefixes=list(input.uri_prefix or []),
        session_ids=list(input.session_ids),
        source_classes=list(input.source_classes),
        formats=list(input.formats),
        block_types=list(input.block_types),
        **every_word(input, words),
        docset=docset_of(input) if docset is None else docset,
        **_link_docs(input),
        brute_force=input.brute_force,
        include_hidden=input.include_hidden,
        **legs,
    )


def count_query(request: SearchRequest, model: str, docset: DocSetFilter) -> HybridSearchQuery:
    """The query whose chunks are the count set of `request`'s facet counts: its scope and
    every filter, `docset` among them, and no ranking input (`scoped_query`). It holds no
    namespace when the source filter selects nothing, so the counts count nothing."""
    input = request.input
    return scoped_query(
        input,
        () if request.selects_nothing() else request.namespaces,
        model=model,
        query_vec=[],
        top_k=1,
        words=query_words(input),
        docset=docset,
        source_homes=request.sources.homes if request.sources is not None else (),
        kind_keys=request.kind_keys(),
    )


def every_word(input: KnowledgeSearchInput, words: list[str]) -> dict[str, Any]:
    """The filter of `match: "all"` on the query's words `words`, as the legs take it:
    every word, and those the query writes in a run of a script written without spaces
    (`joined_tokens`); none under `match: "any"`."""
    if input.match != "all":
        return {}
    return {"every_token": words, "every_joined": joined_tokens(input.query, words)}


def _link_docs(input: KnowledgeSearchInput) -> dict[str, Any]:
    """The documents `input`'s compiled link filters keep and leave out, as the legs
    take them. A filter sent and not compiled reads nothing rather than unfiltered."""
    links: LinkFilterTerms | None = input._links
    if links is None:
        return {"linked_docs": ()} if link_filtered(input) else {}
    return {"linked_docs": links.linked, "unlinked_docs": links.unlinked}


def _namespaces_search(
    input: KnowledgeSearchInput,
    embedder: Embedder,
    query_vec: list[float],
    pool: int,
    dropped: _Dropped,
    *,
    audience_cut: AudienceCut,
    checked: SearchPasses | None = None,
    left_out: ReadPlan | None = None,
    after: Position | None = None,
    literals: tuple[str, ...] = (),
    rewrite_vec: list[float],
    fusion: Fusion,
    preferred: Sequence[str] = (),
    source_homes: tuple[tuple[str, str], ...] = (),
    kind_keys: tuple[str, ...] = (),
    docset: DocSetFilter | None = None,
) -> Callable[[list[str]], Awaitable[list[tuple[str, list[ChunkHit]]]]]:
    """A search over several namespaces in the requested mode, one statement per leg
    whatever their number: the vector leg alone (semantic), the lexical leg alone
    (lexical), or in hybrid mode the vector, lexical and exact-key legs fused, with the
    literal leg over the query's identifiers `literals` (`literal_terms_for`) and the
    rewrite leg ranked by `rewrite_vec` (`rewrite_leg.resolve`) fused in, each pass by
    the search's `fusion`. The hits come back grouped per namespace, each one its
    source's head serves (`pg_serving.served_search`), and what is left out is counted in
    `dropped`. A fused search reads the rows of its lexical hits after that check, for
    the hits of the page alone (`LegPools.read`). Each leg fetches rows past the page for
    the preferences the search serves (`preferred`, `page_rows`). A search ordered by
    date reads after the position `after`, the one its cursor names, and records in
    `dropped` where its order statement stopped. `source_homes` keeps the documents of
    the sources a source filter selected, and `kind_keys` the chunks that hold one of
    the keys of its key kinds (`SearchRequest.kind_keys`), which the exact-key leg ranks
    ahead of the query's own keys. With `left_out`, a plan whose sources the
    request's per-item scope leaves out, each search counts the copies of theirs a pass
    over its legs would have served (`source_search.count_left_out`). Under an open
    tally its ranked statements count the chunks of the namespaces of `audience_cut` that
    rank ahead of the last row served, those of a search of several passes against the
    page its passes serve together (`coverage_tally.passes`), and cut namespaces it does
    not read mark the tally (`AudienceCut.uncounted`). `docset`: the request's document-set
    filter, its facet conditions among them (`SearchRequest.docset`); None takes its
    literal filter alone (`docset_of`)."""
    from server.knowledge.app import pg_serving, source_search
    from server.knowledge.app.search_legs import collect
    from server.knowledge.app.source_ranking import ordinary_families

    words = query_words(input)
    tokens = words if input.search_mode != "semantic" else []
    # The exact-key leg runs in hybrid mode, fused with the other two.
    keys = exact_keys.leg_keys(input.query, kind_keys) if input.search_mode == "hybrid" else []

    page_k = page_rows(input, pool, preferred=preferred)
    recent = input.order == "recent"
    if audience_cut.uncounted:
        coverage_tally.note_audience_uncounted()

    async def _ranked(namespaces: list[str], top_k: int) -> LegPools:
        base = scoped_query(
            input,
            namespaces,
            model=embedder.model_name,
            query_vec=query_vec,
            top_k=top_k,
            words=words,
            docset=docset,
            literals=literals,
            tokens=tokens,
            keys=keys,
            rewrite_vec=rewrite_vec,
            recent=recent,
            after=after if recent else None,
            source_homes=source_homes,
            kind_keys=kind_keys,
            audience_withheld=audience_cut.names if coverage_tally.counting() else (),
        )
        return await collect(
            base,
            input.search_mode,
            fusion=fusion,
            # The pass over a namespace's assigned sources ranks the pools again.
            pooled_rows=checked is not None,
        )

    async def _search(namespaces: list[str]) -> list[tuple[str, list[ChunkHit]]]:
        captured: list[LegPools] = []

        async def fetch(top_k: int) -> list[ChunkHit]:
            legs = await _ranked(namespaces, top_k)
            captured[:] = [legs]
            return await legs.ranked()

        hits, gone = await pg_serving.served_search(input.org, fetch, page_k, by_date=recent)
        # The rows of the fused page's lexical hits, read once the rule has judged it.
        hits, late = await captured[0].read(
            hits, functools.partial(pg_serving.keep_served_chunks, input.org)
        )
        dropped.count += gone + late
        if recent:
            hits = await _unanswered(input.org, captured[0], hits)
            cut_at = captured[0].cut_at
            dropped.ordinary = dropped.served = PageEdge(more=cut_at is not None, resume=cut_at)
        if left_out is not None:
            legs = captured[0]
            # A served pass is shadowed only by the ordinary heads it reads beside the copies.
            serving, _ = await legs.serving(hits)
            await source_search.count_left_out(
                left_out,
                legs.query,
                legs=tuple(legs.pools),
                ordinary=ordinary_families(serving),
            )
        if checked is not None:
            legs = captured[0]
            serving, fallback = await legs.serving(hits)
            dropped.count += len(hits) - len(fallback)
            hits = fallback
            await checked.collect(
                legs.query,
                serving,
                legs=tuple(legs.pools),
                fallback=hits,
                top_k=page_k,
                fusion=legs.fusion,
            )
        return _grouped(hits, namespaces)

    return _search


def _grouped(
    hits: Iterable[ChunkHit], namespaces: Iterable[str]
) -> list[tuple[str, list[ChunkHit]]]:
    """`hits` per namespace, in their order, then each of `namespaces`, those they were
    read from, that has none."""
    by_ns: dict[str, list[ChunkHit]] = {}
    for hit in hits:
        by_ns.setdefault(hit.namespace, []).append(hit)
    for ns in namespaces:
        by_ns.setdefault(ns, [])
    return list(by_ns.items())


async def _search_marked(
    input: KnowledgeSearchInput,
    namespaces: list[str],
    search: Callable[[list[str]], Awaitable[list[tuple[str, list[ChunkHit]]]]],
    checked: SearchPasses,
    dropped: _Dropped,
    *,
    literals: tuple[str, ...] = (),
) -> tuple[list[tuple[str, list[ChunkHit]]], list[tuple[str, list[ChunkHit]]], int]:
    from server.core.ch import set_query_tag
    from server.core.vectors.private_first import best_similarity, private_first_passes

    possible = [namespaces]
    if _private_first(input, literals) and len(namespaces) > 1:
        visibility = await namespace_visibility.visibility_map(input.org, namespaces)
        split = private_first_passes(input.namespace, namespaces, visibility)
        if split is not None:
            possible = [names for names in split if names]
    counts = []
    set_query_tag("knowledge.mirror.search_passes")
    for names in possible:
        before = dropped.count
        await search(names)
        counts.append(dropped.count - before)

    def selected(
        passes: list[list[RankedHit]],
    ) -> tuple[list[tuple[str, list[ChunkHit]]], int, int]:
        if len(passes) > 1:
            first = [(item.chunk.namespace, [item.chunk]) for item in passes[0]]
            if best_similarity(first, not_noise()) >= PRIVATE_HIT_THRESHOLD:
                passes = passes[:1]
        used = len(passes)
        rows = _grouped(
            (item.chunk for pool in passes for item in pool),
            (ns for names in possible[:used] for ns in names),
        )
        return rows, sum(counts[:used]), used

    finished = await checked.finish()
    final, dropped.count, used = selected(finished)
    checked.restrict_proofs(finished[:used])
    ordinary, ordinary_dropped, _ = selected(checked.ordinary())
    return final, ordinary, ordinary_dropped


def _private_first(input: KnowledgeSearchInput, literals: tuple[str, ...]) -> bool:
    """Whether an `all_mine` search reads the addressed and private namespaces first, and
    the public ones only when no hit of that pass answers the query. A search ordered by
    date has no similarity to end the first pass on. A `lifecycle` other than `include`
    could end it on an archived hit it then leaves out or ranks lower, so the public
    namespaces that replace an archived one would go unread. A search with literal terms
    (`literals`) could end it on a close hit that holds none of them, so a public
    document that holds one would go unread. Each reads every namespace in one pass."""
    return (
        input.namespace_scope == "all_mine"
        and input.order != "recent"
        and input.lifecycle == "include"
        and not literals
    )


async def _search_private_first(
    input: KnowledgeSearchInput,
    namespaces: list[str],
    search: Callable[[list[str]], Awaitable[list[tuple[str, list[ChunkHit]]]]],
    *,
    literals: tuple[str, ...] = (),
) -> list[tuple[str, list[ChunkHit]]]:
    from server.observability.otel import traced

    return await search_private_first(
        input.namespace,
        namespaces,
        search,
        visibility=(
            functools.partial(namespace_visibility.visibility_map, input.org)
            if _private_first(input, literals)
            else None
        ),
        threshold=PRIVATE_HIT_THRESHOLD,
        # A noise section near the query does not stand in for the public documents.
        may_end=not_noise(),
        span=functools.partial(traced, "ch.query.chunks", top_k=input.top_k),
    )


def _as_search_hits(
    results_per_ns: list[tuple[str, list[ChunkHit]]], *, literal: bool = False
) -> list[_SearchHit]:
    """The hits the legs ranked as a search serves them, each with its ref and how it
    matched: also `literal` when the request's literal string held for every hit."""
    # Imported here: `parked` reads documents through `parked_reads`, which imports this
    # module.
    from server.memory.app.loom_search import parked

    also = ("literal",) if literal else ()
    noting = parked.noting()
    all_hits: list[_SearchHit] = []
    for ns, hits in results_per_ns:
        for h in hits:
            # The revision this search read, for a receipt of a hit the answer keeps, under
            # the namespace that stores it with its label (a shadow row records its set).
            note_document(
                h.namespace or ns,
                h.source_uri,
                revision=h.revision,
                doc_version=h.doc_version,
                label_set_id=h.label_set_id,
                reach_removed=h.reach_removed,
            )
            ref = hit_ref(ns, h.source_uri, h.chunk_idx, h.doc_version)
            matched_by = ordered_matches((*h.matched, *also))
            if noting:
                # Where a cut parks the hit: its key, and a mirrored copy's stored row,
                # which its dump leaves out.
                parked.note(
                    "knowledge",
                    ref,
                    parked.chunk_ref(
                        ns, h.source_uri, h.chunk_idx, h.doc_version, h.revision, h.stored_at
                    ),
                )
            hit = _SearchHit(
                ref=ref,
                matched_by=matched_by,
                source_uri=h.source_uri,
                chunk_idx=h.chunk_idx,
                content=h.content,
                tags=h.tags,
                distance=h.distance,
                similarity=1.0 - h.distance,
                namespace=ns,
                ingested_at=h.ingested_at,
                section_path=list(h.section_path),
                section=h.section,
                lexical_score=h.lexical_score,
                # semantic-only hits rank by similarity; fused / lexical
                # hits carry the score their leg or the fusion assigned
                score=h.score if h.score else (1.0 - h.distance),
                agent=h.agent,
                session_id=h.session_id,
                source_class=h.source_class,
                author_kind=h.author_kind,
                revision=h.revision,
                format=h.format,
                block_type=h.block_type,
                locator=h.locator,
                keys_matched=list(h.keys_matched),
                noise=h.noise,
                hidden=h.hidden,
                hidden_spans=h.hidden_spans,
            )
            hit._context = h.context  # per hit: two versions of one chunk carry their own
            hit._stored_at = h.stored_at
            hit._char_start, hit._line_start = h.char_start, h.line_start
            hit._dated_at = h.dated_at
            hit._doc_version = h.doc_version
            all_hits.append(hit)
    return all_hits


def _newest_first(pages: list[list[_SearchHit]]) -> list[_SearchHit]:
    """One hit per document, newest first, of a search ordered by date. Each of `pages`
    is one namespace's hits in the order their statement gave them, so they are merged
    on the statement's key, not sorted again. A document's first hit is kept: the first
    matching chunk of the version dated latest among those the head check left in, which
    is not always the one written last where a document holds several live versions.
    Each live version took a row of the statement's page, so fewer than `top_k`
    documents can come out of a full page. Each is marked as unscored
    (`UNSCORED_SOURCE`)."""
    seen: set[tuple[str, str]] = set()
    out: list[_SearchHit] = []
    for hit in heapq.merge(*pages, key=_position, reverse=True):
        if (address := (hit.namespace, hit.source_uri)) not in seen:
            seen.add(address)
            hit.source = UNSCORED_SOURCE
            out.append(hit)
    return out


async def _narrow_spans(
    embedder: Embedder,
    query_vec: list[float],
    top: list[_SearchHit],
    *,
    proofs: SearchProofs | None = None,
) -> None:
    """The sentence window nearest the query, per hit, from one batched embed over every
    returned chunk's windows. Fail-open."""
    from server.observability.otel import traced

    try:
        from server.memory.app.spans import best_spans

        async def _embed_many(texts: list[str]) -> list[list[float]]:
            if proofs is not None:
                await proofs.check()
            # A sentence window is sized in characters, and a chunk stored under another
            # embedder or window setting can hold one past this embedder's limit.
            vectors = list(
                await embedder.embed_many(await fit_inputs(embedder, texts, path="span"))
            )
            if proofs is not None:
                await proofs.check()
            return vectors

        # The windows are the hits' text: the call is judged by the namespace storing each
        # hit, a mirror's included, as the rerank is.
        with (
            traced("embed.compute.spans", n=len(top)),
            endpoint_posture.carrying(hit_documents.stored_at(h)[0] for h in top),
        ):
            spans = await best_spans(query_vec, [h.content for h in top], _embed_many)
        for hit, sp in zip(top, spans, strict=False):
            if sp is not None:
                hit.span, hit.span_start, hit.span_end = sp.text, sp.start, sp.end
                hit.span_similarity = sp.similarity
    except LostCorpus:
        raise
    except Exception as e:  # noqa: BLE001 — the chunk is still the answer
        degradations.partial("knowledge", "spans_unnarrowed", e)
        log.debug("knowledge.search span narrowing skipped: %s", e)


def _collapse_by_section(hits: list[_SearchHit]) -> list[_SearchHit]:
    """One hit per (namespace, document, section), best-ranked first, with the
    number of folded siblings on the survivor. Hits with no section path are
    left alone: a headless document's windows are distinct units."""
    seen: dict[tuple[str, str, tuple[str, ...]], _SearchHit] = {}
    out: list[_SearchHit] = []
    for h in hits:
        if not h.section_path:
            out.append(h)
            continue
        key = (h.namespace, h.source_uri, tuple(h.section_path))
        survivor = seen.get(key)
        if survivor is None:
            seen[key] = h
            out.append(h)
        else:
            survivor.siblings_folded += 1
    return out
