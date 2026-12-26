"""knowledge.search's legs over `loom.chunks`: the vector leg, the BM25 lexical leg,
the exact-key leg, the literal leg and the rewrite leg, each under the same filters
(tags required and excluded, recency, the document's date, URI prefix, session, class,
format, block type, every word of the query, a literal string, the documents a link
filter keeps or leaves out), and their weighted reciprocal-rank fusion, the literal
leg's matches first. A search ordered by date runs the lexical leg alone, newest
document first. The vector leg ranks each namespace by its method, through a verified
vector index, its clusters or its coded copy where the read plan says one serves the
request (`vector_index_read`).
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol, TypedDict, get_args

from server.core import ch_params, label_scope, leg_work, naming, ttl_cache
from server.core.background import gather_or_cancel
from server.core.ch import query_step_tag, set_query_tag, stops_when_cut
from server.core.datetimes import parse_iso_dt
from server.core.past_time import bound_time
from server.core.repo_base import _default_client
from server.core.tag_sql import exact_tag_filter, tag_where
from server.core.vectors.index import domain as vi
from server.core.vectors.index.methods import Scan
from server.core.vectors.search_settings import vector_search_settings
from server.knowledge.app import copy_freshness, coverage_tally
from server.knowledge.domain import source_fields
from server.knowledge.domain.assigned_source import counted_columns
from server.knowledge.domain.chunk_metadata import read_structure
from server.knowledge.domain.date_range import DateRange
from server.knowledge.domain.docset import DocSetFilter, docset_sql, literal_any
from server.knowledge.domain.live_chunks import (
    live_chunk_at_sql,
    live_chunk_sql,
    live_copy_at_sql,
    live_copy_sql,
)
from server.knowledge.domain.search_cursor import Position
from server.knowledge.domain.search_order import newest_first
from server.knowledge.domain.vector_index import CANDIDATE_SPARE_KEYS, nearest_unretired
from server.knowledge.store import documents, lexical, source_candidates
from server.knowledge.store import vector_copy as copy_repo
from server.memory.domain.provenance import fenced_class
from server.observability import degradations

if TYPE_CHECKING:
    from server.knowledge.app.vector_index_read import ClusteredPage, GraphPage, Plan


class _CHClient(Protocol):
    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = ...,
        *,
        settings: dict[str, Any] | None = ...,
    ) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class HybridSearchQuery:
    org: str
    # Every namespace the statement reads, in one `namespace IN` range set.
    namespaces: tuple[str, ...]
    embedding_model: str
    query_vec: list[float]
    top_k: int
    tags: list[str] = field(default_factory=list)
    # Every one of `tags` must be on the chunk, not any one.
    tags_every: bool = False
    # No chunk carrying any one of these tags; empty leaves none out.
    exclude_tags: list[str] = field(default_factory=list)
    # Only chunks whose text was written in the last this many seconds (`ingested_at`).
    since_seconds: int | None = None
    # Only chunks of documents dated inside the range (`dated_at`); None = any date.
    dated: DateRange | None = None
    # The source kinds whose documents `dated` compares by their creation time (a meeting's
    # start), each other document by `dated_at`, as is a document of these kinds that
    # records no creation time; empty compares every document by `dated_at`.
    created_kinds: tuple[str, ...] = ()
    # Only chunks of documents created inside the range (`source_created_at` in the
    # document's metadata), and those that record no creation time, which the render
    # leaves out and counts once the caller's access admitted them; None = any time.
    created: DateRange | None = None
    # Only chunks of documents of the sources a source filter selected: those in one of
    # these namespaces carrying its tag, (namespace, `source:<name>`) or in a mirror
    # (mirror, `source-id:<id>`); empty = no such filter.
    source_homes: tuple[tuple[str, str], ...] = ()
    # Only chunks holding one of these keys: the source filter's key kinds with the
    # query's terms (`exact_keys.kind_keys`), bound as `kind_keys`, never as the
    # exact-key leg's `query_keys`; empty = no such filter.
    kind_keys: tuple[str, ...] = ()
    # Directory scope: keep chunks whose source_uri starts with any of these prefixes.
    # `source_uri` is the sort-key column after embedding_model, so each prefix is a
    # primary-key range, not a scan.
    uri_prefixes: list[str] = field(default_factory=list)
    # Only chunks of documents written in these sessions / of these classes; empty = all.
    session_ids: list[str] = field(default_factory=list)
    source_classes: list[str] = field(default_factory=list)
    # Only chunks written as these document formats (`sql`, `markdown`, ...; '' for text
    # a caller extracted) / of these block types (`sql_statement`, `toml_key`, ...).
    formats: list[str] = field(default_factory=list)
    block_types: list[str] = field(default_factory=list)
    # Exact-key leg input: the query's candidate keys; empty = no exact-key leg.
    keys: list[str] = field(default_factory=list)
    # Lexical leg inputs; empty tokens = no lexical leg.
    tokens: list[str] = field(default_factory=list)
    idfs: list[float] = field(default_factory=list)
    avgdl: float = 0.0
    # Only chunks whose text or context holds every one of these words (`match: "all"`),
    # in every leg; empty = no such filter.
    every_token: list[str] = field(default_factory=list)
    # Of `every_token`, the words the query writes in a run of a script written without
    # spaces (`search_match.joined_tokens`): each is looked up among a chunk's words.
    every_joined: tuple[str, ...] = ()
    # Only chunks the document-set filter keeps by their text (a literal string, in any
    # case or as a whole identifier), in every leg; the default keeps every chunk.
    docset: DocSetFilter = DocSetFilter()
    # Only chunks of these documents, `(namespace, source_uri)` as stored: those a
    # `linked_to` filter reaches (`link_filters`); () keeps none; None = no such filter.
    # Not on `docset`: a list of documents is bound across several parameters
    # (`ch_params`), which the pure document-set filter cannot import.
    linked_docs: tuple[tuple[str, str], ...] | None = None
    # No chunk of these documents: those a `not_linked` filter found holding a link;
    # empty = no such filter.
    unlinked_docs: tuple[tuple[str, str], ...] = ()
    # The literal leg's terms, each matched as a whole identifier (`literal_terms`); set
    # in process by a fused search under `literal: "auto"`, no operation carries it.
    # Empty = no literal leg.
    literals: tuple[str, ...] = ()
    # This statement is the literal leg's: only chunks holding one of `literals`.
    literal_leg: bool = False
    # The rewrite leg's vector: the query and a model's hypothetical answer to it,
    # embedded together (`rewrite: "on"`); a fused search ranks it as a vector leg of its
    # own. Set in process, by a search whose rewrite ran; no operation carries it. Empty
    # = no rewrite leg.
    rewrite_vec: list[float] = field(default_factory=list)
    # In the rewrite leg's statement (`rewrite_query`), which ranks by `query_vec`, the
    # rewrite's: the query's vector, which each hit's distance is also measured from
    # (`ChunkHit.query_distance`). Empty in every other statement.
    measured_from: list[float] = field(default_factory=list)
    # The lexical leg orders by the document's date, newest first, one row per document
    # version, in place of BM25 (`order: "recent"`): it reads no statistics and no vector.
    recent: bool = False
    # The position a later page of a search ordered by date continues from (its
    # `cursor`): only documents that sort after it are read. None reads the first page.
    after: Position | None = None
    # A search ordered by date with neither a word nor a literal: every chunk its filters
    # keep is listed, with no text term.
    list_all: bool = False
    # Only chunks of documents written for no one user (`user_id` is '-'). Set in
    # process, by a read made for the namespace and not for a caller; no operation
    # carries it.
    shared_only: bool = False
    # Rank the vector leg by the exact scan of every namespace, whatever its method.
    brute_force: bool = False
    # A search at a past record time: the stamp bound the legs read the chunks live at,
    # in the one namespace of `namespaces`. None reads the chunks live now.
    record_ns: int | None = None
    # The lexical leg ranks without reading rows: its hits are keys and scores
    # (`ChunkHit.unread`), and the rows of the fused page are read once it is known
    # (`search_legs.LegPools.read`). Set in process, by a fused search; no operation
    # carries it.
    rows_after_fusion: bool = False
    # Also chunks whose text the original hid; a person's read only. Default reads
    # leave them out in the scope every leg reads (`_common_where`).
    include_hidden: bool = False
    # The namespaces the request's audience cut, each one the caller reads, whose chunks
    # ahead of the last row served are counted under `audience` and none served: the
    # ranked text, date and literal statements take them in beside `namespaces`
    # (`_held_where`), a keyword ranking from postings counts them in a statement beside
    # it (`lexical_leg._cut_rows`), and the vector leg ranks them in a read of their own,
    # through their index or by a scan (`_cut_nearest`). Set in process, by a search
    # whose answer counts; no operation carries it.
    audience_withheld: tuple[str, ...] = ()


@dataclass(frozen=True)
class ChunkHit:
    namespace: str
    source_uri: str
    chunk_idx: int
    content: str
    tags: list[str]
    distance: float
    # The version the chunk was written at: which write inserted it (`pg_serving`).
    doc_version: int = 0
    # Heading breadcrumb from chunk_metadata; () when the document had no headings.
    section_path: tuple[str, ...] = ()
    # Lexical leg: raw BM25 over the query tokens, and the fused ranking score (the
    # weighted reciprocal ranks of the legs, `fuse_rrf`). In semantic mode `score` is the
    # similarity; in lexical mode the BM25 value.
    lexical_score: float = 0.0
    score: float = 0.0
    # When the chunk's document was written; None from a source without it.
    ingested_at: datetime | None = None
    # The document's provenance: the agent and session that wrote it, the class its text
    # is read by (`_provenance`; '' on a hit that carries no row's text), and who wrote
    # the chunk's text ('' unknown, person, bot or agent).
    agent: str = "-"
    session_id: str = "-"
    source_class: str = ""
    author_kind: str = ""
    # The chunk's stored context (title, description, breadcrumb), for a reranker.
    context: str = ""
    # The document revision and format the chunk was written as; for an extracted
    # file's chunk, its blocks' type and where it sits in the source (lines, a key
    # path, ...). 0, '', '' and None when the chunk records none.
    revision: int = 0
    format: str = ""
    block_type: str = ""
    locator: dict[str, Any] | None = None
    # The query's keys this chunk defines or reads (the exact-key leg).
    keys_matched: tuple[str, ...] = ()
    # The chunk's section is labelled noise (`section_value`).
    noise: bool = False
    # A mirrored chunk's stored document, `(mirror, source_uri)`, kept when the hit is
    # renamed to its original namespace and address; None for any other chunk.
    stored_at: tuple[str, str] | None = None
    # The document's date (`dated_at`), on a hit of a search ordered by date; else None.
    dated_at: datetime | None = None
    # A lexical hit of a fused search whose row is not read: it holds its key and its
    # scores, no text, and an infinite distance unless a tie needed the exact one.
    unread: bool = False
    # Why the original hid the chunk's text (`hidden_text.REASONS`); '' for none.
    hidden: str = ""
    # The passages of the chunk's document reads leave out, and the tag-character runs
    # removed from it (`ChunkStructure.hidden_spans`).
    hidden_spans: int = 0
    # Where the chunk's text starts in its document's text, -1 when its metadata records
    # no `char_start`; and the line it starts on, None when it records no `line_start`.
    char_start: int = -1
    line_start: int | None = None
    # How the legs that ranked the chunk matched it (`MatchedBy` values): `words` for the
    # lexical leg, `meaning` for the vector leg, `key` for the exact-key leg, `literal`
    # for the literal leg, `filter` for a listing by date with no word and no literal.
    matched: tuple[str, ...] = ()
    # A hit of the rewrite leg, whose `distance` is from the rewrite's vector and orders
    # its leg: its distance from the query, which fusion serves (`fuse_rrf`). None for
    # every other leg's, whose `distance` is the query's.
    query_distance: float | None = None
    # The chunk's label columns, None from a statement that did not select them: what the
    # read's record of a served hit takes (`note_document`).
    label_set_id: int | None = None
    reach_removed: tuple[str, ...] | None = None

    @property
    def section(self) -> str:
        return " > ".join(self.section_path)


# What a hit's place in each leg says matched it (`ChunkHit.matched`), in the order
# fusion merges the legs' rows and adds their terms up.
_LEG_MATCH: dict[source_candidates.Leg, str] = {
    "literal": "literal",
    "semantic": "meaning",
    "lexical": "words",
    "keys": "key",
    "rewrite": "meaning",
}


def key_of(hit: ChunkHit) -> source_candidates.VersionKey:
    """A hit's chunk key, its address and version: the key its row is read at."""
    return (hit.namespace, hit.source_uri, hit.chunk_idx, hit.doc_version)


