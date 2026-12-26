"""search: the loom_search fan-out as a registry operation (wire models in
server/memory/api/models_loom_search.py; the legs and assembly in memory/app/loom_search)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any, NamedTuple

from server.auth import reach
from server.core.diagnostics import private_work
from server.core.errors import ValidationError
from server.core.past_time import merged_coverage
from server.core.read_envelope import (
    SERVED_STATES,
    UNREAD_REASONS,
    Applied,
    Coverage,
    CoverageView,
    NextCall,
    coverage_add_leg,
    finish_coverage,
)
from server.core.request_work import mirror_marked
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import links_expand
from server.knowledge.app.knowledge_search import refuse_past_facets
from server.knowledge.app.repo_docs import RepoSearchRequest
from server.knowledge.domain.documents import check_search_limits
from server.knowledge.domain.search_match import check_every_token
from server.memory.api.models_loom_search import (
    SEARCH_HIT_FIELDS,
    SearchInput,
    SearchOutput,
    memory_filter,
)
from server.memory.api.models_search import TypeCheck
from server.memory.app import private_notes, searched
from server.memory.app.loom_search import parked
from server.memory.app.loom_search.fanout import (
    ANSWER_MATCHES,
    SERVED_APPLIED,
    SERVED_LIVE_LEGS,
    SERVED_LOOKED,
    SERVED_MEMORY_HITS,
    SERVED_PASS_TYPE_CHECK,
    SERVED_PAST,
    SERVED_PRIVATE_HITS,
    SERVED_TEAM_BLOCK,
    clears_floor,
    memory_home,
    memory_section,
    search_sections,
)
from server.memory.app.loom_search.plan import (
    build_plan,
    continued_order,
    instants_asked,
    served_order,
)
from server.memory.app.loom_search.sections import BudgetDeadline, SearchPlan
from server.memory.app.search import date_window, type_check
from server.memory.app.search.output import page_expired_output
from server.memory.app.search_pages import PAGE_VERSION, ParkedPage
from server.memory.domain.search_types import Looked, NotesRead, RecentNote
from server.observability import metrics
from server.observability.invocation import call_transport
from server.operations import read_projection


def _page_expired(input: SearchInput) -> SearchOutput:
    """The answer to a `page` that is unknown, expired, of a version this build does not
    read or parked for another principal: empty, `page_expired`, its memory section the
    memory leg's own answer to an expired page, and no leg run, so the caller runs the
    search again rather than reading a later page's other sections as the whole answer."""
    return SearchOutput.model_validate(
        {
            "coverage": parked.expired_coverage("memory", view=input.coverage),
            "memory": memory_section(
                page_expired_output().model_dump(), input.query, input.namespace
            ),
            "abstain_code": "page_expired",
        }
    )


