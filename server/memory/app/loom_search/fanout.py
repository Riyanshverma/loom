"""The loom_search fan-out: one question over every plane that could answer it.

Memory (plus the scoped repository's decisions), knowledge (plus the scoped
repository's documents), profile, conversations, authorized tracker records and,
when asked, the asker's live sources are registered sections (`sections.py`),
run at once under one deadline after their capture consent is resolved; the
sections are assembled into one payload and trimmed by the answer-first rules
(answer_first.py), and each section's leg goes into the answer's coverage. An
issue that a served knowledge hit and a general tracker row both name is served
once, as the hit (`drop_documented_issues`). A failed section returns
`{"error": ..., "results": []}` and one the deadline cut returns
`{"results": [], "cut_off": "deadline"}`; the others still answer. A section that
cannot apply a literal or facet filter the request sets (`contains`, `match: "all"`,
`uri_prefix`, `facets`, which only knowledge applies) reports itself skipped, so no
section serves a hit the filter would leave out.
Typed input refusals propagate instead of producing partial results. The MCP
`loom_search` tool renders this payload as its text and lean result; the `search`
operation returns it as is.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import nullcontext
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, TypedDict

from server.auth import reach
from server.core import cut_deadline, leg_work, request_tail, request_work, scan_slots
from server.core.background import gather_or_cancel
from server.core.ch import set_query_tag
from server.core.diagnostics import private_work
from server.core.errors import ValidationError, VectorInputTooLargeError
from server.core.read_envelope import (
    LEG_CHARS,
    SERVED_STATES,
    Applied,
    Coverage,
    CoverageNotes,
    Cut,
    LegCoverage,
    LegState,
    NextCall,
    RerankLeg,
    VectorLeg,
    WithheldReason,
    audience_marked,
    coverage_add_leg,
    coverage_notes,
    coverage_trim,
    coverage_withhold,
    fanout_leg,
    live_leg_name,
)
from server.identity.app.request_scope import request_scope
from server.knowledge.api.models_docset import LiteralOutcome, LiteralPass, shaping_arguments
from server.knowledge.api.models_live_search import LiveSourceRef
from server.knowledge.app import (
    catalog_section,
    coverage_sources,
    coverage_tally,
    hit_copies,
    live_search,
    permission_recheck,
    repo_docs,
    source_publication,
)
from server.knowledge.app.knowledge_search import knowledge_leg, literal_coverage
from server.knowledge.app.lexical_leg import first_path
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain import mark_notes
from server.knowledge.domain.conversations import label_turn
from server.knowledge.domain.hit_folding import CopyRank, canonical_link
from server.live.app import search_ops
from server.live.domain.model import LegResult
from server.memory.api.models_loom_search import (
    SOURCE_TITLE_CHARS,
    DecisionQuoteHit,
    LiveRowHit,
    LiveSearchHit,
    LiveSearchResults,
    MemoryFilter,
    SearchInput,
    memory_filter,
)
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app import private_notes, served_reads
from server.memory.app.agent_rules import request_rule_agent, served_hits
from server.memory.app.ask.reader_render import (
    READER_EXCERPT_CHARS,
    reader_block,
    reader_instructions,
)
from server.memory.app.decision_trust import TrustFields
from server.memory.app.loom_search.answer_first import (
    HELD_BACK,
    TURNS_BESIDE_A_LEAD,
    Lead,
    answer_first,
    held_back_of,
)
from server.memory.app.loom_search.repo_decisions import memory_with_repo_decisions
from server.memory.app.loom_search.section_audience import label_sections
from server.memory.app.loom_search.sections import (
    Deadline,
    Earlier,
    PlanFilter,
    SearchPlan,
    SectionResult,
    filter_skip,
    finish_section,
    note_dropped,
    order_skip,
    register_section,
    run_sections,
    time_skip,
)
from server.memory.app.loom_search.tracker_leg import tracker_leg
from server.memory.app.profile_search import search_profile
from server.memory.app.search.hit_labels import label_memory_hits
from server.memory.app.serve_line import drop_off_line_search_hits
from server.memory.app.served_superseded import replaced_facts
from server.memory.app.type_filter import EntityTypesUnread, OntologyUnread
from server.memory.domain import code_change
from server.memory.domain.assistant_rules import serves_agent
from server.memory.domain.context_block import keeps_served_place
from server.memory.domain.cut_mark import marked
from server.memory.domain.fact_scope import rank_reasons
from server.memory.domain.memory_kinds import kind_tags, serve_kinds_first
from server.memory.domain.search_types import Looked
from server.observability import degradations, metrics
from server.observability.assistant_call import assistant_call

if TYPE_CHECKING:
    from server.core.past_time import Instants, Kind
    from server.knowledge.api.models_conversations import (
        ConversationSearchInput,
        ConversationSearchOutput,
    )
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput, KnowledgeSearchOutput

log = logging.getLogger(__name__)

# Query words that name nothing in a profile section — otherwise "where does
# the user live" matches every persona that says "user".
_PROFILE_STOPWORDS: frozenset[str] = frozenset(
    {
        "about",
        "after",
        "again",
        "before",
        "being",
        "could",
        "does",
        "doing",
        "during",
        "every",
        "first",
        "from",
        "have",
        "having",
        "here",
        "into",
        "just",
        "know",
        "like",
        "more",
        "most",
        "much",
        "only",
        "other",
        "over",
        "please",
        "same",
        "should",
        "since",
        "some",
        "still",
        "such",
        "than",
        "that",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "thing",
        "things",
        "this",
        "those",
        "through",
        "under",
        "user",
        "users",
        "very",
        "want",
        "what",
        "when",
        "where",
        "which",
        "while",
        "with",
        "would",
        "your",
    }
)


def profile_hit_matches(query: str, label: str, value: str) -> bool:
    """A profile section matches when the whole query, or a query word of
    three or more letters, appears in its label — or when the whole query,
    or a query word of five or more letters that is not a stopword, appears
    in its value. Labels are names ("persona", "home"); values are prose,
    where short words match everything."""
    ql = str(query or "").lower().strip()
    if not ql:
        return False
    words = [t.strip(".,;:!?\"'()") for t in ql.split()]
    label_l = str(label or "").lower()
    if ql in label_l or any(len(t) > 2 and t in label_l for t in words):
        return True
    value_l = str(value or "").lower()
    if not value_l:
        return False
    if ql in value_l:
        return True
    return any(len(t) >= 5 and t not in _PROFILE_STOPWORDS and t in value_l for t in words)


# The match kinds (`matched_by`) the similarity floor never leaves out, by `literal`.
_FLOOR_EXEMPT: dict[LiteralPass, frozenset[str]] = {
    "auto": frozenset({"literal", "words", "key"}),
    "off": frozenset({"literal"}),
}
# The match kinds that answer a query at any similarity, as `knowledge.search` counts
# them (`knowledge_search.answered`): the knowledge-gap rule of `search.query`.
ANSWER_MATCHES = _FLOOR_EXEMPT["off"] | {"key"}


def clears_floor(
    similarity: float | None, matched_by: Iterable[str], floor: float, exempt: frozenset[str]
) -> bool:
    """Whether a hit clears the similarity floor `floor`: it has no similarity, a match
    kind in `exempt` found it, or its similarity reaches the floor; 0 clears every hit."""
    return (
        floor <= 0
        or similarity is None
        or not exempt.isdisjoint(matched_by)
        or float(similarity) >= floor
    )


def knowledge_above_floor(
    knowledge: dict[str, Any],
    min_similarity: float,
    *,
    literal: LiteralPass,
    copies: Mapping[str, Sequence[CopyRank]] = MappingProxyType({}),
) -> tuple[dict[str, Any], int]:
    """The knowledge section without the hits under `min_similarity`, and how many it
    left out. A literal match is never left out; under `literal` auto neither is a hit
    the words leg or the exact-key leg matched. A hit with no similarity stays, and so
    does a hit one of whose folded copies would (`copies`, their ranks by the hit's ref:
    `_SearchHit._copy_ranks`); 0 keeps every hit."""
    hits = knowledge.get("results")
    if not isinstance(hits, list) or min_similarity <= 0:
        return knowledge, 0
    exempt = _FLOOR_EXEMPT[literal]
    kept = [
        h
        for h in hits
        if not isinstance(h, dict)
        or clears_floor(h.get("similarity"), h.get("matched_by") or (), min_similarity, exempt)
        or any(
            clears_floor(*rank, min_similarity, exempt)
            for rank in copies.get(str(h.get("ref")), ())
        )
    ]
    return {**knowledge, "results": kept}, len(hits) - len(kept)


_FloorMode = Literal["readmit", "ids_only", "drop"]


def floor_mode() -> _FloorMode:
    """loom_search's sub-floor handling (`mcp_loom_search_floor_mode`), validated."""
    from server.settings import settings

    mode = str(settings.mcp_loom_search_floor_mode)
    if mode == "readmit":
        return "readmit"
    if mode == "ids_only":
        return "ids_only"
    return "drop"