def fused_order(hit: ChunkHit) -> tuple[bool, float, float, str, str, int, int]:
    """The order of a fused list: the literal leg's matches first, then score descending,
    then distance, then the chunk key."""
    return ("literal" not in hit.matched, -hit.score, hit.distance, *key_of(hit))


def fuse_rrf(
    pools: Mapping[source_candidates.Leg, list[ChunkHit]],
    *,
    top_k: int,
    weights: Mapping[str, float],
    k: float,
) -> list[ChunkHit]:
    """Weighted reciprocal-rank fusion over the union of the pools: a hit scores, for
    each leg that holds it, `weights[leg] / (k + rank)`, its rank in that leg from 1.
    The lexical term counts only for a hit whose lexical score is above 0, and a hit one
    leg holds takes that leg's term alone. The literal leg's matches come first
    (`fused_order`); ties break on distance, then on the chunk key, so the order is a
    function of the inputs. A chunk is keyed by its version too, so two versions read as
    live stay two candidates for the check that keeps one (`pg_serving`), not one merged
    from both. A lexical hit ranked without its row (`ChunkHit.unread`) that another leg
    returns takes that leg's row; one no other leg returns stays unread, after the read
    hits of its score. Every hit keeps a distance from the query: a hit of the rewrite
    leg, which ranked by another vector, its `query_distance`. The legs merge and add up
    in one fixed order (`_LEG_MATCH`), whatever the order of `pools`."""
    legs = [leg for leg in _LEG_MATCH if leg in pools]
    by_key: dict[source_candidates.VersionKey, ChunkHit] = {}
    for leg in legs:
        for h in pools[leg]:
            if h.query_distance is not None:
                h = dataclasses.replace(h, distance=h.query_distance, query_distance=None)
            key = key_of(h)
            prev = by_key.get(key)
            if prev is None:
                by_key[key] = h
                continue
            # Merge: keep the smaller distance and the larger leg scores.
            by_key[key] = dataclasses.replace(
                prev if h.unread else h,
                distance=min(prev.distance, h.distance),
                section_path=prev.section_path or h.section_path,
                lexical_score=max(prev.lexical_score, h.lexical_score),
                ingested_at=prev.ingested_at or h.ingested_at,
                keys_matched=prev.keys_matched or h.keys_matched,
            )
    # Each leg present, with its weight and its ranks.
    ranked = [
        (leg, _LEG_MATCH[leg], weights[leg], {key_of(h): r for r, h in enumerate(pools[leg], 1)})
        for leg in legs
    ]
    fused: list[ChunkHit] = []
    for key, h in by_key.items():
        score = 0.0
        matched: list[str] = []
        for leg, match, weight, ranks in ranked:
            rank = ranks.get(key)
            if rank is None or (leg == "lexical" and h.lexical_score <= 0):
                continue
            score += weight / (k + rank)
            if match not in matched:
                matched.append(match)
        fused.append(dataclasses.replace(h, score=score, matched=tuple(matched)))
    fused.sort(key=fused_order)
    return fused[:top_k]


def one_leg(leg: source_candidates.Leg, hits: list[ChunkHit]) -> list[ChunkHit]:
    """`hits`, one leg's page served unfused, each marked with what the leg matched; a
    leg that names no match kind (one ordered by date, whose reads mark their hits with
    `recent_match`) leaves them as they are."""
    match = _LEG_MATCH.get(leg)
    return [dataclasses.replace(h, matched=(match,)) for h in hits] if match else hits


def recent_match(q: HybridSearchQuery) -> tuple[str, ...]:
    """What matched each hit of a search ordered by date: a query word; with no word the
    literal alone, which the served hit names (`_as_search_hits`); and in a listing
    (`q.list_all`) the filters alone."""
    if q.tokens:
        return ("words",)
    return ("filter",) if q.list_all else ()


def _structure(row: dict[str, Any]) -> dict[str, Any]:
    """The ChunkHit fields of a chunk row beyond its key and provenance: what its
    metadata records (`read_structure`) and why the original hid its text."""
    meta = read_structure(row.get("chunk_metadata"))
    return {
        "char_start": meta.start,
        "line_start": meta.line_start,
        "section_path": meta.section_path,
        "revision": meta.revision,
        "format": meta.format,
        "block_type": meta.block_type,
        "locator": meta.locator,
        "noise": meta.noise,
        "hidden": str(row.get("hidden_reason") or ""),
        "hidden_spans": meta.hidden_spans,
    }