async def handle_search(input: SearchInput) -> SearchOutput:
    """The sections for `input.query`, addressed to the namespace the transport
    authorized (`build_plan`), run under one deadline taken from the op's latency budget
    (`BudgetDeadline`), with the coverage of every section's leg; with `expand`, each
    knowledge hit served carries its linked items (`links_expand`). At another time the
    sections that read then answer, and the coverage adds their merged past-time block
    (`_at_a_time`). An answer with no hit says where it looked (`_where`)."""
    _refuse_unsearchable(input)
    # A page continues the call that parked it in the order that call was served in, and
    # does not run the order rule: the build that served it may have taken a query with
    # no word and no filter, which any other call is refused for. A memory page continues
    # a search by relevance, the one order that searches memory, whatever words its query
    # holds; a listing's page continues one by date (`parked.search_query_recent_page`).
    # A first call is checked for its limits here, before it is planned; a page once its
    # version is read.
    if input.page.strip():
        served = continued_order(input, "relevance")
    else:
        check_search_limits(
            top_k=input.top_k, sources=input.sources, kinds=input.kinds, exclude=input.exclude
        )
        served = served_order(input)
    memory_page = None
    if input.page.strip():
        # A page reads what is held now: `page` is one of the arguments a time field is
        # refused beside, so this refuses one before the page is read, and returns None
        # otherwise.
        instants_asked(input, served.order)
        # A page of the memory leg's ranked tail continues the fan-out; one of the hits a
        # reply budget cut is served from its parked refs alone.
        found = await parked.read_page("search.query", input.org, input.namespace, input.page)
        version = found[2].get("v") if found is not None else None
        if found is None or version not in _PAGE_VERSIONS:
            return _page_expired(input)
        _refuse_another_type(input, found)
        if version == parked.PAGE_VERSION_REFS:
            page = await parked.search_query_page(input, found)
            if page is None:
                return _page_expired(input)
            return _with_team_part(page, input, searched.Told())
        if version == parked.PAGE_VERSION_RECENT:
            page = await parked.search_query_recent_page(input, found)
            return page if page is not None else _page_expired(input)
        if found[2].get("op"):
            # Another op's cut parked it: its hits are that op's items, which only it serves.
            return _page_expired(input)
        # The pages above run on their first call's stored arguments, which a setting
        # lowered since must not refuse; a memory page searches with this call's own.
        check_search_limits(
            top_k=input.top_k, sources=input.sources, kinds=input.kinds, exclude=input.exclude
        )
        memory_page = found
    listed_at = datetime.now(UTC)
    plan = await build_plan(input, parked=memory_page, served=served)
    expanding = await expanding_for(input, plan)
    payload, cov = await search_sections(plan, BudgetDeadline())
    recent = await _listing(input, plan, payload, listed_at) if plan.order == "recent" else None
    with private_work() if mirror_marked() else nullcontext():
        _record_gap_miss(plan, payload, cov)
        memory = _MemoryServed.take(payload)
        team_block = payload.pop(SERVED_TEAM_BLOCK, None)
        live_legs = payload.pop(SERVED_LIVE_LEGS, ())
        pasts = payload.pop(SERVED_PAST, [])
        looked = defaultdict(Looked, payload.pop(SERVED_LOOKED, {}))  # none from a stand-in
        # Last of all, so no linked item moves, adds or drops a hit.
        hits = (payload.get("knowledge") or {}).get("results") or []
        expanded = await links_expand.decorate(
            input.org, input.namespace, expanding, hits, op="search.query"
        )
        if expanded is not None:
            coverage_add_leg(cov, expanded)
        coverage, counted = _answer_coverage(plan, cov, pasts, payload)
        metrics.record_coverage("search.query", coverage)
        applied = _applied(plan, payload, expanding)
        out = SearchOutput.model_validate(
            {
                **payload,
                "coverage": coverage,
                "applied": applied,
                "namespaces_unread_count": plan.unread_count,
                "facet_counts": counted,
            }
        )
        memory.keep(out)
        out._live_legs = live_legs
        out._repo_namespace = plan.repo_namespace
        out._named = plan.named
        out._memory_home = memory_home(plan)
        out._recent = recent
        return _with_team_part(
            out, input, await _where(plan, cov, looked, out), team_block, looked["memory"].home
        )


class _MemoryServed(NamedTuple):
    """What the memory section hands its answer beside the section, taken off the payload
    (`take`): the search models of its rows, those of the caller's private notes, and
    the type check of the memory search's own pass, which a cut parks with the rows it
    leaves out."""

    hits: list[Any]
    private_hits: list[Any]
    pass_check: TypeCheck | None

    @classmethod
    def take(cls, payload: dict[str, Any]) -> _MemoryServed:
        """Taken off `payload`; none from a stand-in fan-out."""
        return cls(
            payload.pop(SERVED_MEMORY_HITS, []),
            payload.pop(SERVED_PRIVATE_HITS, []),
            payload.pop(SERVED_PASS_TYPE_CHECK, None),
        )

    def keep(self, out: SearchOutput) -> None:
        """Kept on `out`, never on the wire."""
        out._memory_hits = self.hits
        out._private_hits = self.private_hits
        out._memory_type_check = self.pass_check


def _refuse_another_type(input: SearchInput, found: ParkedPage) -> None:
    """Refuse a call for a page of the hits a reply budget cut or of a listing by date that
    names another `entity_type` than its first call: these pages serve what that call kept,
    by its stored arguments."""
    blob = found[2]
    if blob.get("v") in (parked.PAGE_VERSION_REFS, parked.PAGE_VERSION_RECENT):
        type_check.refuse_another_type(
            input.entity_type, (blob.get("args") or {}).get("entity_type")
        )


def _applied(
    plan: SearchPlan, payload: dict[str, Any], expanding: links_expand.Expanding | None
) -> list[Applied]:
    """What the answer served in place of what was asked: the plan's order, live and
    recheck clamps, the sections' (taken off `payload`) and `expand`'s."""
    applied = [
        a for a in (plan.order_applied, plan.live_applied, plan.recheck_applied) if a is not None
    ]
    applied += payload.pop(SERVED_APPLIED, [])
    applied += expanding.applied if expanding is not None else ()
    return applied