def drop_flagged_hits(memory: dict[str, Any]) -> dict[str, Any]:
    """The memory section without the rows the calibration flagged `below_threshold`,
    when at least one row is not flagged. The floor (`floor_mode`) and the abstain
    calibration are two thresholds: `drop` removes rows under the similarity floor,
    while the calibration flags rows under its own, higher bar — the reader is told to
    ignore those, so the agent surface does not serve them. A flagged replaced fact whose
    successor stays is served last (`replaced_facts`) without the flag: it is what the
    question asks for, not a weak hit to ignore. The reader block loses the dropped rows'
    paragraphs when `search_sections` renders the block from the final rows. When
    every row is flagged the section is left as is: an abstain-shaped answer keeps its
    evidence."""
    hits = memory.get("results")
    if not isinstance(hits, list) or not hits:
        return memory
    kept = [h for h in hits if not (isinstance(h, dict) and h.get("below_threshold"))]
    if not kept or len(kept) == len(hits):
        return memory
    replaced = replaced_facts(hits, kept)
    for h in replaced:
        del h["below_threshold"]  # in place: `_served_models` finds a row's model by its id
    kept += replaced
    return {**memory, "results": kept, "below_threshold_dropped": len(hits) - len(kept)}


def drop_documented_issues(tracker: dict[str, Any], knowledge: dict[str, Any]) -> dict[str, Any]:
    """The tracker section without the rows a served knowledge hit already names: in a
    `mode: "search"` section, a row whose `url` is the `source_link` of a hit of
    `knowledge`, with `duplicate_dropped` counting them. The hit is the form that stays:
    it carries the passage, the link and the date. The row carries the kind, number, title,
    state and link, so the answer then names the issue's state only where the passage does.
    The section is not refilled, and a duplicate-check section is returned as is: its rows
    answer whether the issue is already reported."""
    rows, hits = tracker.get("results"), knowledge.get("results")
    if tracker.get("mode") != "search" or not isinstance(rows, list) or not isinstance(hits, list):
        return tracker
    served = {canonical_link(h.get("source_link")) for h in hits if isinstance(h, dict)} - {""}
    kept = [
        r for r in rows if not isinstance(r, dict) or canonical_link(r.get("url")) not in served
    ]
    if len(kept) == len(rows):
        return tracker
    return {**tracker, "results": kept, "duplicate_dropped": len(rows) - len(kept)}


async def _conversation_leg(conv_input: ConversationSearchInput) -> ConversationSearchOutput:
    """The conversation leg. loom_search offers no delete, so it reads no session's
    writers, and it finishes the coverage the leg joins, so the leg names every
    namespace the search left unread."""
    from server.knowledge.app.conversations import handle_conversation_search

    return await handle_conversation_search(conv_input, deletable=False, view="full")


async def _run_knowledge(
    prepared: repo_docs.RepoSearchRequest | Exception, plan: ReadPlan
) -> repo_docs.RepoSearch:
    if isinstance(prepared, Exception):
        raise prepared
    return await repo_docs.run_repo_search(prepared, plan)


# The key of the knowledge section that counts the hits the similarity floor dropped;
# absent when none was.
BELOW_FLOOR_DROPPED = "below_floor_dropped"


class _Knowledge(NamedTuple):
    """The knowledge section as served, how the keyword ranking of the searches it was
    built from scored (`lexical_leg.first_path`), what their literal passes did and
    whether their vector reads were warm or cold (`leg_work.colder`), which its
    coverage leg names (`knowledge_leg`), and the coverage notes, the options served
    otherwise than sent and the archived hits left out of the search whose hits it
    serves, with those that held no creation date under `date: "created"`, why the
    reranker did not run, the passages `collapse_documents` folded into each of its
    hits, by ref, the namespaces the search ended before (`_unreached`) and whether the
    repository's documents were dropped from it (`_repo_dropped`), the first search's
    facet counts leg and whether they lost the mirrored copies, and how the served
    search's vector leg ranked each namespace; the section carries none of them."""

    section: dict[str, Any]
    lexical: str | None
    notes: CoverageNotes
    applied: tuple[Applied, ...] = ()
    archived: int = 0
    literal: LiteralOutcome | None = None
    no_created_at: int = 0
    rerank: RerankLeg | None = None
    documents_folded: Mapping[str, int] = MappingProxyType({})
    tier: str | None = None
    unreached: tuple[str, ...] = ()
    repo_dropped: bool = False
    facet_leg: LegCoverage | None = None
    facet_mirrors_unread: bool = False
    vector: tuple[VectorLeg, ...] = ()


async def _filtered_knowledge(
    first: KnowledgeSearchOutput,
    widen: Callable[[int], Awaitable[KnowledgeSearchOutput]],
    plan: SearchPlan,
    top_k: int,
) -> _Knowledge:
    know = first.model_dump()
    know.pop("applied", None)
    lexical, tier = first._lexical, first._tier
    # A dump drops the coverage notes, so they are taken from the search whose hits are
    # served: the widened one once its hits answer; its applied options, archived trims
    # and literal passes too.
    notes, applied, archived = first._coverage_notes, first.applied, first._archived_trimmed
    literal, uncreated, rerank = first._literal, first._no_created_at, first._rerank
    served = first

    async def expanded(k: int) -> list[dict[str, Any]]:
        nonlocal lexical, tier, notes, applied, archived, literal, uncreated, rerank, served
        found = await widen(k)
        notes, applied, archived = found._coverage_notes, found.applied, found._archived_trimmed
        literal, uncreated, rerank = found._literal, found._no_created_at, found._rerank
        served = found
        wider = found.model_dump()
        # Widening changes the served reranker, and a wider ranking that read a sample
        # leaves the answer incomplete, as a cold wider read makes it cold; other metadata
        # belongs to the first pass, and the copies' count is the served hits'
        # (`_note_folds_of_served`).
        know["reranked_by"] = wider["reranked_by"]
        lexical = first_path([lexical, found._lexical])
        tier = leg_work.colder([tier, found._tier])
        return list(wider["results"])

    agent = request_rule_agent(plan.agent)
    if plan.order == "recent":
        # A page in date order is continued by its cursor, which is past the hits dropped
        # here: a wider read would serve documents the next page lists again.
        know["results"] = [h for h in know["results"] if serves_agent(h["tags"], agent)]
    else:
        know["results"] = await served_hits(
            know["results"], expanded, lambda hit: hit["tags"], agent, top_k
        )
    # A page ordered by date is unscored: no similarity to hold a floor against.
    floor = 0.0 if plan.order == "recent" else plan.min_similarity
    copies = {h.ref: h._copy_ranks for h in served.results if h._copy_ranks}
    section, below = knowledge_above_floor(know, floor, literal=plan.input.literal, copies=copies)
    if below:
        section[BELOW_FLOOR_DROPPED] = below
    # The facet counts are the first search's: a wider one counts none.
    documents = {h.ref: h._documents_folded for h in served.results if h._documents_folded}
    return _Knowledge(
        section=section,
        lexical=lexical,
        notes=notes,
        applied=tuple(applied),
        archived=archived,
        literal=literal,
        no_created_at=uncreated,
        rerank=rerank,
        documents_folded=documents,
        tier=tier,
        unreached=served._unreached,
        repo_dropped=served._repo_dropped,
        facet_leg=first._facet_leg,
        facet_mirrors_unread=first._facet_mirrors_unread,
        vector=tuple(served._vector),
    )