async def hybrid_search(
    q: HybridSearchQuery,
    *,
    ch: _CHClient | None = None,
    record: bool = True,
) -> list[ChunkHit]:
    """The vector leg: the top-K chunks by cosine distance ascending, under the
    request's filters. Each namespace is ranked as the read plan says
    (`vector_index_read.plan`): through its graph, its clusters or its complete copy, or
    by its scan (`_scan`), exact or codes first, which ranks a complete copy's rows, one
    read per path, all at once; their lists merge by distance, which every path computes
    exactly from the same stored values. No index, cluster or copy holds a shadow's
    chunks (`vector_copy.holds`), and their statements name none, so the readable shadows
    of the namespaces read through them are scanned beside them (`_shadow_scans`), each
    chunk once, by the scan those namespaces fall to. A graph, clustered or copy read
    that fails or cannot fill its page is answered by the scan of its namespaces, their
    shadows included. What ranked the leg is recorded for the request
    (`vector_index_read.record`), unless `record` is False, and what its statements read
    (`record_leg`), which names the leg's tier.

    The namespaces the request's audience cut (`q.audience_withheld`) are ranked beside,
    in a read of their own that serves none of their rows (`_cut_nearest`), and those
    at or nearer than the page's last hit are counted (`coverage_tally.rank_withheld`):
    the namespaces of the page keep their index. That read starts only when the
    ClickHouse pool has a free slot for each statement it sends at once (`_cut_slots`),
    and the page waits for it `coverage_tally.COUNT_WAIT_S` at most once it is read. A
    read not sent, or one that fails or runs past that wait, which stops it, leaves the
    page served, is noted `knowledge: audience_uncounted` and marks the tally
    (`coverage_tally.count_beside`).
    """
    # Imported here: the index read's module reads this one's query, hit and filters.
    from server.knowledge.app import vector_index_read

    with leg_work.search_leg(_leg(q, "knowledge_vector")) as work:
        hits = await _ranked_by_vector(q, ch or _default_client(), record)
    leg_work.record_rescore_bytes(work)
    vector_index_read.record_leg(work)
    return hits


def _leg(q: HybridSearchQuery, plain: leg_work.SearchLeg) -> leg_work.SearchLeg:
    """The leg the statements of `q` serve: `knowledge_literal` under a literal predicate
    (`contains`, every word), which decides what they read, else `plain`."""
    literal = bool(q.every_token) or q.docset.contains is not None
    return "knowledge_literal" if literal else plain


async def _ranked_by_vector(q: HybridSearchQuery, ch: _CHClient, record: bool) -> list[ChunkHit]:
    """`hybrid_search`'s reads: its page, and the audience cut's count beside it."""
    if not q.audience_withheld:
        return await _vector_page(q, ch, record)
    page, cut = await coverage_tally.count_beside(
        _vector_page(dataclasses.replace(q, audience_withheld=()), ch, record),
        functools.partial(_cut_nearest, q, ch),
        provider="knowledge",
        slots=await _cut_slots(q),
    )
    if cut is not None:
        # The nearer ranks first: each key is the distance negated.
        coverage_tally.rank_withheld(
            "semantic",
            q.namespaces,
            [((h.namespace, h.source_uri), -h.distance) for h in cut],
            [-h.distance for h in page],
            int(q.top_k),
        )
    return page


async def _vector_page(q: HybridSearchQuery, ch: _CHClient, record: bool) -> list[ChunkHit]:
    """`hybrid_search`'s page over `q.namespaces`, its ranking recorded when `record`."""
    # Imported here: the index read's module reads this one's query, hit and filters.
    from server.knowledge.app import vector_index_read

    plan = await vector_index_read.plan(q, ch)
    hits, plan, clamped = await _merged(
        q,
        ch,
        plan,
        vector_index_read.page,
        _scan,
        vector_index_read.ivf_page,
        vector_index_read.copy_page,
    )
    if record:
        vector_index_read.record(plan, clamped)
    return hits


async def _merged(
    q: HybridSearchQuery,
    ch: _CHClient,
    plan: Plan,
    through: Callable[..., Awaitable[GraphPage]],
    scan: Callable[..., Awaitable[list[ChunkHit]]],
    clustered: Callable[..., Awaitable[ClusteredPage]] | None = None,
    copied: Callable[..., Awaitable[list[ChunkHit] | None]] | None = None,
) -> tuple[list[ChunkHit], Plan, dict[str, tuple[int, int]]]:
    """The `q.top_k` chunks of `q.namespaces` nearest the query: those of the namespaces
    `plan` reads through their graph ranked by `through` (`vector_index_read.page`),
    those it reads through their clusters by `clustered` (`vector_index_read.ivf_page`),
    those it reads through their complete copy by `copied`, codes first and at full
    precision (`vector_index_read.copy_page`), the readable shadows of those three by
    `scan` (`_shadow_scans`), the others by `scan`, one scan per scan method, all at once,
    merged by distance; without `clustered` or `copied`, `scan` ranks those namespaces
    too. A graph, clustered or copy read that fails or cannot fill its page is answered by
    `scan` of its namespaces, their shadows included; the plan returned says so
    (`Plan.failed`), beside the probes asked for and read of each namespace whose
    clustered read was clamped."""
    plan = plan.scanned(clusters=clustered is None, copies=copied is None)
    coded, exact = plan.copied(exact=False), plan.copied(exact=True)
    found, read, by_codes, by_exact, scanned, apart = await asyncio.gather(
        through(q, plan, ch) if plan.graph() else _no_graph(),
        clustered(q, plan.clustered(), ch) if clustered is not None else _no_page(),
        copied(q, coded, ch, exact=False) if copied is not None and coded else _no_hits(),
        copied(q, exact, ch, exact=True) if copied is not None and exact else _no_hits(),
        _scans(q, ch, plan, scan),
        _shadow_scans(q, ch, plan, scan),
    )
    # The namespaces the graph, clustered and copy reads left to the scan, each with why.
    fell = dict(found.fell)
    if read.hits is None:
        fell |= dict.fromkeys(plan.clustered(), vi.SKIP_FAILED)
    if by_codes is None:
        fell |= dict.fromkeys(coded, vi.SKIP_FAILED)
    if by_exact is None:
        fell |= dict.fromkeys(exact, vi.SKIP_FAILED)
    plan = plan.failed(fell)
    hits = [*found.hits, *(read.hits or ()), *(by_codes or ()), *(by_exact or ()), *scanned]
    # The scan of a namespace left to it reads its shadows again.
    hits += [h for h in apart if naming.target_of(h.namespace) not in fell]
    if fell:
        late = dataclasses.replace(plan, legs=tuple(g for g in plan.legs if g.namespace in fell))
        hits += await _scans(q, ch, late, scan)
    return _nearest(hits, int(q.top_k)), plan, read.clamped


async def _no_hits() -> list[ChunkHit]:
    return []


async def _no_graph() -> GraphPage:
    # Imported here: the index read's module reads this one's query, hit and filters.
    from server.knowledge.app import vector_index_read

    return vector_index_read.GraphPage([], {})


async def _no_page() -> ClusteredPage:
    # Imported here: the index read's module reads this one's query, hit and filters.
    from server.knowledge.app import vector_index_read

    return vector_index_read.ClusteredPage([], {})


async def _scans(
    q: HybridSearchQuery,
    ch: _CHClient,
    plan: Plan,
    scan: Callable[..., Awaitable[list[ChunkHit]]],
) -> list[ChunkHit]:
    """`scan` of the namespaces `plan` ranks by a scan, one per scan method, at full
    precision for `exact`, all at once."""
    pages = await asyncio.gather(
        *(
            scan(dataclasses.replace(q, namespaces=names), ch, exact=method == "exact")
            for method, names in plan.by_method().items()
        )
    )
    return [hit for page in pages for hit in page]


# The scans one read plan sends, one per scan method (`Plan.by_method`).
_SCAN_METHODS = len(get_args(Scan))


async def _cut_slots(q: HybridSearchQuery) -> int:
    """The statements `_cut_nearest` sends at once at most, by what the request shows
    before its plan: the graph reads of the cut namespaces read through an index
    (`vector_index_read.page_reads`), more when label removals narrow them, beside one
    scan for each scan method, whose ranking of complete copies reads its keys in as many
    statements at once as a page's keyed read (`_held`) beside the scan of their readable
    shadows, and the scan of the readable shadows of those read through an index, which is
    one: the read plans no copy and reads no clusters, so every namespace it routes falls
    to the class's scan. Its plan's counts, before them, send fewer. The label scope is
    the one the plan reads, loaded once for the request."""
    # Imported here: the index read's module reads this one's query, hit and filters.
    from server.knowledge.app import vector_index_read

    cut = dataclasses.replace(q, namespaces=q.audience_withheld, audience_withheld=())
    removals = (await label_scope.scope(q.org, cut.namespaces)).narrows
    scans = _SCAN_METHODS * (source_candidates.keyed_reads(int(q.top_k)) + 1)
    return vector_index_read.page_reads(cut, removals=removals) + scans + 1