def _with_team_part(
    out: SearchOutput,
    input: SearchInput,
    where: searched.Told,
    block: dict[str, str] | None = None,
    home: str = "",
) -> SearchOutput:
    """`out`, saying `where` it looked, with what the team's ledger row counts of it
    (`private_notes.team_part`) when it serves private notes or says otherwise to the team:
    its memory section without them, those an `all_mine` search ranked among its results
    included, whose reader fields are then `block`, and without `home`, the caller's home
    an `entity_type` left unread or checked on its ranked hits alone, in its `type_check`."""
    out.searched = where.own
    ranked = out.memory.get("results") or []
    rows = private_notes.team_rows(ranked, input.namespace)
    named = out.memory.get("private_results") or home
    if len(rows) < len(ranked) or named or where.own != where.team:
        memory = {k: v for k, v in out.memory.items() if k != "private_results"}
        if home and isinstance(check := memory.get("type_check"), dict):
            team_check = type_check.without(TypeCheck.model_validate(check), home)
            memory["type_check"] = team_check.model_dump()
        team = {**memory, "results": rows, **(block or {})}
        out._team_part = out.model_copy(update={"memory": team, "searched": where.team})
    return out


async def _where(
    plan: SearchPlan, cov: Coverage, looked: Mapping[str, Looked], out: SearchOutput
) -> searched.Told:
    """Where the search looked, when no section holds a hit, or over MCP only the nearest
    memories of a memory section that abstained: the namespaces its memory and knowledge
    sections read (`_reads`), less what each that answered left unread (`looked`). Beside a
    private note of theirs the caller reads nothing, which the team's ledger does not say.
    Nothing for a later page, whose first page answered, nor when neither of the two ran."""
    ran = {leg.leg for leg in cov.legs if leg.state != "skipped"}
    answered = {leg.leg for leg in cov.legs if leg.state in SERVED_STATES}
    nearest = bool(out.memory.get("abstain")) and call_transport() == "mcp"
    ranked = [] if nearest else out.memory.get("results") or []
    others = any(leg.hits for leg in cov.legs if leg.leg != "memory")
    found = others or private_notes.team_rows(ranked, plan.namespace)
    if found or plan.input.page.strip() or ran.isdisjoint(("memory", "knowledge")):
        return searched.Told()
    read: list[str] = []
    whole: list[str] = []
    unread: list[str] = []
    for leg, namespaces, joined in _reads(plan):
        if leg in answered and not (joined and looked[leg].repo_dropped):
            read.extend(looked[leg].read(namespaces))
            whole.extend(looked[leg].whole(namespaces))
            unread.extend(looked[leg].failed)
        elif leg in ran:
            unread.extend(namespaces)
    notes: NotesRead = ""
    if "memory" in answered:
        notes = looked["memory"].notes
    elif "memory" in ran and plan.instants is None:
        notes = "cut"
    told = await searched.told(
        "search.query", plan.org, memory_home(plan), read, whole=whole, unread=unread, notes=notes
    )
    return told._replace(own="") if ranked or out._private_hits else told


def _reads(plan: SearchPlan) -> list[tuple[str, Sequence[str], bool]]:
    """The reads of `plan`'s memory and knowledge sections: the section, the namespaces, and
    whether it is the read of a code scope's repository that joins the section's own, which
    can be dropped without failing the section (`Looked.repo_dropped`)."""
    repo = [plan.repo_namespace] if plan.repo_namespace else []
    own: Sequence[str] = plan.namespaces
    joined = repo
    request = plan.knowledge[0] if plan.knowledge is not None else None
    if isinstance(request, RepoSearchRequest):
        own = request.base.namespaces
        # None join a search filtered by source or link, nor one ordered by date.
        joined = repo if request.extra is not None or request.dropped else []
    return [
        ("memory", plan.namespaces, False),
        ("memory", repo, True),
        ("knowledge", own, False),
        ("knowledge", joined, True),
    ]


def _refuse_unsearchable(input: SearchInput) -> None:
    """Refuses, before any leg runs, a request no section may answer: a review filter
    beside unit bodies, an unknown hit field, a date window that ends before it starts, a
    `match: "all"` query of more words than it takes, or facets beside a time field."""
    if input.reviewed_only and input.bodies == "unit":
        # Refused before any read: a unit body is document text, which no review covers.
        raise ValidationError("reviewed_only cannot be combined with bodies")
    # The transport projects the hits once their receipts are committed.
    read_projection.resolve_names(SEARCH_HIT_FIELDS, input.fields)
    # Refused before any leg runs, so no section answers it as its own error.
    date_window.window(input)  # refuses `until` earlier than `since`
    if input.match == "all":
        check_every_token(knowledge_bm25.tokenize(input.query))
    if input.known_as_of is not None or input.as_of is not None:
        refuse_past_facets(input.facets, input.facet_counts)