async def _ordinary_knowledge(
    first: repo_docs.RepoSearch,
    wider: repo_docs.RepoSearch | None,
    plan: SearchPlan,
) -> _Knowledge:
    await first.ordinary()
    served_wider = False

    async def expanded(k: int) -> KnowledgeSearchOutput:
        nonlocal served_wider
        if wider is not None:
            # A wider fallback is additive; served_hits keeps the first on failure.
            await wider.ordinary()
            served_wider = True
            return wider.output
        request = first.wider(k)
        # The saved authorized scopes run without any new mirror discovery.
        ordinary = await repo_docs.run_repo_search(request, ReadPlan(request.base.input.org))
        return await ordinary.current()

    knowledge = await _filtered_knowledge(
        first.output, expanded, plan, int(first.request.base.input.top_k)
    )
    if wider is not None and not served_wider:
        wider.discard()  # unused or failed: its legs' notes go with it, its renders' too
    return knowledge


async def _knowledge_section(
    first: repo_docs.RepoSearch, read: ReadPlan, plan: SearchPlan
) -> _Knowledge:
    wider: repo_docs.RepoSearch | None = None
    widening_error: Exception | None = None
    top_k = int(first.request.base.input.top_k)

    async def expanded(k: int) -> KnowledgeSearchOutput:
        nonlocal wider
        wider = await repo_docs.run_repo_search(first.wider(k), read)
        return wider.output

    async def eager(k: int) -> KnowledgeSearchOutput:
        nonlocal widening_error
        try:
            return await expanded(k)
        except Exception as error:  # noqa: BLE001 — the ranking that is served names it
            # A first ranking whose widening failed is never served: `cached` raises the
            # error again for the renewed ranking if it still needs the wider result.
            widening_error = error
            return first.output

    try:
        if not read.marked:
            return await _filtered_knowledge(first.output, expanded, plan, top_k)
        set_query_tag("knowledge.mirror.fanout")
        await first.current()
        if not first.fresh():
            return await _ordinary_knowledge(first, None, plan)
        initial = await _filtered_knowledge(first.output, eager, plan, top_k)
        if wider is None and widening_error is None:
            if first.fresh():
                for proof in first.publication_proofs:
                    source_publication.retain(proof)
                return initial
            return await _ordinary_knowledge(first, None, plan)
        await first.current()
        if not first.fresh():
            return await _ordinary_knowledge(first, wider, plan)
        used_wider = False

        async def cached(_k: int) -> KnowledgeSearchOutput:
            nonlocal used_wider
            used_wider = True
            if widening_error is not None:
                raise widening_error
            assert wider is not None
            # Renew only when the renewed first pass still needs the wider result.
            await wider.current()
            return wider.output

        final = await _filtered_knowledge(first.output, cached, plan, top_k)
        if not first.fresh() or (used_wider and wider is not None and not wider.fresh()):
            return await _ordinary_knowledge(first, wider, plan)
        for result in (first, wider) if used_wider and wider is not None else (first,):
            for proof in result.publication_proofs:
                source_publication.retain(proof)
        if wider is not None and not used_wider:
            wider.discard()  # built for the first ranking, unused by the renewed one
        return final
    except BaseException:
        # the section is an error, which the caller names: nothing of either search is served
        for search in (first, wider):
            if search is not None:
                search.discard()
        raise


async def _published_knowledge(
    first: repo_docs.RepoSearch, read: ReadPlan, plan: SearchPlan
) -> _Knowledge:
    with request_tail.publication_group() as publication:
        knowledge = await _knowledge_section(first, read, plan)
        # answer_first retains section metadata and counts withheld hits.
        publication.commit()
        return knowledge


def not_searched(narrowed: MemoryFilter) -> dict[str, Any]:
    """The section of a leg a memory filter did not run. Its plane records no review by
    another person or entity type, so the leg is not started: the answer names the section
    and the filter instead of serving it unfiltered."""
    return {"results": [], "skipped": narrowed}


# The section of a corpus the request's `sections` left out.
NOT_SELECTED: dict[str, Any] = {"results": [], "skipped": "sections"}


def _conversations_section(conv: ConversationSearchOutput) -> dict[str, Any]:
    """The thread-history section, bundled so "have we discussed X" lands in the same
    call: the search's dump with its hits under `results` alone, a turn of a namespace
    that records no conversations labelled `personal` (`label_turn`). Its coverage
    block's leg is the answer's conversations leg (`_ConversationsSection`)."""
    conv_dump = conv.model_dump()
    # One list, not the same hits twice under `hits` and `results`.
    conv_hits = conv_dump.pop("hits")
    for hit, dumped in zip(conv.hits, conv_hits, strict=True):
        label_turn(dumped, hit._recorded)
    conv_dump.pop("coverage", None)
    return {**conv_dump, "results": conv_hits}


def _raise_fatal(results: Iterable[SectionResult], *, input: SearchInput) -> None:
    """Raise the first section error that is the call's answer rather than its section's:
    a query too long to embed, a refusal of the memory leg under a memory filter
    (`memory_filter`), its unread vocabulary or entity types under `entity_type`, or a
    cancellation."""
    narrowed = memory_filter(input) is not None
    unread = (OntologyUnread, EntityTypesUnread) if input.entity_type is not None else ()
    for error in (r.error for r in results if r.error is not None):
        if (
            isinstance(error, VectorInputTooLargeError)
            or (narrowed and isinstance(error, ValidationError))
            or isinstance(error, unread)
            or not isinstance(error, Exception)
        ):
            raise error


# The literal filters the conversation section applies: `contains`, as its search's
# word-bounded `phrase`.
_CONVERSATION_FILTERS: frozenset[PlanFilter] = frozenset({"contains"})
# Why the conversation section is empty when every turn its search found is excluded.
SEEN_TURNS_NOTE = "Every past-session turn that matched is in `exclude`."


def _searched(
    name: str, value: Any, unread: Sequence[str] = (), reason: str = "fanout_limit"
) -> SectionResult:
    """Section `name` serving `value`: searched, or partly searched when a namespace limit
    left the readable `unread` names out, for `reason`."""
    return SectionResult(name, value, fanout_leg(name, unread, reason=reason))


def _skipped(name: str, reason: str) -> LegCoverage:
    return LegCoverage(leg=name, state="skipped", reason=reason)


def _exact_text(plan: SearchPlan) -> bool:
    """Whether the call asked for exact text: a `contains`, or the `verbatim` recipe."""
    return plan.input.contains is not None or plan.input.recipe == "verbatim"


def memory_home(plan: SearchPlan) -> str:
    """The namespace the memory search is addressed to and its answer is judged by: the
    request's, or under a named set whose memory read leaves it out (unlisted, or listed
    past the memory limit) the set's first name. A memory search also reads its addressed
    namespace by itself (its term leg, its graph seeds), so it is addressed to one its leg
    reads."""
    if plan.named and plan.namespace not in plan.namespaces:
        return plan.named[0]
    return plan.namespace


def _memory_input(plan: SearchPlan) -> MemorySearchInput:
    asked = MemorySearchInput(
        org=plan.org,
        namespace=memory_home(plan),
        # Cross-agent: a search spans what every tool wrote; one agent's would miss most hits.
        agent="*",
        query=plan.query,
        top_k=plan.top_k,
        tags=list(plan.input.tags),
        tags_every=plan.input.tags_every,
        exclude_tags=list(plan.input.exclude_tags),
        namespace_scope=plan.namespace_scope,
        recipe=plan.input.recipe,
        # A summary is read by its head; memory.get holds the rest.
        short_summaries=True,
        # The agent surface always gets the "there is more" affordance.
        paging=True,
        page=plan.input.page.strip(),
        floor_mode=floor_mode(),
        quality_filter=True,
        # The memory section is memory.ask's reader block (dated, in ask order, whole
        # excerpts), rebuilt below from the rows kept; this render gives its instructions.
        render="reader",
        reviewed_only=plan.input.reviewed_only,
        entity_type=plan.input.entity_type,
        include_superseded=plan.input.include_superseded,
        since=plan.input.since,
        until=plan.input.until,
        exclude_keys=list(plan.exclude.keys),
        **_memory_mode(plan.input),
        **memory_shaping(plan.input),
        **_memory_usage(),
    )
    # Each decision hit of the first page says where its outcome quote was said.
    asked._serve_quotes = True
    asked._private_notes = asked._names_replaced = asked._follow_replaced = True
    asked._ranks_settled = rank_reasons(plan.input.tags, include_scoped=plan.input.include_scoped)
    asked._parked = plan.parked
    return asked