async def _cut_nearest(q: HybridSearchQuery, ch: _CHClient) -> list[ChunkHit]:
    """The `q.top_k` chunks of the namespaces the request's audience cut nearest the query,
    under the request's scope and filters whatever the state of their copies
    (`cut_where`), each its key and distance alone (`cut_hit`). They are ranked as the
    namespaces of the page are: through the graph of each the read plan reads so
    (`vector_index_read.plan`), by the scan elsewhere (`_cut_scan`), which ranks a
    complete copy's rows, a namespace the page reads through its clusters or its coded
    copy among them, so no copy is planned for it. The read runs under the request's
    query tag with a step of its own (`query_step_tag`), is recorded nowhere and keeps
    its notes: no row of the answer comes from it. Its statements name the vector leg,
    whose CPU they spend, in a run of their own that no report keeps, so they leave the
    leg's tier to the reads that rank the page. They stop when its task is cancelled
    (`stops_when_cut`)."""
    # Imported here: the index read's module reads this one's query, hit and filters.
    from server.knowledge.app import vector_index_read

    cut = dataclasses.replace(q, namespaces=q.audience_withheld, audience_withheld=())
    with (
        query_step_tag("audience_count"),
        degradations.scoped(),
        stops_when_cut(),
        leg_work.search_leg(_leg(q, "knowledge_vector")),
    ):
        plan = await vector_index_read.plan(cut, ch, copies=False)
        through = functools.partial(vector_index_read.page, keys_only=True)
        hits, _plan, _clamped = await _merged(cut, ch, plan, through, _cut_scan)
        return hits


async def _cut_scan(
    q: HybridSearchQuery,
    ch: _CHClient,
    *,
    exact: bool = False,
    shadows_only: bool = False,
) -> list[ChunkHit]:
    """The scan of `_cut_nearest`: the `q.top_k` chunks of `q.namespaces` nearest the
    query under `cut_where`, at full precision alone when `exact`, ranked from their coded
    copies as `_scan` ranks them, their readable shadows scanned beside, their keys and
    distances alone. `shadows_only`: the namespaces' readable shadows alone, whose chunks
    keep their own vectors."""
    where, params = await cut_where(q, shadows_only=shadows_only)
    if not shadows_only:
        copy_scope, keyed = await _copy_where(q, params)
        # `gather_or_cancel` takes awaitables of one type: the results are typed here instead.
        reads: tuple[Awaitable[Any], ...] = (
            _nearest_in_copy(
                where,
                params,
                copy_scope=copy_scope,
                keyed=keyed,
                limit=int(q.top_k),
                exact=exact,
                ch=ch,
            ),
            _shadow_scan(q, ch, _cut_scan, exact=exact),
        )
        ranked: list[dict[str, Any]]
        shadows: list[ChunkHit]
        ranked, shadows = await gather_or_cancel(*reads)
        hits = [cut_hit(r, float(r["distance"])) for r in ranked]
        return _nearest([*hits, *shadows], int(q.top_k))
    sql = f"""
        SELECT
            namespace,
            source_uri,
            chunk_idx,
            doc_version,
            cosineDistance(embedding, {{q:Array(Float32)}}) AS distance
        FROM loom.chunks
        WHERE {" AND ".join(where)}
        ORDER BY distance ASC
        LIMIT {{top_k:UInt32}}
        {
        vector_search_settings(
            limit=int(q.top_k), quantized=False if exact else None, table="loom.chunks"
        )
    }
    """
    rows = await ch.query_all(sql, params=params, **lexical.text_index_settings(where))
    return [cut_hit(r, float(r["distance"])) for r in rows]


async def cut_where(
    q: HybridSearchQuery, *, shadows_only: bool = False
) -> tuple[list[str], dict[str, Any]]:
    """The scope of every statement of `_cut_nearest` over `q.namespaces`, those the
    request's audience cut: the request's scope and filters, whatever the state of their
    copies, since each row is counted and none served. No copy stamp is read for it.
    `shadows_only`: the namespaces' readable shadows alone."""
    return await _common_where(q, shadows_only=shadows_only)


def cut_hit(row: dict[str, Any], distance: float) -> ChunkHit:
    """A chunk of a namespace the request's audience cut, ranked to be counted and never
    served: its key and its distance from the query, no text."""
    return ChunkHit(
        namespace=row["namespace"],
        source_uri=row["source_uri"],
        chunk_idx=int(row["chunk_idx"]),
        doc_version=int(row["doc_version"]),
        content="",
        tags=[],
        distance=distance,
    )


async def _shadow_scans(
    q: HybridSearchQuery,
    ch: _CHClient,
    plan: Plan,
    scan: Callable[..., Awaitable[list[ChunkHit]]],
) -> list[ChunkHit]:
    """`_shadow_scan` of the namespaces `plan` reads other than by a scan, one scan per
    scan method those namespaces fall to when their read gives no page (`Plan.routed`),
    all at once: a shadow is ranked at the precision its namespace's scan reads it at,
    whether the namespace's index, clusters or copy serve or not."""
    pages = await asyncio.gather(
        *(
            _shadow_scan(
                dataclasses.replace(q, namespaces=names), ch, scan, exact=method == "exact"
            )
            for method, names in plan.routed().items()
        )
    )
    return [hit for page in pages for hit in page]


async def _shadow_scan(
    q: HybridSearchQuery,
    ch: _CHClient,
    scan: Callable[..., Awaitable[list[ChunkHit]]],
    *,
    exact: bool,
) -> list[ChunkHit]:
    """`scan` of the readable shadows of `q.namespaces` and of those its audience cut
    alone, at full precision alone when `exact`, none of whose chunks an index, cluster or
    copy holds; no statement when the request reads none."""
    if not await _reads_shadows(q):
        return []
    return await scan(q, ch, exact=exact, shadows_only=True)


async def _reads_shadows(q: HybridSearchQuery) -> bool:
    """Whether the request reads a derived shadow of `q.namespaces` or of those its
    audience cut."""
    names = _with_cut(q).namespaces
    return bool(label_scope.reads_shadows(await label_scope.scope(q.org, names), names))


async def literal_scan(q: HybridSearchQuery, *, ch: _CHClient | None = None) -> list[ChunkHit]:
    """The literal leg: the chunks holding one of `q.literals` as a whole identifier,
    nearest first, `q.top_k` of them. The scan (`_scan`), which ranks a complete copy's
    rows, under that predicate, which the text index prunes (`docset.literal_tokens`): no
    vector index is read, nor its ranking recorded. Its matches can lead the answer, so
    its statements' time names the tier with the vector leg's (`record_leg`). A failure
    drops the leg, names it in `degraded` and keeps the search. [] without terms, before
    any statement."""
    # Imported here: the index read's module reads this one's query, hit and filters.
    from server.knowledge.app import vector_index_read

    if not q.literals:
        return []
    set_query_tag("knowledge.search.literal")
    try:
        with leg_work.search_leg("knowledge_literal") as work:
            hits = await _scan(dataclasses.replace(q, literal_leg=True), ch or _default_client())
    except Exception as e:  # noqa: BLE001 — an additive leg never fails the search
        literal_dropped(e)
        return []
    vector_index_read.record_leg(work)
    return hits


def literal_dropped(reason: object = "") -> None:
    """Record that a literal leg failed and its search went on without it:
    `knowledge: literal_dropped` in `degraded`, with `reason` (the error, '' for none),
    and the flag in the search's leg report (`lexical_leg.Report.literal_dropped`), which
    the documents leg names."""
    # Imported here: the report's module reads this one's query and hit.
    from server.knowledge.app import lexical_leg

    degradations.partial("knowledge", "literal_dropped", reason)
    lexical_leg.note_literal_dropped()


# The note in `degraded` of a rewrite leg its search went on without, wherever it failed:
# the model's answer, its embedding or the leg's statement.
REWRITE_DROPPED = "rewrite_dropped"


def rewrite_query(q: HybridSearchQuery) -> HybridSearchQuery:
    """The rewrite leg's statement of `q`: ranked by `q.rewrite_vec`, each hit's distance
    from the query measured beside (`measured_from`). It reads none of the namespaces the
    request's audience cut: the vector leg beside it counts them."""
    return dataclasses.replace(
        q, query_vec=q.rewrite_vec, measured_from=q.query_vec, audience_withheld=()
    )