def _answer_coverage(
    plan: SearchPlan, cov: Coverage, pasts: Sequence[Coverage], payload: dict[str, Any]
) -> tuple[Coverage, dict[str, Any] | None]:
    """The answer's coverage block: its legs' coverage, finished, merged with `pasts`, the
    past-time blocks of the sections that read at another time when the plan asked for one
    (`_at_a_time`), and incomplete for a named set the caller reads none of; with the
    knowledge section's facet counts, taken out of `payload`'s section since they answer
    the request, which the block then says (`facet_counts_scope`)."""
    empty = not any(leg.hits for leg in cov.legs)
    narrowed = reach.narrowed()
    if plan.instants is not None:
        past = merged_coverage(plan.instants, pasts, namespace=plan.namespace)
        coverage = _at_a_time(cov, past, empty=empty, view=plan.view, narrowed=narrowed)
    else:
        coverage = finish_coverage(cov, empty=empty, view=plan.view, narrowed=narrowed)
    if plan.named == ():
        # A named set the caller reads none of: nothing it asked for was searched.
        coverage = coverage.model_copy(update={"complete": False})
    counted = (payload.get("knowledge") or {}).pop("facet_counts", None)
    if counted is not None:
        coverage.facet_counts_scope = "filters"
    return coverage, counted


def _at_a_time(
    cov: Coverage, past: Coverage, *, empty: bool, view: CoverageView, narrowed: bool = False
) -> Coverage:
    """The coverage of an answer at another time: its legs' block, finished as today's
    is, with the past-time fields of `past`, the merged block of its sections that read
    then; complete when both are, and `past`'s sentence first."""
    legs = finish_coverage(
        cov, empty=empty, view=view, past_complete=past.complete, narrowed=narrowed
    )
    return legs.model_copy(
        update={
            "clock": past.clock,
            "known_as_of": past.known_as_of,
            "record_defaulted": past.record_defaulted,
            "as_of": past.as_of,
            "namespace": past.namespace,
            "kinds": past.kinds,
            "gaps": [*past.gaps, *legs.gaps],
            "todays": past.todays,
            "precision": past.precision,
            "retention_days": past.retention_days,
            "valid_basis": past.valid_basis,
            "summary": f"{past.summary} {legs.summary}",
        }
    )


# The parked pages a `search.query` page reads: the memory leg's own, a cut reply's refs,
# and a listing ordered by date.
_PAGE_VERSIONS = frozenset({PAGE_VERSION, parked.PAGE_VERSION_REFS, parked.PAGE_VERSION_RECENT})


async def _listing(
    input: SearchInput, plan: SearchPlan, payload: dict[str, Any], listed_at: datetime
) -> RecentNote:
    """Where the listing of `input`, ordered by date and read at `listed_at`, continues:
    its knowledge section's `knowledge.search` cursor, taken off the section, which
    instead names the page of the next documents (`cut`) when any follow. With the
    knowledge section not searched the note holds no cursor and no scope, and a cut of
    the answer still parks a version 4 list, so only a build that reads a search by date
    serves its page: an older build answers it as expired. The page of a query with no
    word sends that empty `query`, which an older build refuses at validation instead."""
    from server.knowledge.app import parked_reads

    knowledge = payload.get("knowledge")
    prepared = plan.knowledge[0] if plan.knowledge is not None else None
    args = parked.continued(input, plan.named)
    if not isinstance(knowledge, dict) or not isinstance(prepared, RepoSearchRequest):
        return RecentNote(None, "", listed_at, args, plan.repo_namespace)
    cursor = knowledge.pop("next_cursor", None)
    note = RecentNote(
        cursor, parked_reads.scope_digest(prepared.base), listed_at, args, plan.repo_namespace
    )
    if cursor is not None:
        await parked.continue_listing(input, knowledge, note)
    return note


async def expanding_for(input: SearchInput, plan: SearchPlan) -> links_expand.Expanding | None:
    """`expand` as the knowledge section serves it (`links_expand.prepare`), checked once
    the plan refused what it refuses, as knowledge.search checks it, over the namespaces
    that section reads, the repository's among them. None when the section reads
    nothing: no other section's hit carries linked items."""
    if input.expand is None or plan.knowledge is None:
        return None
    request, _access = plan.knowledge
    if isinstance(request, Exception):
        return None

    async def reads() -> Sequence[str]:
        return request.namespaces

    return await links_expand.prepare(
        input.org, input.namespace, input.expand, op="search.query", reads=reads
    )