def _memory_usage() -> dict[str, Any]:
    """`auto_touch: false` on the assistant toolset, whose `memory.search` is forced to it:
    this op takes no argument the connection could force. Elsewhere nothing, so the
    namespace's retrieval defaults decide whether the search records usage."""
    return {"auto_touch": False} if assistant_call() else {}


def _memory_mode(input: SearchInput) -> dict[str, Any]:
    """The memory search's mode for `input`: its `search_mode` when sent as lexical or
    semantic, which memory ranks alike; else none, and memory keeps its own default."""
    sent = "search_mode" in input.model_fields_set and input.search_mode != "hybrid"
    return {"search_mode": input.search_mode} if sent else {}


def memory_shaping(input: SearchInput) -> dict[str, Any]:
    """What `input` asks each memory hit to carry, as memory.search takes it: `bodies`, an
    unset one pinned to `full`, so every page serves the write-time clip whatever `bodies`
    the namespace's retrieval defaults set, as memory.ask's leg does; and
    `body_budget_tokens` and a true `explain`, each only when sent, so memory.search's own
    default serves the rest (its body budget, no ranking terms)."""
    shaping: dict[str, Any] = {"bodies": input.bodies or "full"}
    if input.body_budget_tokens is not None:
        shaping["body_budget_tokens"] = input.body_budget_tokens
    if input.explain:
        shaping["explain"] = True
    return shaping


# The kinds a search with no time field returns and the memory section at another time
# does not: documents too when the knowledge section does not read at the record time.
_LEFT_OUT_BESIDE_DOCUMENTS: tuple[Kind, ...] = ("conversations", "tracker")
_LEFT_OUT_ALONE: tuple[Kind, ...] = ("documents", "conversations", "tracker")


async def _memory_at(plan: SearchPlan, instants: Instants) -> SectionResult:
    """The memory section at another time: `memory.search` at `instants` over the
    addressed namespace and every agent, without the memory keys `exclude` names, the
    namespace's shared copies at that time among its hits, each with its audience label.
    Its past-time block names the kinds it leaves out; the answer's coverage merges it."""
    from server.memory.app.search.past_time import search_at

    left_out = _LEFT_OUT_ALONE if plan.knowledge_at is None else _LEFT_OUT_BESIDE_DOCUMENTS
    with degradations.unit():
        found = await search_at(
            MemorySearchInput(
                org=plan.org,
                namespace=plan.namespace,
                agent="*",
                query=plan.query,
                top_k=plan.top_k,
                tags=list(plan.input.tags),
                tags_every=plan.input.tags_every,
                exclude_tags=list(plan.input.exclude_tags),
                exclude_keys=list(plan.exclude.keys),
                include_superseded=plan.input.include_superseded,
                **_memory_mode(plan.input),
                **memory_shaping(plan.input),
            ),
            instants,
            searched=left_out,
        )
    await label_memory_hits(plan.org, plan.namespace, served_reads.served_hits(found))
    leg = LegCoverage(leg="memory", state="searched")
    return SectionResult("memory", found, leg, past=found.coverage)


def conversation_words(input: SearchInput) -> tuple[str, str | None]:
    """The query and the phrase the conversation section of `input` searches with: the
    literal alone when it names one, since with the question's words session search would
    also want one of them in each turn, and a turn holding only the literal would be
    lost."""
    literal = input.contains
    return ("" if literal is not None else input.query), literal


def _conversation_input(plan: SearchPlan) -> ConversationSearchInput:
    from server.knowledge.api.models_conversations import (
        CONVERSATION_TOP_K_MAX,
        ConversationSearchInput,
    )

    query, phrase = conversation_words(plan.input)
    return ConversationSearchInput(
        org=plan.org,
        namespace=plan.namespace,
        agent="*",
        query=query,
        phrase=phrase,
        # In date order by words alone, as the knowledge section reads: a turn found by
        # meaning may hold none of them.
        search_mode="lexical"
        if _exact_text(plan) or plan.order == "recent"
        else plan.input.search_mode,
        # Unset lists the turns holding the literal newest first, as without a query.
        order="recent" if plan.order == "recent" and query else None,
        # One more turn for each excluded one, which the section leaves out
        # (`_unseen_turns`); past the search's own bound the page may come back short.
        top_k=min(plan.top_k + len(plan.exclude.turns), CONVERSATION_TOP_K_MAX),
        namespace_scope=plan.namespace_scope,
    )


def _unseen_turns(found: ConversationSearchOutput, plan: SearchPlan) -> ConversationSearchOutput:
    """`found` without the turns `exclude` names, cut at the section's `top_k`, saying why
    when it leaves none (`SEEN_TURNS_NOTE`). The conversation search takes no exclusion
    of its own, so the section asks it for as many more turns (`_conversation_input`)."""
    from server.knowledge.api.models_conversations import CONVERSATION_TOP_K_MAX

    if not plan.exclude.turns:
        return found
    hits = [hit for hit in found.hits if hit.ref not in plan.exclude.turns]
    update: dict[str, Any] = {"hits": hits[: min(plan.top_k, CONVERSATION_TOP_K_MAX)]}
    if found.hits and not hits:
        update["empty_note"] = SEEN_TURNS_NOTE
    return found.model_copy(update=update)


class _MemorySection:
    """The memory search plus the scoped repository's decisions, each hit with its
    audience label. Its value is the search's output, which `search_sections` renders
    after the answer-first rules. Its leg names the namespaces the fan-out's limit left
    unread, then those its search left past the scope ceiling, which name the reason when
    the limit left none."""

    name = "memory"

    def applies(self, plan: SearchPlan) -> LegCoverage | None:
        return filter_skip(self.name, plan) or order_skip(self.name, plan)

    async def run(self, plan: SearchPlan) -> SectionResult:
        if plan.instants is not None:
            return await _memory_at(plan, plan.instants)
        # A later page continues the home search alone; the knowledge leg re-runs on
        # every page and keeps the repository's documents.
        page = plan.input.page.strip()
        # Its own tally: what its reads withheld for the audience, the label scope its hits
        # are labelled from included, is the memory leg's count and no other leg's.
        with coverage_tally.collect() as tally:
            found = await memory_with_repo_decisions(
                _memory_input(plan), repo_namespace="" if page else plan.repo_namespace
            )
            for hits in (found.results, found.private_results):
                await drop_off_line_search_hits(
                    plan.org, memory_home(plan), hits, plan.input.include_scoped
                )
            await label_memory_hits(plan.org, memory_home(plan), served_reads.served_hits(found))
        fanned = list(plan.namespaces_skipped)
        unread = list(dict.fromkeys([*fanned, *found.namespaces_skipped]))
        result = _searched(self.name, found, unread, "fanout_limit" if fanned else "scope_ceiling")
        result.withheld = tally.counts()
        result.looked = found._looked
        # Only a first page of the fan-out counts what the audience cost it.
        if plan.namespace_scope == "all_mine" and not page:
            result.audience_lost = tally.audience_uncounted
        return result


class _KnowledgeSection:
    """The knowledge search plus the scoped repository's documents, over the scope
    `build_plan` prepared, less the rules promoted for another bot. Over mirrored items
    its value is the search before its publication check and the section's tally;
    `search_sections` runs the check once every section has answered (`finish_section`),
    so a permission revoked meanwhile is caught. Its leg names the namespaces the
    knowledge search's own limit left unread. At a record time it reads the addressed
    namespace's passages then (`_knowledge_at`); documents have no validity time, so
    under `as_of` it is skipped."""

    name = "knowledge"

    def applies(self, plan: SearchPlan) -> LegCoverage | None:
        # Its plane records no review by another person; it applies every literal filter.
        if memory_filter(plan.input) is not None:
            return _skipped(self.name, "filtered_out")
        if plan.instants is not None and plan.knowledge_at is None:
            return _skipped(self.name, "not_at_record_time")
        return None

    async def run(self, plan: SearchPlan) -> SectionResult:
        # Its own tally, which the publication check over mirrored items counts into too
        # (`_published_section`): what its reads withheld is the knowledge leg's count.
        with coverage_tally.collect() as tally:
            if plan.knowledge_at is not None:
                return _counted(await _knowledge_at(plan, plan.knowledge_at), tally)
            assert plan.knowledge is not None  # build_plan prepares it whenever the section runs
            prepared, read = plan.knowledge
            # The source states of the coverage are read while the search runs.
            first, sources = await coverage_sources.beside(
                _run_knowledge(prepared, read),
                plan.org,
                prepared.namespaces if isinstance(prepared, repo_docs.RepoSearchRequest) else [],
                mirrors=read.searched_sources,
                selection=plan.selection,
                left=cut_deadline.left_s,
            )
            if read.marked:
                return _searched(self.name, (first, sources, tally))
            return _counted(await _knowledge_result(first, read, plan, sources), tally)