async def rewrite_search(q: HybridSearchQuery, *, ch: _CHClient | None = None) -> list[ChunkHit]:
    """The rewrite leg: the vector leg ranked by `q.rewrite_vec` (`rewrite_query`). Its
    read records no ranking in the request's report, which the vector leg it runs beside
    fills: the answer names how that leg ranked, whichever of the two ends last. Its
    statements rank the answer too, so their time names the tier with that leg's. An
    additive leg, as the literal one: a failure drops it, names it in `degraded` and
    keeps the search (`rewrite_dropped`). [] without a rewrite vector, before any
    statement."""
    if not q.rewrite_vec:
        return []
    set_query_tag("knowledge.search.rewrite")
    try:
        return await hybrid_search(rewrite_query(q), ch=ch, record=False)
    except Exception as e:  # noqa: BLE001 — an additive leg never fails the search
        rewrite_dropped(e)
        return []


def rewrite_dropped(reason: object = "") -> None:
    """Record that a rewrite leg's statement failed and its search went on without it:
    `knowledge: rewrite_dropped` in `degraded`, with `reason` (the error, '' for none),
    and the flag in the search's leg report (`lexical_leg.Report.rewrite_dropped`), which
    serves `rewrite` off in `applied`."""
    # Imported here: the report's module reads this one's query and hit.
    from server.knowledge.app import lexical_leg

    degradations.partial("knowledge", REWRITE_DROPPED, reason)
    lexical_leg.note_rewrite_dropped()


async def _scan(
    q: HybridSearchQuery,
    ch: _CHClient,
    *,
    exact: bool = False,
    shadows_only: bool = False,
) -> list[ChunkHit]:
    """One vector-ranked scan of the chunks of `q.namespaces` and their readable shadows,
    with optional tag + recency filters. Returns top-K by cosineDistance ascending: codes
    first where the column's codec applies, at full precision alone when `exact`. An
    answer that reports coverage counts the copies the scan withheld ahead of its last
    hit (`copy_freshness.count_held`), and the rows of the namespaces its audience cut
    (`q.audience_withheld`), which it reads beside its own. `shadows_only`: the
    namespaces' readable shadows alone (`_shadow_scans`).

    It ranks the vectors of the namespaces' copy rows, those its audience cut among
    them, and reads the hits' rows at their keys (`_nearest_in_copy`), the copy rows
    under the same scope (`_copy_where`) or those of the chunk keys it selects. A
    readable shadow has no copy and keeps its chunks' own vectors: its chunks are
    scanned beside (`_shadow_scan`) and merged by distance.
    """
    hits, held = await _scanned(q, ch, exact=exact, shadows_only=shadows_only)
    copy_freshness.count_held(held)
    return hits


async def _scanned(
    q: HybridSearchQuery,
    ch: _CHClient,
    *,
    exact: bool = False,
    shadows_only: bool = False,
) -> tuple[list[ChunkHit], list[dict[str, Any]]]:
    """`_scan`'s page, and the held rows ranked ahead of its last hit
    (`copy_freshness.counted_read`), whose copies `_scan` counts. The ranking of the
    copies and the scan of the shadows beside it each hold the rows ranked ahead of their
    own last row, which can rank behind the merged page's last hit: those are left out."""
    scope, params, held = await _held_where(q, ch, shadows_only=shadows_only)
    where = _leaving_out(scope, params, held)
    measured, bound = source_candidates.query_distance_column(q.measured_from)
    params.update(bound)
    quantized = False if exact else None
    in_copy = not shadows_only
    copy_scope, keyed = await _copy_where(_with_cut(q), params) if in_copy else ([], False)
    copy_where = _leaving_out(copy_scope, params, held) if in_copy else []

    async def nearest_rows(counted: tuple[str, str, str] | None) -> list[dict[str, Any]]:
        filters = where if counted is None else scope
        columns, rows = counted_columns(counted)
        # A statement that counts its withheld copies reads twice the rows.
        limit = q.top_k * (2 if rows else 1)
        if in_copy:
            return await _nearest_in_copy(
                filters,
                params,
                copy_scope=copy_where if counted is None else copy_scope,
                keyed=keyed,
                limit=limit,
                exact=exact,
                fields=source_candidates.HIT_FIELDS + columns,
                measured=measured,
                ch=ch,
            )
        sql = f"""
        SELECT
            namespace,
            source_uri,
            chunk_idx,
            doc_version,
            {source_candidates.HIT_FIELDS},
            cosineDistance(embedding, {{q:Array(Float32)}}) AS distance{measured}{columns}
        FROM loom.chunks
        WHERE {" AND ".join(filters)}
        ORDER BY distance ASC
        LIMIT {{top_k:UInt32}}{rows}
        {vector_search_settings(limit=limit, quantized=quantized, table="loom.chunks")}
    """
        return await ch.query_all(sql, params=params, **lexical.text_index_settings(filters))

    nearest = copy_freshness.counted_read(held, params, int(q.top_k), nearest_rows)
    if not in_copy:
        rows, held_rows = await nearest
        return [vector_hit(r, float(r["distance"])) for r in rows], held_rows
    # `gather_or_cancel` takes awaitables of one type: the results are typed here instead.
    beside: tuple[Awaitable[Any], ...] = (nearest, _shadows_scanned(q, ch, exact=exact))
    shadows: list[ChunkHit]
    (rows, held_rows), (shadows, shadows_held) = await gather_or_cancel(*beside)
    hits = [vector_hit(r, float(r["distance"])) for r in rows]
    page = _nearest([*hits, *shadows], int(q.top_k))
    last = page[-1].distance if len(page) == int(q.top_k) else math.inf
    return page, [r for r in (*held_rows, *shadows_held) if float(r["distance"]) <= last]


async def _shadows_scanned(
    q: HybridSearchQuery, ch: _CHClient, *, exact: bool
) -> tuple[list[ChunkHit], list[dict[str, Any]]]:
    """`_scanned` of the readable shadows alone, as `_shadow_scan` scans them."""
    if not await _reads_shadows(q):
        return [], []
    return await _scanned(q, ch, exact=exact, shadows_only=True)


def _nearest(hits: Sequence[ChunkHit], top_k: int) -> list[ChunkHit]:
    """The `top_k` nearest of `hits`, by distance and then by key: the lists of reads that
    hold no chunk in common, such as a scan of a complete copy's and the scan of the
    readable shadows beside it."""
    return sorted(
        hits, key=lambda h: (h.distance, h.namespace, h.source_uri, h.chunk_idx, h.doc_version)
    )[:top_k]


# How many times deeper than the rows it needs a ranking of the copy reads: a broad
# filter's window (`_broad`), and the ranking sent again after the first left its page
# short (`_nearest_in_copy`). A filter that keeps more than `vector_copy.KEYED_ROWS` keys keeps
# one row in 16 or more of a scope of up to 16,000,000, so a window 16 times as deep holds
# about as many as it needs.
_WINDOW = 16  # not a setting: the depth that fills a broad filter's page in one read
# The note in `degraded` of a page the ranking sent again leaves short: the copy's nearest
# rows are then of chunks the scope no longer holds, such as those of an erasure stopped
# before it deleted their copy rows, and another ranking would read the chunk rows of 16
# times as many keys again.
COPY_PAGE_SHORT = "copy_page_short"


async def _nearest_in_copy(
    where: list[str],
    params: dict[str, Any],
    *,
    copy_scope: list[str],
    keyed: bool,
    limit: int,
    ch: _CHClient,
    exact: bool = False,
    fields: str = "",
    measured: str = "",
) -> list[dict[str, Any]]:
    """The `limit` chunks under `where` nearest the query, ranked from their coded copies
    (`vector_copy.ranked`, at full precision alone when `exact`), nearest first: the
    chunks the scan of loom.chunks ranks. Each
    is its copy row (its key, its distance and `measured`, the rewrite leg's distance from
    the query) with the revision and `fields` of its chunk row, read at its key under
    `where` (`_held`).

    The ranking asks for `CANDIDATE_SPARE_KEYS` rows past `limit`, for those `_held`
    leaves out. While the page is short and the ranking returned every row it asked for,
    it is sent once more, `_WINDOW` times as deep, and each key is read once across the
    two; a page that one leaves short as well is served short, with `COPY_PAGE_SHORT` in
    `degraded`. Without `keyed` it ranks the copy rows under `copy_scope`, which is
    `where` on the copy's own columns. With `keyed`, for a filter on a column the copy
    rows do not carry, it ranks the copy rows of the keys `where` selects while those
    keys number no more than `vector_copy.KEYED_ROWS`, and for a filter that keeps more,
    a window of the copy rows under `copy_scope` (`_broad`), whose ranking sent again
    ranks every key `where` selects a run at a time (`vector_copy.ranked_in_runs`), as
    the window's own fallback does: a deeper window would most likely fall short too."""
    count = limit + CANDIDATE_SPARE_KEYS
    at_once = source_candidates.keyed_reads(limit)
    within = (
        await copy_repo.ranked_within(
            where, params, limit=count, exact=exact, columns=measured, ch=ch
        )
        if keyed
        else None
    )
    rank: Callable[..., Awaitable[list[dict[str, Any]]]]
    if within is not None:
        ranked = within
        rank = functools.partial(copy_repo.ranked, where, params, keyed=True, exact=exact)
    elif not keyed:
        rank = functools.partial(copy_repo.ranked, copy_scope, params, keyed=False, exact=exact)
        ranked = await rank(limit=count, columns=measured, ch=ch)
    else:
        ranked = await _broad(
            where,
            params,
            copy_scope=copy_scope,
            limit=count,
            at_once=at_once,
            exact=exact,
            columns=measured,
            ch=ch,
        )
        rank = functools.partial(copy_repo.ranked_in_runs, where, params, exact=exact)
    held = functools.partial(
        _held, where=where, params=params, fields=fields, keep=limit, at_once=at_once, ch=ch
    )
    read: dict[source_candidates.VersionKey, dict[str, Any] | None] = {}
    page = await held(ranked, read=read)
    if len(page) < limit and len(ranked) >= count:
        count *= _WINDOW
        ranked = await rank(limit=count, columns=measured, ch=ch)
        page = await held(ranked, read=read)
        if len(page) < limit and len(ranked) >= count:
            degradations.partial("knowledge", COPY_PAGE_SHORT)
    return page