def shed_hit_links(
    args: Mapping[str, Any],
    hit: Any,
    render: Callable[[NextCall], dict[str, Any] | None],
) -> Any | None:
    """search.query's reply budget (`ReplyShape.shed`): a knowledge hit gives up its
    linked items as `knowledge.search` does (`links_expand.shed_linked`); no other
    section's hit carries any."""
    return links_expand.shed_linked(args, hit, render)


# The held-back reasons that mean an answer led and the rest was set aside.
_ANSWER_LED = frozenset({"home_fact_leads", "tracker_verdict_leads"})


def _knowledge_answers(knowledge: dict[str, Any], min_similarity: float) -> bool:
    """Whether a hit of the served knowledge section answers its query. It counts the kinds
    of answer `knowledge.search` counts (`knowledge_search.answered`), a literal match, an
    exact-key match or a close hit, but holds a close hit to the request's `min_similarity`
    by its own similarity, not by a copy folded into it, and not to `knowledge.search`'s
    close-hit threshold. So a match by words alone that `literal: "auto"` keeps under the
    floor answers nothing; a hit with no similarity answers, as the floor keeps it, and so
    does any hit under a floor of 0."""
    return any(
        clears_floor(h.get("similarity"), h.get("matched_by") or (), min_similarity, ANSWER_MATCHES)
        for h in knowledge.get("results") or ()
    )


def _record_gap_miss(plan: SearchPlan, payload: dict[str, Any], cov: Coverage) -> None:
    """A knowledge-gap miss of `plan`'s request: the memory section missed as
    `memory.search` does or had every hit fall below the precision floor, every other
    section came back empty, and nothing failed, led, narrowed the search or left archived
    hits out (`cov`, the answer's legs and trims). The knowledge section is empty when
    none of its hits answers (`_knowledge_answers`)."""
    from server.knowledge.app.gaps import reads_whole_namespace, record_miss
    from server.knowledge.domain.gaps import memory_missed, unsettled
    from server.settings import settings

    if not settings.knowledge_gaps_enabled:
        return
    input, repo_namespace = plan.input, plan.repo_namespace
    if memory_filter(input) is not None or date_window.asked(input) or plan.filters:
        return  # a filtered search that finds nothing is no gap in the namespace
    if plan.instants is not None or plan.named is not None:
        return  # another time, or a named set, asks about other than today's namespace
    if plan.selection is not None or plan.order == "recent":
        return  # a source filter, or a listing by date, asks for part of the namespace
    if payload.get("live"):
        return  # a live answer must not become a persisted unanswered-query contribution
    if input.page.strip() or input.tags or input.exclude_tags:
        return  # a later page was judged with the first; tags narrow the search
    if input.exclude:
        return  # the refs the caller has already seen may have answered it
    if any(leg.held_back and leg.held_back.reason in _ANSWER_LED for leg in cov.legs):
        return  # an answer led and withheld the rest
    if payload.get("tracker") or any(leg.reason in UNREAD_REASONS for leg in cov.legs):
        return  # tracker evidence answered, or the fan-out stopped short
    if any(leg.state in ("unavailable", "cut_off") for leg in cov.legs):
        return  # a section failed or ran out of time
    if cov.trimmed.get("archived"):
        return  # `lifecycle: exclude_archived` left hits out, as `knowledge.search` judges it
    memory, knowledge = payload.get("memory") or {}, payload.get("knowledge") or {}
    others = [payload.get(k) or {} for k in ("profile", "conversations")]
    if _knowledge_answers(knowledge, plan.min_similarity) or any(s.get("results") for s in others):
        return
    hits = memory.get("results") or []
    if memory.get("term_leg") not in ("complete", "empty") or any(h.get("governed") for h in hits):
        return  # a governed definition answers, or a term leg not complete or empty may hold one
    if repo_namespace and repo_namespace != input.namespace:
        if any(h.get("namespace") == repo_namespace for h in hits):
            return  # a decision merged from the scoped repository answers
    if hits and not memory_missed(
        bool(memory.get("abstain")), str(memory.get("retrieval_risk") or "")
    ):
        return
    if any(
        unsettled(
            degraded=s.get("degraded"),
            pending_extraction=int(s.get("pending_extraction") or 0),
            stale_dropped=int(s.get("stale_dropped") or 0),
        )
        for s in (memory, knowledge, *others)
    ):
        return
    if not reads_whole_namespace():
        return
    record_miss(
        op="search.query",
        org=input.org,
        namespace=input.namespace,
        query=input.query,
    )