async def _published_section(
    first: repo_docs.RepoSearch,
    read: ReadPlan,
    plan: SearchPlan,
    sources: coverage_sources.Sources,
    tally: coverage_tally.Tally,
) -> SectionResult:
    """`_knowledge_result` of a search over mirrored items once every section answered,
    its publication check counted into the section's `tally`."""
    with coverage_tally.collect(tally):
        return _counted(await _knowledge_result(first, read, plan, sources), tally)


def _counted(result: SectionResult, tally: coverage_tally.Tally) -> SectionResult:
    """`result` with what the knowledge section's reads withheld (`tally`): the copies left
    out for their state, the chunks left out for the audience, and whether part of what
    the audience cost them went uncounted."""
    result.withheld = tally.counts()
    result.audience_lost = tally.audience_uncounted
    return result


async def _knowledge_result(
    first: repo_docs.RepoSearch,
    read: ReadPlan,
    plan: SearchPlan,
    sources: coverage_sources.Sources,
) -> SectionResult:
    """The knowledge section served from its search `first` and source access `read`,
    with the coverage `sources` read beside the search. Its leg is the search's
    (`knowledge_leg`), the hits the similarity floor dropped are a trim of the answer,
    and its notes are those of the search whose hits it serves. What its literal passes
    did rides on the result, for the leg to name once the answer is trimmed
    (`_coverage`)."""
    knowledge = await _published_knowledge(first, read, plan)
    section = knowledge.section
    leg = knowledge_leg(
        knowledge.lexical,
        section.get("namespaces_skipped") or [],
        # A mirror check the facet counts lost drops the hits' mirrored copies too.
        sources_unread=isinstance(sources, coverage_sources.SourcesUnread)
        or knowledge.facet_mirrors_unread,
        tier=knowledge.tier,
    )
    leg.rerank = knowledge.rerank
    leg.vector = list(knowledge.vector) or None
    result = SectionResult(
        "knowledge",
        section,
        leg,
        applied=list(knowledge.applied),
        literal=knowledge.literal,
        documents_folded=knowledge.documents_folded,
        looked=Looked(knowledge.unreached, repo_dropped=knowledge.repo_dropped),
    )
    if knowledge.facet_leg is not None:
        result.legs.append(knowledge.facet_leg)
    result.notes.add(knowledge.notes)
    result.trimmed["below_floor"] = int(section.get(BELOW_FLOOR_DROPPED) or 0)
    if knowledge.archived:
        result.trimmed["archived"] = knowledge.archived
    if knowledge.no_created_at:
        result.trimmed["no_created_at"] = knowledge.no_created_at
    if not isinstance(sources, coverage_sources.SourcesUnread):
        result.sources = list(sources)
    return result


async def _knowledge_at(plan: SearchPlan, asked: KnowledgeSearchInput) -> SectionResult:
    """The knowledge section at the request's record time: `knowledge.search` with
    `known_as_of` over the addressed namespace (`asked`, which `build_plan` checked), its
    hits less the rules promoted for another bot and those under the similarity floor,
    as today's are. Its past-time block, of the search whose hits it serves, is the
    answer's coverage to merge, for documents alone."""
    from server.knowledge.app.knowledge_search import handle_knowledge_search

    blocks: list[Coverage | None] = []

    async def search(top_k: int) -> KnowledgeSearchOutput:
        found = await handle_knowledge_search(asked.model_copy(update={"top_k": top_k}))
        blocks.append(found.coverage)
        return found

    first = await search(asked.top_k)
    knowledge = await _filtered_knowledge(first, search, plan, asked.top_k)
    section = knowledge.section
    section.pop("coverage", None)  # the answer's coverage merges it
    leg = knowledge_leg(knowledge.lexical, [], sources_unread=False, tier=knowledge.tier)
    past = blocks[-1]
    if past is not None:
        # It answers for documents; the kinds the search leaves out are the memory
        # section's block to name, not every kind a document read leaves out.
        past = past.model_copy(
            update={"kinds": [k for k in past.kinds or () if k.kind == "documents"]}
        )
    result = SectionResult("knowledge", section, leg, applied=list(knowledge.applied), past=past)
    result.notes.add(knowledge.notes)
    result.trimmed["below_floor"] = int(section.get(BELOW_FLOOR_DROPPED) or 0)
    return result


class ProfileSection(TypedDict, total=False):
    """The `profile` section of a search answer: the profile sections that match the
    question (`_ProfileSection`), or none with why (`skipped`, `error`, `cut_off`)."""

    results: list[dict[str, Any]]
    skipped: str
    error: str
    cut_off: str


class _ProfileSection:
    """Profile sections of the fan-out's namespaces; its leg names those the fan-out's
    limit left unread."""

    name = "profile"

    def applies(self, plan: SearchPlan) -> LegCoverage | None:
        if memory_filter(plan.input) is not None:
            return _skipped(self.name, "filtered_out")
        return (
            time_skip(self.name, plan)
            or filter_skip(self.name, plan)
            or order_skip(self.name, plan)
        )

    async def run(self, plan: SearchPlan) -> SectionResult:
        rows = await search_profile(  # By words, then by meaning
            plan.org,
            list(plan.namespaces),
            plan.query,
            top_k=plan.top_k,
            lexical=profile_hit_matches,
            scope=request_scope(),
        )
        section: ProfileSection = {"results": list(rows)}
        return _searched(self.name, section, plan.namespaces_skipped)


class _ConversationsSection:
    """Past-session turns by words and meaning. Given a `contains` it lists the turns that
    hold it, newest first, whatever words the question holds; under the `verbatim`
    recipe it ranks them by the question's words alone. Its rows carry no user bound the
    leg could apply, so a read scoped below the namespace gets no conversations. Its
    search matches a literal word-bounded, never as a whole identifier, and keeps no
    document address or every-word filter: under `contains_whole`, `match: "all"` or
    `uri_prefix`, and under a source filter, it is skipped. A search ordered by date lists
    the turns that hold its words newest first, by words alone, which it matches as
    `conversation.search` does: a query whose every word is shorter than three bytes
    finds no turn. With no word it lists the turns that hold its literal, else it is
    skipped (`no_query`)."""

    name = "conversations"

    def applies(self, plan: SearchPlan) -> LegCoverage | None:
        if memory_filter(plan.input) is not None:
            return _skipped(self.name, "filtered_out")
        if (skipped := time_skip(self.name, plan)) is not None:
            return skipped
        if plan.narrowed:
            return _skipped(self.name, "identity")
        if (skipped := filter_skip(self.name, plan, _CONVERSATION_FILTERS)) is not None:
            return skipped
        if plan.listing and plan.input.contains is None:
            return _skipped(self.name, "no_query")
        return None

    async def run(self, plan: SearchPlan) -> SectionResult:
        found = _unseen_turns(await _conversation_leg(_conversation_input(plan)), plan)
        assert found.coverage is not None  # the conversation search always finishes one
        # The search's own leg names what its own fan-out left unread; the hits are
        # counted once the answer-first rules served them.
        leg = found.coverage.legs[0].model_copy(update={"hits": None})
        return SectionResult(self.name, _conversations_section(found), leg)


class _TrackerSection:
    """Issues and pull requests of the tracker namespaces `build_plan` prepared; a
    scoped defect report gets the duplicate-check verdict."""

    name = "tracker"

    def applies(self, plan: SearchPlan) -> LegCoverage | None:
        if memory_filter(plan.input) is not None:
            return _skipped(self.name, "filtered_out")
        if (skipped := time_skip(self.name, plan)) is not None:
            return skipped
        if plan.narrowed:
            return _skipped(self.name, "identity")
        if (skipped := filter_skip(self.name, plan) or order_skip(self.name, plan)) is not None:
            return skipped
        if plan.named is not None and plan.tracker is None:
            # The named set holds none of the caller's tracker namespaces.
            return _skipped(self.name, "filtered_out")
        return None

    async def run(self, plan: SearchPlan) -> SectionResult:
        if isinstance(plan.tracker, Exception):
            raise plan.tracker
        section = await tracker_leg(plan.query, plan=plan.tracker, top_k=plan.top_k)
        return _searched(self.name, section)