async def _broad(
    where: list[str],
    params: dict[str, Any],
    *,
    copy_scope: list[str],
    limit: int,
    at_once: int,
    exact: bool,
    columns: str,
    ch: _CHClient,
) -> list[dict[str, Any]]:
    """The ranking of a broad filter's scan (`_nearest_in_copy`): of the copy rows under
    `copy_scope`, every term of `where` but the filters the copy rows do not carry,
    ranked `_WINDOW` times `limit` deep, the first `limit` whose chunk row `where` holds,
    read at their keys alone (`_held`), each with `columns`. When the window holds fewer
    and has more copy rows past it, the copy rows of every key `where` selects, ranked a
    run of addresses at a time (`vector_copy.ranked_in_runs`): one ranking of them all
    would hold more than `vector_copy.KEYED_ROWS` keys in memory."""
    depth = limit * _WINDOW
    window = await copy_repo.ranked(
        copy_scope, params, keyed=False, limit=depth, exact=exact, columns=columns, ch=ch
    )
    kept = await _held(window, where, params, "", keep=limit, at_once=at_once, ch=ch)
    if len(kept) == limit or len(window) < depth:
        return kept
    return await copy_repo.ranked_in_runs(
        where, params, limit=limit, exact=exact, columns=columns, ch=ch
    )


async def _held(
    ranked: Sequence[Mapping[str, Any]],
    where: list[str],
    params: dict[str, Any],
    fields: str,
    *,
    keep: int,
    at_once: int,
    ch: _CHClient,
    read: dict[source_candidates.VersionKey, dict[str, Any] | None] | None = None,
) -> list[dict[str, Any]]:
    """Of the `ranked` copy rows, nearest first, the first `keep` keys whose chunk row
    `where` holds, in their order, each its copy row with the revision and `fields` of
    that chunk row. A key ranked twice (a copy row written again before the delete of
    the first applied) is read once, and one whose chunk row `where` does not hold is
    left out: a chunk retired since the ranking, one an erasure deleted before its copy
    rows, or one a filter the copy rows do not carry leaves out. The keys
    are read `KEYED_BATCH` a statement, `at_once` statements at a time, round after round
    until `keep` are held (`source_candidates.rows_at`). `read` keeps, across the rankings
    of one scan, the chunk row each key read returned, None for one `where` does not hold:
    a key it names is not read again."""
    nearest, _more = nearest_unretired(ranked, len(ranked))
    keys = list(nearest)
    read = {} if read is None else read
    bound = source_candidates.unranked(params)
    step = source_candidates.KEYED_BATCH * at_once
    held: list[dict[str, Any]] = []
    for at in range(0, len(keys), step):
        part = keys[at : at + step]
        if unread := [key for key in part if key not in read]:
            rows = await source_candidates.rows_at(unread, fields, where, bound, ch=ch)
            read.update((key, rows.get(key)) for key in unread)
        held += [{**row, **nearest[key]} for key in part if (row := read[key]) is not None]
        if len(held) >= keep:
            break
    return held[:keep]


def vector_hit(row: dict[str, Any], distance: float) -> ChunkHit:
    """A hit of the vector leg: a chunk row and its cosine distance from the vector the
    leg ranks by, and in the rewrite leg its distance from the query too."""
    measured = row.get("query_distance")
    return ChunkHit(
        namespace=row["namespace"],
        source_uri=row["source_uri"],
        chunk_idx=int(row["chunk_idx"]),
        doc_version=int(row["doc_version"]),
        content=row["content"],
        context=row["context"],
        tags=list(row["tags"] or []),
        distance=distance,
        **_structure(row),
        score=1.0 - distance,
        ingested_at=row.get("ingested_at"),
        query_distance=None if measured is None else float(measured),
        **_provenance(row),
    )


class _Provenance(TypedDict):
    agent: str
    session_id: str
    source_class: str
    author_kind: str
    label_set_id: int | None
    reach_removed: tuple[str, ...] | None


def _provenance(row: dict[str, Any]) -> _Provenance:
    """Who wrote a chunk row, the class its text is read by (`fenced_class`: `imported`
    for a row that stores none or one Loom does not know, so every reader of the hit
    takes its text as copied) and the label it carries, each label column None when the
    statement did not select it."""
    removed = row.get("reach_removed")
    return {
        "agent": str(row.get("agent") or "-"),
        "session_id": str(row.get("session_id") or "-"),
        "source_class": fenced_class(str(row.get("source_class") or "")),
        "author_kind": str(row.get("author_kind") or ""),
        "label_set_id": None if "label_set_id" not in row else int(row["label_set_id"] or 0),
        "reach_removed": None if removed is None else tuple(str(e) for e in removed),
    }


async def _where(
    q: HybridSearchQuery, ch: _CHClient, *, other_models: bool = False
) -> tuple[list[str], dict[str, Any]]:
    """The scope and filters of a statement that reads the request's namespaces'
    chunks, without the copies of an assigned source nobody verified within the bound or
    the documents of a native source withheld past its deletion bound
    (`copy_freshness`). Every such statement takes its WHERE from here or from
    `_held_where` and `_leaving_out`, so none can read without the check. `other_models`
    turns the scope to the chunks no leg reads: those stored under any embedding model
    but the request's. It reads none of the namespaces the audience cut."""
    unranked = dataclasses.replace(q, audience_withheld=())
    where, params, held = await _held_where(unranked, ch, other_models=other_models)
    return _leaving_out(where, params, held), params


async def _held_where(
    q: HybridSearchQuery,
    ch: _CHClient,
    *,
    other_models: bool = False,
    shadows_only: bool = False,
) -> tuple[list[str], dict[str, Any], copy_freshness.Withheld]:
    """`_where` before the term that leaves the withheld documents out, and what that
    term leaves out: a ranked statement that counts the withheld rows
    (`copy_freshness.counted_rows`) selects the term's positive form instead. The scope
    also takes in the namespaces the request's audience cut (`q.audience_withheld`),
    whose every row the term leaves out, so a statement serves none of them and a counted
    one counts them in its own head. `shadows_only`: the namespaces' readable shadows
    alone."""
    cut = () if other_models else q.audience_withheld
    where, params = await _common_where(
        q if other_models else _with_cut(q), other_models=other_models, shadows_only=shadows_only
    )
    held = await copy_freshness.withheld(q.org, q.namespaces, ch=ch)
    if not cut:
        return where, params, held
    return where, params, dataclasses.replace(held, audience=frozenset(cut))


def _with_cut(q: HybridSearchQuery) -> HybridSearchQuery:
    """`q` over its namespaces and those its audience cut (`_held_where`)."""
    cut = q.audience_withheld
    return dataclasses.replace(q, namespaces=(*q.namespaces, *cut)) if cut else q


def _leaving_out(
    where: list[str], params: dict[str, Any], held: copy_freshness.Withheld
) -> list[str]:
    """`where` with the term that leaves out the documents `held` withholds, bound in
    `params`."""
    term = held.sql(params)
    return [*where, term] if term else where


async def _common_where(
    q: HybridSearchQuery,
    *,
    other_models: bool = False,
    shadows_only: bool = False,
    copy: bool = False,
) -> tuple[list[str], dict[str, Any]]:
    """The scope every leg reads the request's namespaces' chunks in: the namespace
    condition the label scope builds for them (`label_scope.namespaces_sql`; with
    `shadows_only`, their readable shadows alone), the model, the live rows, and the
    request's filters. `nss` binds the names the rows are read in, the readable shadows
    included, for the retirements beside the chunks, which carry no label column. With
    `copy`, the same scope over the chunks' copy rows in `loom.chunk_ivf` (`_copy_where`),
    each of which holds a vector, with the filters on the columns they carry alone
    (`_carried_filters`)."""
    scope = await label_scope.scope(q.org, q.namespaces)
    params: dict[str, Any] = {
        "org": q.org,
        "nss": label_scope.read_names(scope),
        "model": q.embedding_model,
        "q": q.query_vec,
        "top_k": int(q.top_k),
    }
    # Retirements are read under the models the statement reads: the request's, or at
    # a past time every other one.
    if q.record_ns is None:
        if copy:
            live = live_copy_sql(namespaces="nss", model="model")
        else:
            live = live_chunk_sql(namespaces="nss", model="" if other_models else "model")
    else:
        (namespace,) = q.namespaces  # a search at a past time reads one namespace
        models = {"not_model": "model"} if other_models else {"model": "model"}
        if copy:
            live = live_copy_at_sql(namespace="ns_at", model="model")
        else:
            live = live_chunk_at_sql(namespace="ns_at", **models)
        params |= {
            "ns_at": namespace,
            "k": q.record_ns,
            "k_s": bound_time(q.record_ns).replace(microsecond=0, tzinfo=None),
        }
    where = [
        "org = {org:String}",
        label_scope.namespaces_sql(scope, params, shadows_only=shadows_only),
        f"embedding_model {'!=' if other_models else '='} {{model:String}}",
        *([] if copy else ["embedding_dim > 0"]),
        live,
    ]
    # Scope, not a filter: a vector index holds no hidden chunk.
    if not q.include_hidden:
        where.append("hidden = 0")
    filters, bound = _carried_filters(q) if copy else _filters(q)
    return where + filters, params | bound


async def _copy_where(q: HybridSearchQuery, params: dict[str, Any]) -> tuple[list[str], bool]:
    """`_common_where` of `q` over the chunks' copy rows, its values set in `params`, for
    a scan that ranks the copy rows (`_nearest_in_copy`): they carry every column the
    scope reads, and those of the filters on the user, the session and the address
    (`_carried_filters`). Also whether `q` has any other filter (a tag, a date, a source,
    the text), whose column the copy rows do not carry (`_uncarried_filters`): the ranking
    then takes the keys the chunks' scope selects."""
    keyed = bool(_uncarried_filters(q)[0])
    where, bound = await _common_where(q, copy=True)
    params.update(bound)
    return where, keyed


def _carried_filters(q: HybridSearchQuery) -> tuple[list[str], dict[str, Any]]:
    """The request's filters on the columns a copy row carries as well as its chunk row:
    the user (`shared_only`), the session and the address (`uri_prefixes`, the link
    filters), with their parameters."""
    where: list[str] = []
    params: dict[str, Any] = {}
    if q.shared_only:
        where.append("user_id = '-'")
    if q.session_ids:
        where.append("session_id IN {sessions:Array(String)}")
        params["sessions"] = list(q.session_ids)
    # One startsWith per prefix, OR-ed: the analyzer turns each into a range over the
    # (…, embedding_model, source_uri) sort key.
    if prefixes := documents.prefix_term(params, q.uri_prefixes or ()):
        where.append(prefixes)
    terms, bound = _link_terms(q)
    return where + terms, params | bound


def filtered(q: HybridSearchQuery) -> bool:
    """Whether the request narrows its namespaces' chunks by any filter, or reads them
    as they were live at a past time: a vector index holds the chunks live now."""
    return q.record_ns is not None or _link_filtered(q) or bool(_filters(q)[0])


# A document's creation time as its source recorded it, from the metadata every chunk
# carries; NULL when it records none or one that is no time.
_CREATED = source_fields.created_sql("doc_metadata")


def _source_filters(q: HybridSearchQuery) -> tuple[list[str], dict[str, Any]]:
    """The creation range and the source filter's homes and kind keys of `q`, with their
    parameters. A document with no creation time passes on purpose: the render leaves it
    out after the access check and counts it, so the count holds only what the caller
    may read. The source term (`documents.source_homes_term`) binds in as many
    parameters as it takes, however many sources are selected; the keys bloom index
    prunes granules by the kind keys."""
    where: list[str] = []
    params: dict[str, Any] = {}
    for side, op in (("since", ">="), ("until", "<=")):
        bound = getattr(q.created, side) if q.created is not None else None
        if bound is not None:
            where.append(f"({_CREATED} IS NULL OR {_CREATED} {op} {{created_{side}:DateTime}})")
            params[f"created_{side}"] = bound
    if homes := documents.source_homes_term(params, q.source_homes):
        where.append(homes)
    if q.kind_keys:
        where.append("hasAny(keys, {kind_keys:Array(String)})")
        params["kind_keys"] = list(q.kind_keys)
    return where, params


def _dated_filters(q: HybridSearchQuery) -> tuple[list[str], dict[str, Any]]:
    """The source-date range of `q`, with its parameters, under names of its own: `since`
    is also the write time's, and a request may send both. A row of the `created_kinds`
    is compared by its creation time when it records one."""
    bounds = [
        (side, op, bound)
        for side, op in (("since", ">="), ("until", "<="))
        if q.dated is not None and (bound := getattr(q.dated, side)) is not None
    ]
    where: list[str] = []
    params: dict[str, Any] = {}
    dated = "dated_at"
    if bounds and q.created_kinds:
        dated = (
            "if(JSONExtractString(doc_metadata, 'source_kind') IN {created_kinds:Array(String)} "
            f"AND {_CREATED} IS NOT NULL, {_CREATED}, dated_at)"
        )
        params["created_kinds"] = list(q.created_kinds)
    for side, op, bound in bounds:
        if side == "since" and q.created_kinds:
            # A meeting's copy last changed when its transcript was finished, no earlier than
            # the meeting started, so every row the arm keeps passes `dated_at` too: a column
            # test that drops the older rows before their metadata is parsed.
            where.append("dated_at >= {dated_since:DateTime}")
        where.append(f"{dated} {op} {{dated_{side}:DateTime}}")
        params[f"dated_{side}"] = bound
    return where, params


# A chunk's document, as a link filter names it.
_DOCUMENT = "(namespace, source_uri)"
_DOCUMENT_TYPE = "Tuple(String, String)"


def _link_filtered(q: HybridSearchQuery) -> bool:
    return q.linked_docs is not None or bool(q.unlinked_docs)


def _link_terms(q: HybridSearchQuery) -> tuple[list[str], dict[str, Any]]:
    """The documents `q`'s link filters keep and leave out, as terms on the chunks'
    `(namespace, source_uri)`, each list bound in as many parameters as it takes."""
    if not _link_filtered(q):
        return [], {}
    where, params = _document_terms(q.linked_docs, q.unlinked_docs)
    return list(where), dict(params)


# Every statement of a request binds the same lists, of up to
# `knowledge_links_traverse_max_nodes` addresses each: rendered once and kept for the last
# few requests, none answering past an erasure's bound on process caches (`ttl_cache.memo`).
@ttl_cache.memo(maxsize=4)
def _document_terms(
    linked: tuple[tuple[str, str], ...] | None, unlinked: tuple[tuple[str, str], ...]
) -> tuple[tuple[str, ...], Mapping[str, Any]]:
    where: list[str] = []
    params: dict[str, Any] = {}
    if linked is not None:
        clause, bound = ch_params.one_of(_DOCUMENT, linked, "lt_docs", of=_DOCUMENT_TYPE)
        where, params = [*where, clause], params | bound
    if unlinked:
        clause, bound = ch_params.none_of(_DOCUMENT, unlinked, "nl_docs", of=_DOCUMENT_TYPE)
        where, params = [*where, clause], params | bound
    return tuple(where), params


def _filters(q: HybridSearchQuery) -> tuple[list[str], dict[str, Any]]:
    """The request's filters on the chunks of its scope, with their parameters: every
    predicate of a leg beside the scope's, those on the columns a copy row carries too
    (`_carried_filters`) and the others (`_uncarried_filters`). A vector index applies
    none of them."""
    carried, params = _carried_filters(q)
    rest, bound = _uncarried_filters(q)
    return carried + rest, params | bound