class _LiveSection:
    """The asker's connected sources and the search operations of the live sources of the
    namespaces read (`search_ops`), all read live and stored only as the live handle of the
    connected-source hits a reply budget cuts (`parked.park_live`), each source its own
    leg (`live:<name>`) listed after the section's, the connected ones first. A caller
    with neither to search is skipped, for the connected sources' reason. The section's
    leg is searched when every source's leg was, partly searched when some were, and
    otherwise reads as its first source's leg; a source whose leg failed, missed its
    deadline or lost its hits in the publication check cuts only its own hits. Under an
    audience that narrows the request no connected source is searched, so a section leg
    searched whole reads partly searched for the audience. Each leg carries its wait for
    a rate limit or a breaker, and the section's leg the longest of them."""

    name = "live"

    def applies(self, plan: SearchPlan) -> LegCoverage | None:
        return (
            time_skip(self.name, plan)
            or filter_skip(self.name, plan, sources=True)
            or order_skip(self.name, plan)
        )

    async def run(self, plan: SearchPlan) -> SectionResult:
        namespaces = (
            [*plan.namespaces, plan.repo_namespace] if plan.repo_namespace else plan.namespaces
        )
        bodies = plan.input.bodies != "none"
        connected = asyncio.ensure_future(self._connected(plan, namespaces, bodies))
        operations = asyncio.ensure_future(self._operations(plan, namespaces, bodies))
        await gather_or_cancel(connected, operations)
        hits, connected_legs, skipped = connected.result()
        rows, row_legs = operations.result()
        if skipped and not row_legs:
            return SectionResult(self.name, None, _skipped(self.name, skipped))
        legs = (*connected_legs, *row_legs)
        state, reason = _live_state(legs)
        value = LiveSearchResults(results=hits, op_results=rows) if hits or rows else None
        waits = [r.retry_after_s for r in legs if r.retry_after_s is not None]
        return SectionResult(
            self.name,
            value,
            audience_marked(
                LegCoverage(
                    leg=self.name,
                    state=state,
                    reason=reason,
                    retry_after_s=max(waits, default=None),
                ),
                skipped == "audience",
            ),
            withheld={"unplaceable": sum(r.withheld.get("unplaceable", 0) for r in legs)},
            legs=[
                LegCoverage(
                    leg=name,
                    state=r.state,
                    reason=r.reason,
                    hits=r.rows,
                    ms=r.stats.elapsed_ms if r.stats else None,
                    retry_after_s=r.retry_after_s,
                )
                for name, r in zip(_live_leg_names(legs), legs, strict=True)
            ],
            live_legs=legs,
        )

    async def _connected(
        self, plan: SearchPlan, namespaces: Sequence[str], bodies: bool
    ) -> tuple[list[LiveSearchHit], tuple[LegResult, ...], str | None]:
        """The hits and legs of the asker's connected sources, and the reason none was
        searched, which the section is skipped for when no search operation has a leg:
        `audience` under an audience that narrows the request, whether or not the caller
        has a connected source there, `not_permitted` when the request cannot carry the
        search otherwise, `not_configured` when the caller has no connected source there;
        None when they were searched."""
        # Under a source filter only the selected sources are asked.
        found = await live_search.search(
            plan.org,
            list(namespaces),
            plan.query,
            top_k=plan.top_k,
            selection=(
                None
                if plan.selection is None
                else [(s.namespace, s.name) for s in plan.selection.sources]
            ),
            deadline_s=plan.live_deadline_s,
        )
        if found is None:
            return [], (), "not_configured"
        if found.reason:
            return [], (), "audience" if reach.narrowed() else "not_permitted"
        with private_work() if request_work.mirror_marked() else nullcontext():
            found = await live_search.publish(found)
            hits = [
                LiveSearchHit(
                    id=hit.id,
                    title=hit.title,
                    url=hit.url,
                    provider=hit.provider,
                    content=hit.content if bodies else "",
                    source=LiveSourceRef(
                        namespace=part.authority.source.namespace,
                        name=part.authority.source.name,
                    ),
                )
                for part in found.contributions
                for hit in part.hits
            ]
        return hits, found.legs, None

    async def _operations(
        self, plan: SearchPlan, namespaces: Sequence[str], bodies: bool
    ) -> tuple[list[LiveRowHit], list[LegResult]]:
        """The rows and legs of the live sources' search operations (`search_ops`); none
        under a source filter, which selects no live source."""
        if plan.selection is not None:
            return [], []
        return await search_ops.search(
            plan.org,
            namespaces,
            plan.query,
            top_k=plan.top_k,
            deadline_s=plan.live_deadline_s,
            bodies=bodies,
        )


def _live_state(legs: Sequence[LegResult]) -> tuple[LegState, str | None]:
    """The live section's state: `searched` when every source's leg searched (or there
    was none), `partial` when some served, whose legs say why, else the state and reason
    of the first leg."""
    if all(r.state == "searched" for r in legs):
        return "searched", None
    if any(r.state in SERVED_STATES for r in legs):
        return "partial", None
    return legs[0].state, legs[0].reason


def _live_leg_names(legs: Sequence[LegResult]) -> list[str]:
    """`live:<source name>` for each leg, or `live:<namespace>/<source name>` for names
    two legs share, the namespace cut from the left to fit the leg name's bound. Names
    the cut leaves equal end in `#<n>`, the n-th of them; a source name has no `#`."""
    shared = Counter(r.source_name for r in legs)
    names = [
        live_leg_name(r.namespace, r.source_name)
        if shared[r.source_name] > 1
        else f"live:{r.source_name}"[:LEG_CHARS]
        for r in legs
    ]
    equal = Counter(names)
    seen: Counter[str] = Counter()
    for i, (r, name) in enumerate(zip(legs, names, strict=True)):
        if equal[name] > 1:
            seen[name] += 1
            names[i] = live_leg_name(r.namespace, r.source_name, f"#{seen[name]}")
    return names


for _section in (
    _MemorySection(),
    _KnowledgeSection(),
    _ProfileSection(),
    _ConversationsSection(),
    _TrackerSection(),
    catalog_section.CatalogSection(),
    _LiveSection(),
):
    register_section(_section)


def _unserved(plan: SearchPlan, result: SectionResult | None) -> dict[str, Any]:
    """The section of a corpus that served no search: one the request left out, one
    its `applies` skipped, or the error or cut its result carries."""
    if result is None:
        return dict(NOT_SELECTED)
    if result.value is None:
        narrowed = memory_filter(plan.input)
        return not_searched(narrowed) if narrowed is not None else {"results": []}
    return dict(result.value)


# The time the publication check of a knowledge search over mirrored items keeps before
# the deadline: the sections stop that much earlier.
# not a setting: the op's latency budget is the knob; this only splits its end
PUBLICATION_RESERVE_S = 0.25