def _uncarried_filters(q: HybridSearchQuery) -> tuple[list[str], dict[str, Any]]:
    """The request's filters on the columns a chunk row carries and its copy row does
    not: the tags, the dates, the sources, the kinds, the formats, the text, the document
    set and the literal leg's identifiers, with their parameters."""
    where: list[str] = []
    params: dict[str, Any] = {}
    tag_filter = exact_tag_filter(q.tags, every=q.tags_every, exclude=q.exclude_tags)
    if tag_filter is not None:
        where.append(tag_where(tag_filter, params))
    if q.since_seconds is not None:
        # Counted back from the time a search at a past time reads at.
        read_at = datetime.now(UTC) if q.record_ns is None else bound_time(q.record_ns)
        cutoff = read_at - timedelta(seconds=q.since_seconds)
        where.append("ingested_at >= {since:DateTime}")
        params["since"] = cutoff
    for terms, bound in (_dated_filters(q), _source_filters(q)):
        where, params = where + terms, params | bound
    if q.source_classes:
        where.append("toString(source_class) IN {classes:Array(String)}")
        params["classes"] = list(q.source_classes)
    if q.block_types:
        where.append(
            "JSONExtractString(chunk_metadata, 'block_type') IN {block_types:Array(String)}"
        )
        params["block_types"] = list(q.block_types)
    if q.formats:
        # Each chunk records the format its document was written as.
        where.append("JSONExtractString(chunk_metadata, 'format') IN {formats:Array(String)}")
        params["formats"] = list(q.formats)
    if q.every_token:
        terms, bound = lexical.every_token(q.every_token, q.every_joined)
        where += terms
        params |= bound
    terms, bound = docset_sql(q.docset)
    where, params = where + terms, params | bound
    if q.literal_leg and q.literals:
        clause, bound = literal_any(q.literals)
        where, params = [*where, clause], params | bound
    return where, params


async def lexical_search(
    q: HybridSearchQuery,
    *,
    ch: _CHClient | None = None,
) -> list[ChunkHit]:
    """The lexical leg: Okapi BM25 over the query tokens (`server.core.bm25`; tf and the
    document length both counted in the words of the chunk's context and text) among
    the chunks in which a query token has a positive count, top-K by BM25 descending,
    then by distance, then by key (`lexical_leg.rank`). Each hit also carries its
    cosine distance so fusion has both legs for every candidate; with
    `q.rows_after_fusion` the hits are keys and scores in that order, and no row is
    read. Returns [] when the query has no tokens or the corpus statistics are cold
    (no avgdl yet)."""
    if not q.tokens or not q.idfs or len(q.idfs) != len(q.tokens) or q.avgdl <= 0:
        return []
    # Imported here: the leg's module reads this one's query, hit and filters.
    from server.knowledge.app import lexical_leg

    with leg_work.search_leg(_leg(q, "knowledge_lexical")):
        return (await lexical_leg.rank(q, ch=ch)).hits


@dataclass(frozen=True)
class RecentOrder:
    """One read of the order statement of a search by date: a row per document version
    with its key, `revision` and `dated_at` and no text, newest first, and the position
    of the last row when the statement returned as many as it was asked for, so rows may
    follow it; None when it reached the end."""

    rows: list[dict[str, Any]]
    cut_at: Position | None = None


async def recent_order(q: HybridSearchQuery, *, ch: _CHClient | None = None) -> RecentOrder:
    """The order rows of `recent_page`: `q.top_k` document versions after `q.after`
    that hold a query word, the request's literal, or under `q.list_all` any chunk its
    filters keep (`source_candidates.recent_statement`). The copies it leaves out for
    their state are counted into an open coverage tally. No rows without one of the
    three."""
    if not q.tokens and q.docset.contains is None and not q.list_all:
        return RecentOrder([])
    ch = ch or _default_client()
    scope, params, held = await _held_where(q, ch)
    params["toks"] = q.tokens
    where = _leaving_out(scope, params, held)

    async def read_order(counted: tuple[str, str, str] | None) -> list[dict[str, Any]]:
        sql, bound = source_candidates.recent_statement(
            where if counted is None else scope,
            params,
            page_k=q.top_k,
            after=q.after,
            held=counted,
            list_all=q.list_all,
        )
        return await ch.query_all(sql, params=bound)

    # An answer that reports coverage counts the copies the order withheld.
    page = await copy_freshness.counted_rows(held, params, int(q.top_k), read_order)
    if not page or len(page) < q.top_k:
        return RecentOrder(page)
    last = page[-1]
    cut_at = newest_first(
        parse_iso_dt(last["dated_at"]),
        last["namespace"],
        last["source_uri"],
        int(last["doc_version"]),
    )
    return RecentOrder(page, cut_at)


@dataclass(frozen=True)
class RecentPage:
    """One read of the lexical leg ordered by date: its hits, and the position of the
    last row the order statement returned, its document version included, when it
    returned as many as it was asked for, so rows may follow it; None when the
    statement reached the end."""

    hits: list[ChunkHit]
    cut_at: Position | None = None


async def recent_page(q: HybridSearchQuery, *, ch: _CHClient | None = None) -> RecentPage:
    """The lexical leg of a search ordered by date: the chunks that hold a query word,
    newest document first, one per document version, `q.top_k` of them, after the
    position `q.after` when the request continues an earlier page. ClickHouse orders,
    cuts and limits the page over the narrow columns
    (`source_candidates.recent_statement`); the hit columns are then read at the page's
    exact keys (`source_candidates.chunks`, 64 a batch), so a row retired between the
    two reads drops out and no other version stands in. No vector is read and no hit
    is scored: its distance is 1 and its score 0. A query with no word reads the chunks
    that hold the request's literal (`contains`), and a listing (`q.list_all`) every chunk
    its filters keep; no hit without one of them. Its statements are a run of the lexical
    leg, or of the literal leg under a literal predicate (`_leg`)."""
    ch = ch or _default_client()
    with leg_work.search_leg(_leg(q, "knowledge_lexical")):
        order = await recent_order(q, ch=ch)
        page, cut_at = order.rows, order.cut_at
        keys = [source_candidates.chunk_key(r) for r in page]
        columns: dict[source_candidates.ChunkKey, dict[str, Any]] = {}
        for start in range(0, len(keys), 64):
            batch = keys[start : start + 64]
            for read in await source_candidates.chunks(
                q.org, q.embedding_model, batch, ch=ch, mirrored=False
            ):
                columns.setdefault(source_candidates.chunk_key(read), read)
    matched = recent_match(q)
    hits = [
        ChunkHit(
            namespace=key[0],
            source_uri=key[1],
            chunk_idx=key[2],
            doc_version=key[3],
            content=columns[key]["content"],
            context=columns[key]["context"],
            tags=list(columns[key]["tags"] or []),
            distance=1.0,
            **_structure(columns[key]),
            ingested_at=columns[key].get("ingested_at"),
            dated_at=parse_iso_dt(ordered["dated_at"]),
            matched=matched,
            **_provenance(columns[key]),
        )
        for ordered, key in zip(page, keys, strict=True)
        if key in columns
    ]
    return RecentPage(hits, cut_at)


async def answered_before(
    q: HybridSearchQuery, addresses: list[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[ChunkHit]:
    """For the documents of a later page (`addresses`): one live chunk of each version
    of each that matches the query at or before the position `q.after`, as a key with
    no text (`source_candidates.answered_statement`). A document that holds one the
    head check serves answered on an earlier page; a version the head refuses says
    nothing about the document's other versions, so the caller judges every one.
    Nothing without a position."""
    if q.after is None or not addresses:
        return []
    if not q.tokens and q.docset.contains is None and not q.list_all:
        return []
    ch = ch or _default_client()
    where, params = await _where(q, ch)
    sql, params = source_candidates.answered_statement(
        where,
        {**params, "toks": q.tokens},
        after=q.after,
        addresses=addresses,
        list_all=q.list_all,
    )
    return [
        ChunkHit(
            namespace=row["namespace"],
            source_uri=row["source_uri"],
            chunk_idx=int(row["chunk_idx"]),
            content="",
            tags=[],
            distance=1.0,
            doc_version=int(row["doc_version"]),
            revision=int(row["revision"]),
        )
        for row in await ch.query_all(sql, params=params)
    ]


async def keys_search(
    q: HybridSearchQuery,
    *,
    ch: _CHClient | None = None,
) -> list[ChunkHit]:
    """The exact-key leg: chunks whose `keys` (what their blocks define or read: a
    SQL statement's objects, a TOML key path) include one of the query's candidate
    keys, the most keys matched first, then by cosine distance, then by key
    (`lexical_leg.keys_page`). The ranking reads no vector, and the rows and exact
    distances are read at the page's keys. The `keys` bloom index skips the granules
    with none. Returns [] when the query names no key, before any statement."""
    if not q.keys:
        return []
    # Imported here: the leg's module reads this one's query, hit and filters.
    from server.knowledge.app import lexical_leg

    return (await lexical_leg.keys_page(q, ch=ch)).hits