async def search_sections(plan: SearchPlan, deadline: Deadline) -> tuple[dict[str, Any], Coverage]:
    """The assembled loom_search payload for `plan` and its coverage before
    `finish_coverage`: one leg per section the plan selects, in their order, each with
    the hits it served and the hits the answer-first rules held back. Every section
    reads the namespaces of `plan`, and the knowledge section leaves out the rules
    promoted for a bot other than the one `request_rule_agent(plan.agent)` names.

    A read of mirrored items (the knowledge scope `build_plan` prepared) runs every
    section as private work, and its knowledge section's publication check runs once
    every section answered, so a permission revoked meanwhile is caught, under the same
    deadline (`finish_section`): cut there, nothing of its searches is served. The
    sections then stop `PUBLICATION_RESERVE_S` before the deadline, so one that runs to
    it leaves the check its time.

    Under `reviewed_only` or `entity_type` the memory section alone runs, with the field,
    so its check filters the rows before the cut; the others report themselves skipped,
    and knowledge, profile and conversations answer `not_searched`. A refusal of the
    memory leg is raised, since a section error would read as an empty filtered answer;
    so are a query too long to embed and a cancellation.

    The memory rows kept for a session, branch or person off the request's line are left
    out unless `include_scoped` (`serve_line.drop_off_line_search_hits`). `since` and
    `until` reach the memory leg, its repository decisions, the knowledge leg and its
    repository documents; the profile, conversation and tracker legs take no date. A
    leading home fact withholds none of the turns a search for exact text found."""
    # The source access of a read of mirrored items, None for any other read.
    mirrored = plan.knowledge[1] if plan.knowledge and plan.knowledge[1].marked else None
    sections_deadline = deadline if mirrored is None else Earlier(deadline, PUBLICATION_RESERVE_S)
    # Under the Postgres authority all the sections' reads count on one scan slot claim.
    # The knowledge section's renders recheck one page, whose asks they count together.
    # Each counting section opens its own tally: what one leg's reads withheld for the
    # audience marks no other leg.
    with (
        nullcontext() if mirrored is None else private_work(),
        scan_slots.counting(plan.org),
        permission_recheck.one_page(),
    ):
        results = {r.name: r for r in await run_sections(plan, sections_deadline)}
        _raise_fatal(results.values(), input=plan.input)
        knowledge = results.get("knowledge")
        if mirrored is not None and knowledge is not None and knowledge.leg.state in SERVED_STATES:
            (first, sources, tally), read = knowledge.value, mirrored
            knowledge = await finish_section(
                knowledge, lambda: _published_section(first, read, plan, sources, tally), deadline
            )
            _raise_fatal([knowledge], input=plan.input)
            results["knowledge"] = knowledge
        if plan.repo_cut:
            # Neither leg counted the repository's documents or decisions it lost.
            for result in results.values():
                result.audience_lost = True
        note_dropped(results.values())

        # The QA verdict leads when the question is a defect report.
        payload: dict[str, Any] = {}
        tracker = results.get("tracker")
        if (
            tracker is not None
            and tracker.leg.state in SERVED_STATES
            and isinstance(tracker.value, dict)
        ):
            payload["tracker"] = tracker.value
        payload["memory"], models, settled, moved = _served_memory(plan, results.get("memory"))
        _serve_the_others(plan, results, payload)

        home = memory_home(plan)
        lead = answer_first(
            payload,
            home,
            explain=plan.input.explain,
            moved=moved,
            keep_conversations=None if _exact_text(plan) else TURNS_BESIDE_A_LEAD,
        )
        held: dict[str, dict[str, int]] = payload.pop(HELD_BACK, {})
        if "tracker" in payload:
            # After the trimming: only a knowledge hit the answer serves stands for its issue.
            payload["tracker"] = drop_documented_issues(payload["tracker"], payload["knowledge"])
        # The memory, document, catalogue and tracker hits carry their labels from their legs.
        await label_sections(plan.org, payload, namespace=plan.namespace)
        read_in = _served_models(payload, models)  # memory.ask's order, not `kinds_first`'s
        # `kinds_first` does not reorder a later page
        page = plan.input.page.strip()
        _serve_kinds_first(payload, models, [] if page else plan.input.kinds_first, lead)
        _note_code_of_served(payload["memory"])
        _note_marks_of_served(payload["knowledge"])
        _note_folds_of_served(payload["knowledge"], knowledge)
        if settled is not None:
            _render_reader(payload, read_in, plan, settled.query)
        payload[SERVED_MEMORY_HITS] = _served_models(payload, models)
        if payload["memory"].get("private_results"):
            payload[SERVED_PRIVATE_HITS] = results["memory"].value.private_results
        if (memory := results.get("memory")) is not None and memory.leg.state in SERVED_STATES:
            payload[SERVED_PASS_TYPE_CHECK] = memory.value._pass_type_check
        payload[SERVED_APPLIED] = [
            a for r in results.values() if r.leg.state in SERVED_STATES for a in r.applied
        ]
        payload[SERVED_PAST] = [
            r.past for r in results.values() if r.leg.state in SERVED_STATES and r.past
        ]
        payload[SERVED_LOOKED] = {r.name: r.looked for r in results.values()}
        if knowledge is not None:
            # The rechecks are named for the hits the answer serves, after every step
            # above that leaves hits out.
            knowledge.notes = permission_recheck.served_notes(
                knowledge.notes, [hit["ref"] for hit in payload["knowledge"].get("results", ())]
            )
        return payload, _coverage(
            results.values(),
            payload,
            held,
            cut=reach.audience_cut(),
            withheld=reach.withheld_counts(),
        )


def _render_reader(
    payload: dict[str, Any], rows: list[_MemorySearchHit], plan: SearchPlan, query: str
) -> None:
    """Render the memory section's reader block from `rows`, those left after trimming,
    through their models: the dumps hide the score_components the restatement notes read.
    The repository's rows are labelled, unless the search is addressed to it. When private
    notes of another namespace are among them, `SERVED_TEAM_BLOCK` holds the block without."""
    memory, home = payload["memory"], memory_home(plan)

    def fields(rows: list[_MemorySearchHit]) -> dict[str, str]:
        block, fenced = reader_block(
            [marked(m, READER_EXCERPT_CHARS) for m in rows],
            query,
            label_namespace="" if plan.repo_namespace == home else plan.repo_namespace,
            namespace=home,
        )
        if not memory.get("reader_instructions"):
            return {"reader_block": block}
        # Said of the block as rendered here: the rows trimmed may hold every copy.
        return {"reader_block": block, "reader_instructions": reader_instructions(fenced=fenced)}

    team = private_notes.team_rows(rows, plan.namespace)
    if len(team) < len(rows):
        payload[SERVED_TEAM_BLOCK] = fields(team)
    memory.update(fields(rows))


# Each dumped memory row and its search model, by the row's id. Holding the row keeps its
# id from being reused, so a step that copied a row would fail the lookup.
_Models = dict[int, tuple[dict[str, Any], _MemorySearchHit]]


def _served_memory(
    plan: SearchPlan, result: SectionResult | None
) -> tuple[dict[str, Any], _Models, MemorySearchInput | None, frozenset[int]]:
    """The memory section as the payload carries it, each decision row with where its
    quote was said (`decision_quote`), its rows' search models, the input the search ran
    (the block renders with its sanitized query, as memory.search does; None when the
    section served no search) and the ids of the rows the search moved for stale code."""
    if result is None or result.leg.state not in SERVED_STATES:
        return _unserved(plan, result), {}, None, frozenset()
    found = result.value
    dumped = found.model_dump()
    dumped.pop("coverage", None)  # at another time, the answer's coverage merges it
    models: _Models = {}
    for d, m in zip(dumped["results"], found.results, strict=True):
        models[id(d)] = (d, m)
        if (quote := decision_quote(m._quote)) is not None:
            d["quote"] = quote.model_dump()
    moved = frozenset(i for i, (_, m) in models.items() if code_change.moved_for_stale_code(m))
    # The next page names the readable names alone: the answer names no other, and is
    # shaped as this one is.
    section = memory_section(
        dumped, plan.query, memory_home(plan), plan.named or (), request=plan.input
    )
    return drop_flagged_hits(section), models, found._settled_input, moved


def memory_section(
    dumped: dict[str, Any],
    query: str,
    namespace: str,
    namespaces: Sequence[str] = (),
    *,
    request: SearchInput | None = None,
) -> dict[str, Any]:
    """A dumped `memory.search` answer as the memory section of a `search.query` answer
    to `query`, the memory search addressed to `namespace`: its `next_page` handle as the
    section's `cut`, whose `next` reads the memory leg's next page there, where it is
    parked, over the same named `namespaces`, shaped as `request` asks
    (`shaping_arguments`), for the `entity_type` it named, which the page's `type_check`
    is read against, and for the audience the search named (`reach.sent_argument`); no
    `cut` when it has none."""
    out = dict(dumped)
    if next_page := out.pop("next_page", ""):
        arguments: dict[str, Any] = {
            "page": next_page,
            "query": query,
            "namespace": namespace,
            "sections": ["memory"],
            **reach.sent_argument(),
        }
        if namespaces:
            arguments["namespaces"] = list(namespaces)
        if request is not None:
            arguments.update(shaping_arguments(request))
            if request.entity_type:
                arguments["entity_type"] = request.entity_type
        cut = Cut(reason="limit", next=NextCall(op="search.query", arguments=arguments))
        out["cut"] = cut.model_dump(exclude_none=True)
    return out


def decision_quote(t: TrustFields | None) -> DecisionQuoteHit | None:
    """Where a decision hit's outcome quote was said, from its trust fields read with the
    quote, and the read of the quoted document, for the audience the search named
    (`reach.sent_argument`); None for a hit with no quote or whose document the caller
    cannot read (`TrustFields.quote_source`). The quoted words are left out: memory.get
    of the decision serves them."""
    if t is None or t.quote is None or t.quote_source is None:
        return None
    q, (namespace, uri) = t.quote, t.quote_source
    return DecisionQuoteHit(
        source_title=t.source_title[:SOURCE_TITLE_CHARS],
        speaker=q.speaker,
        said_at=q.said_at,
        offset_start_ms=q.offset_start_ms,
        recording_file=q.recording_file,
        offset_text=q.offset_text,
        link=q.link,
        link_kind=q.link_kind,
        next=NextCall(
            op="knowledge.get",
            arguments={"source_uri": uri, "namespace": namespace, **reach.sent_argument()},
        ),
    )


def _serve_the_others(
    plan: SearchPlan, results: dict[str, SectionResult], payload: dict[str, Any]
) -> None:
    """The knowledge, profile, conversations, catalog and live sections of `payload`. The
    catalog section is absent when the plan left it out."""
    for name in ("knowledge", "profile", "conversations"):
        section = results.get(name)
        if section is not None and section.leg.state in SERVED_STATES:
            payload[name] = section.value
        else:
            payload[name] = _unserved(plan, section)
    catalog = results.get(catalog_section.SECTION)
    if catalog is not None:
        served = catalog.leg.state in SERVED_STATES
        payload[catalog_section.SECTION] = catalog.value if served else _unserved(plan, catalog)
    live = results.get("live")
    if live is not None and live.leg.state in SERVED_STATES:
        payload[SERVED_LIVE_LEGS] = live.live_legs
        if live.value is not None:
            payload["live"] = live.value


def _coverage(
    results: Iterable[SectionResult],
    payload: dict[str, Any],
    held: dict[str, dict[str, int]],
    *,
    cut: bool = False,
    withheld: Mapping[WithheldReason, int] | None = None,
) -> Coverage:
    """One leg per section result, in order, as its section set it: a served leg with the
    hits its section serves and what its literal passes did for the first of them
    (`literal_coverage`), and the hits the answer-first rules held back (`held`, per
    section and reason), which count as trims of the answer. Every section's coverage
    notes join the block in the same order. `cut`: the request's audience cut a namespace
    some section would have read, so every leg searched whole reads partly searched for
    the audience (`audience_marked`), once every section finished, but a section's that
    counted what the audience cost it, which reads so when part of that went uncounted
    (`SectionResult.audience_lost`). `withheld`: what the request withheld beyond its
    sections (`reach.withheld_counts`)."""
    cov = Coverage(complete=True, summary="")
    for reason, n in (withheld or {}).items():
        coverage_withhold(cov, reason, n)
    for result in results:
        leg = result.leg
        if leg.state in SERVED_STATES:
            served = payload.get(result.name)
            leg.hits = _hit_count(served)
            if result.literal is not None:
                leg.literal = literal_coverage(result.literal, _first_matched_by(served))
        leg.held_back = held_back_of(held.get(result.name, {}))
        lost = cut if result.audience_lost is None else result.audience_lost
        coverage_add_leg(cov, audience_marked(leg, lost))
        for extra in result.legs:
            coverage_add_leg(cov, audience_marked(extra, cut))
        for reason, n in result.withheld.items():
            coverage_withhold(cov, reason, n)
        for trimmed, n in result.trimmed.items():
            coverage_trim(cov, trimmed, n)
        cov.sources.extend(result.sources)
        coverage_notes(cov, result.notes)
    for counts in held.values():
        for why, n in counts.items():
            coverage_trim(
                cov, "below_floor" if why == "below_precision_floor" else "answer_first", n
            )
    return cov


def _hit_count(section: Any) -> int:
    rows = (
        section.get("results") if isinstance(section, dict) else getattr(section, "results", None)
    )
    return len(rows) if isinstance(rows, list) else 0


def _first_matched_by(section: Any) -> Sequence[str]:
    """How the first hit a served section holds matched (`matched_by`); () for none."""
    rows = section.get("results") if isinstance(section, dict) else None
    first = rows[0] if isinstance(rows, list) and rows else None
    return (first.get("matched_by") or ()) if isinstance(first, dict) else ()


# The key `search_sections` returns the search models of the served memory rows under.
# It is no section of the answer: the op's handler takes it off the payload and keeps the
# models on the output (`SearchOutput._memory_hits`). The models ride in the payload, not
# beside it, so a function that stands in for the fan-out returns sections alone.
SERVED_MEMORY_HITS = "_memory_hits"
# The same for the caller's private notes beside them (`SearchOutput._private_hits`).
SERVED_PRIVATE_HITS = "_private_hits"
# The same for the type check of the memory search's own pass
# (`SearchOutput._memory_type_check`).
SERVED_PASS_TYPE_CHECK = "_pass_type_check"
# The section's reader fields without the private notes among its rows, set when it holds
# any (`SearchOutput._team_part`).
SERVED_TEAM_BLOCK = "_team_block"
# The same for the live legs the live section served (`SearchOutput._live_legs`).
SERVED_LIVE_LEGS = "_live_legs"
# The payload key of the request options the served sections served otherwise than sent,
# which the answer's `applied` names.
SERVED_APPLIED = "_applied"
# The payload key of the past-time blocks of the sections served at the request's time,
# which the answer's coverage merges (`past_time.merged_coverage`).
SERVED_PAST = "_past"
# The payload key of what each section did not read (`SectionResult.looked`), by its name,
# for the sentence of an answer that found nothing.
SERVED_LOOKED = "_looked"


def _served_models(
    payload: dict[str, Any], models: dict[int, tuple[dict[str, Any], _MemorySearchHit]]
) -> list[_MemorySearchHit]:
    """The search models of the memory rows served (`models`, by the dumped row's id), in
    the order they are served."""
    return [models[id(d)][1] for d in payload["memory"].get("results") or []]


def _serve_kinds_first(
    payload: dict[str, Any],
    models: dict[int, tuple[dict[str, Any], _MemorySearchHit]],
    kinds_first: list[str],
    lead: Lead,
) -> None:
    """Serve the memory rows of the named kinds first, in place. A row `keeps_served_place`
    names keeps its position, as do the home fact `answer_first` leads with and, under
    `explain`, the rows it would have withheld, so `explain` serves the order served
    without it with those rows in their places."""
    tags = kind_tags(kinds_first)
    rows = payload["memory"].get("results") or []
    if not tags or not rows:
        return
    held = {id(models[id(d)][1]) for d in rows if d is lead.row or id(d) in lead.kept_by_explain}
    served = serve_kinds_first(
        _served_models(payload, models), tags, lambda m: id(m) in held or keeps_served_place(m)
    )
    dump_of = {id(m): d for d, m in models.values()}
    payload["memory"]["results"] = [dump_of[id(m)] for m in served]


def _note_code_of_served(memory: dict[str, Any]) -> None:
    """Set the memory section's `code_note` from the rows left after trimming: the
    search's own is of every row it served. A failed leg's section has none."""
    if "code_note" in memory:
        states = (str(h.get("code_state") or "") for h in memory["results"])
        memory["code_note"] = code_change.compared(states)


def _note_folds_of_served(knowledge: dict[str, Any], result: SectionResult | None) -> None:
    """Set the knowledge section's `dedupe_collapsed` from the hits left after trimming,
    and count those with the passages `collapse_documents` folded into them (`result`'s
    `documents_folded`) in `loom.search.collapsed_total`: a copy of a hit the trims left
    out is not served."""
    hits = [h for h in knowledge.get("results") or () if isinstance(h, dict)]
    if folded := hit_copies.dumped_folds(hits):
        knowledge["dedupe_collapsed"] = folded
    else:
        knowledge.pop("dedupe_collapsed", None)
    by_ref: Mapping[str, int] = result.documents_folded if result is not None else {}
    documents = sum(by_ref.get(str(h.get("ref")), 0) for h in hits)
    metrics.record_search_collapsed({**folded, "document": documents})


def _note_marks_of_served(knowledge: dict[str, Any]) -> None:
    """Set the knowledge section's `code_note` from the hits left after trimming, and
    name on the request's row those an open mark ranked lower: the search's own note is
    of every hit it served. A failed or skipped leg's section has neither."""
    if "code_note" in knowledge:
        hits = knowledge["results"]
        knowledge["code_note"] = mark_notes.once_per_reply(hits)
        request_work.note_served_hits(
            (h["namespace"], h["source_uri"], h["chunk_idx"]) for h in hits
        )
