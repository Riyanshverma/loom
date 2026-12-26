"""Handler for context.pack (models: server/memory/api/models_context.py).

`context.pack` builds the bounded context an agent loads at the start of
a session or a task: editable working memory, always-loaded profile,
relevant durable memories, matching procedures, and optional knowledge /
conversation snippets.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import string
import sys
from collections.abc import Awaitable, Callable, Collection, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Final, cast

from server.auth import reach
from server.core import bm25, cut_deadline, per_item_scope, request_work, scan_slots
from server.core.background import gather_or_cancel
from server.core.datetimes import to_naive_utc
from server.core.diagnostics import private_work
from server.core.errors import error_code
from server.core.hashing import served_content_sha256
from server.core.ifc import UNKNOWN, UNTRUSTED_CLASSES
from server.core.naming import SENTINEL as _WM_SENTINEL
from server.core.naming import named
from server.core.read_envelope import (
    SERVED_STATES,
    Coverage,
    LegCoverage,
    audience_marked,
    present_coverage,
)
from server.identity.app import vocabulary
from server.identity.app.request_scope import request_scope
from server.identity.app.vocabulary import VocabularyPlan, VocabularyUnread
from server.identity.domain import vocabulary_render
from server.identity.domain.read_scope import effective_read_scope
from server.identity.domain.vocabulary_fold import key_text
from server.knowledge.app import coverage_tally
from server.knowledge.app.coverage_sources import Sources, SourcesUnread, beside
from server.knowledge.domain.session_refs import (
    CONVERSATIONS_HEADER,
    HISTORY_CUE_WORDS,
    fit_lines,
    turn_line,
)
from server.memory.api.models_context import (
    ContextBlock,
    ContextDiscussion,
    ContextPackInput,
    ContextPackOutput,
    ContextUseGuidance,
    OutOfDateSlot,
    ScopedEnded,
)
from server.memory.api.models_kinds import KindState, kind_state
from server.memory.api.models_lifecycle import MemoryStackInput
from server.memory.api.models_procedure import ProcedureMatchInput
from server.memory.api.models_profile import ProfileRenderInput
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput
from server.memory.api.models_trust import QuoteOut
from server.memory.api.models_working_memory import WorkingMemoryRenderInput
from server.memory.app import private_notes
from server.memory.app.decision_trust import TrustFields, apply_trust, trust_fields
from server.memory.app.instruction_hide import drop_stated
from server.memory.app.provenance import writer_actor
from server.memory.app.read_receipts import document_item, hit_item, note_row, other_claims
from server.memory.app.scope_ended import scoped_ended
from server.memory.app.scratchpad import carried, note_served_blocks
from server.memory.app.search import taken_up
from server.memory.app.search.guidance import hit_trust_row
from server.memory.app.search.payload import _get_call
from server.memory.app.serve_line import (
    OUT_OF_LINE_SLACK,
    UNSETTLED_SLACK,
    current_serve_line,
    line_scope_label,
    pack_hits,
    printed_scope_label,
)
from server.memory.app.stack import RecallGuidance, recall_guidance_with_events
from server.memory.domain import (
    code_change,
    memory_stage,
    record_kinds,
    replaced_names,
    served_label,
    session_change,
)
from server.memory.domain.check_flags import check_lines
from server.memory.domain.context_layout import (
    _BLOCK_LABELS,
    _DEFAULT_SECTION_TOKENS,
    ADDED_SECTIONS,
    DATA_NOTE,
    RECALLED_SECTIONS,
    STACK_ROW_LAYERS,
    DisputeItem,
    ListedDispute,
    _ordered_section_names,
    _own_bookmark,
    _procedure_line,
    _render_pack,
    _section_budget,
    _stable_prefix,
    _tokens_estimate,
    added_chars,
    author_label,
    dispute_item_line,
    dispute_of,
    disputed,
    escape_data,
    fence_room,
    guide_item,
    home_tokens,
    label_part,
    listed_disputes,
    one_item,
    place_dispute_items,
    served_item_counts,
    served_rows,
    trim_kept,
)
from server.memory.domain.cut_mark import rest_call
from server.memory.domain.decision_statement import memory_value, states_reason
from server.memory.domain.definitions import written_names
from server.memory.domain.entity_identity import hidden_name_line
from server.memory.domain.evidence_pack import (
    NAMES_LEGEND_CHARS,
    EvidenceItem,
    OtherDefinitions,
    PackedEvidence,
    cut_to_fit,
    names_room,
    pack_evidence,
)
from server.memory.domain.fact_scope import ServeLine
from server.memory.domain.lineage import DISCUSSION_ORIGINS
from server.memory.domain.memory_types import excluded_from_unfiltered_search
from server.memory.domain.provenance import copied_of
from server.memory.domain.quote_turns import turn_labels
from server.memory.domain.read_receipts import MEMORY, Item
from server.memory.domain.request_repo import current_request_repo, current_request_repos
from server.memory.domain.search_types import SHARED_AGENT, hit_row, hit_row_key, names_row
from server.memory.domain.transcript_rows import is_hint_key
from server.memory.domain.trust import row_content_sha256
from server.memory.domain.use_guidance import UseGuidance
from server.observability import degradations, metrics

if TYPE_CHECKING:
    from server.knowledge.api.models_discussion import DiscussionHit
    from server.knowledge.api.models_knowledge import _SearchHit
    from server.knowledge.app.knowledge_search import SearchRequest
    from server.knowledge.app.source_access import ReadPlan
    from server.knowledge.app.source_passages import CheckedPassages
    from server.knowledge.app.source_search_proofs import SearchProofs
    from server.memory.api.models_lifecycle import MemoryStackOutput
    from server.memory.app.stack import CheckedStack

log = logging.getLogger(__name__)


def _without_transcript_rows(hits: list[Any]) -> list[Any]:
    """The pack is ambient recall (the prompt hook and every session start read it), so the
    agent's own trajectory transcript (rows like "Step 213/278 · After Bash `command=…`")
    stays out of it; `include_runs` is the pack's path to the trajectory, and `loom_search`
    still finds it. The hits' tags are asked for and dropped from the wire after the filter."""
    from server.memory.domain.transcript_rows import is_transcript_row

    kept = [h for h in hits if not is_transcript_row(getattr(h, "tags", None), "")]
    for h in kept:
        h.tags = None
    return kept


def _own_session(input: ContextPackInput) -> str | None:
    """The session the memories, decisions and procedures sections are bounded to: the
    request's under an `own_session` read scope (the request's own, or the token's
    ceiling), else none. Under a wider scope `session_id` names the session that reads,
    and what it reads here is what every earlier session wrote."""
    from server.auth.context import current_auth

    if effective_read_scope(input.read_scope, current_auth()) != "own_session":
        return None
    return named(input.session_id)


def _explore_this_pack(input: ContextPackInput, situation: str) -> bool:
    """Withhold the top procedure on this pack? The rate is the request's, else the
    deployment setting; the draw is a hash of the pack's identity and situation, so the same
    session asking the same thing gets the same answer and the rate holds across sessions."""
    import hashlib

    rate = float(input.procedure_explore_rate or 0.0)
    if rate <= 0.0:
        return False
    if rate >= 1.0:
        return True
    seed = "|".join(
        [
            input.org,
            input.namespace,
            str(input.session_id or ""),
            str(input.run_id or ""),
            situation.strip(),
        ]
    )
    draw = int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8], 16) / float(2**32)
    return draw < rate


# The sections a request narrowed to one user or session does not run and is not told
# of: each reads what every user of the namespace wrote or called.
_NOT_NARROWED: frozenset[str] = frozenset(
    {"skills", "other_namespaces", "namespace_health", "mentor"}
)
# The sections such a request asks for by flag and the pack does not run: their rows
# carry no user or session bound the pack can apply (past conversations, the manifest of
# a user's every session). Their legs read skipped for `identity`.
_UNBOUNDED: frozenset[str] = frozenset({"conversations", "runs"})
# The request flag a section is served under, for the sections that have one.
_ASKED_BY_FLAG = {
    "knowledge": "include_knowledge",
    "conversations": "include_conversations",
    "runs": "include_runs",
}


def _asked(wanted: Callable[[str], bool], input: ContextPackInput, name: str) -> bool:
    """Whether the request asks for section `name`: `only_sections` (`wanted`), and the
    flag of a section served under one."""
    flag = _ASKED_BY_FLAG.get(name)
    return wanted(name) and (flag is None or bool(getattr(input, flag)))


def _listed(wanted: Callable[[str], bool], input: ContextPackInput, name: str) -> bool:
    """Whether the pack's coverage lists section `name`: the request asks for it, and
    it is none of `_NOT_NARROWED` under a request narrowed to one user or session."""
    from server.identity.app.request_scope import request_narrowed

    return _asked(wanted, input, name) and not (name in _NOT_NARROWED and request_narrowed())


def _runs(wanted: Callable[[str], bool], input: ContextPackInput, name: str) -> bool:
    """Whether the pack runs section `name`: its coverage lists it and nothing skips it
    (`_skip_reason`). Every producer and the coverage ask here, so a leg never reads
    searched for a section its producer did not run."""
    return _listed(wanted, input, name) and _skip_reason(input, name) is None


def _skip_reason(input: ContextPackInput, name: str) -> str | None:
    """Why the pack does not run section `name`, as its coverage leg's reason: `identity`
    for one of `_UNBOUNDED` under a request narrowed to one user or session (a scope that
    does not resolve counts as narrowed), `no_query` for a section that searches by words
    the request does not hold (`_has_words`). None when nothing skips it."""
    from server.identity.app.request_scope import request_narrowed

    if name in _UNBOUNDED and request_narrowed():
        return "identity"
    if not _has_words(input, name):
        return "no_query"
    return None


def _has_words(input: ContextPackInput, name: str) -> bool:
    """Whether the request holds the words section `name` searches by: the situation or
    the query for procedures, the query for memories and knowledge, and the query's
    indexable words for conversations (`_conversation_query`). True for a section that
    searches by none, and for the memories of a startup pack, recalled by pins and
    recency without a query."""
    match name:
        case "memories":
            return bool(input.query) or input.mode == "startup"
        case "procedures":
            return bool(input.situation or input.query)
        case "knowledge":
            return bool(input.query)
        case "conversations":
            return bool(_conversation_query(input))
    return True


async def _advisory_health(
    input: ContextPackInput, wanted: Callable[[str], bool], put: Callable[..., object]
) -> None:
    """The store tells the agent when its namespace is being used as something other than a
    memory, at session start, without being asked. Cached per (org, namespace); nothing
    rendered when healthy; a failed lookup is an empty section, never an error. Nothing for
    a request narrowed to one user or session: the audit counts every user's rows and calls."""
    from server.memory.app import namespace_health as _nh

    if not _runs(wanted, input, "namespace_health"):
        return
    health = await _nh.namespace_health(input.org, input.namespace)
    if health is None:
        return
    body = _nh.render_health(input.namespace, health)
    if body:
        put(
            "namespace_health",
            body,
            source_count=len(health.findings),
            extra_meta={
                "criticals": health.criticals,
                "warnings": health.warnings,
                "codes": [f.code for f in health.findings],
            },
        )


def _guide_writer(guide: Any) -> str:
    """` by=<writer>` for a guide's head line. A token narrowed to one user is not told
    the writer; the line says so rather than `unknown`."""
    from server.identity.app.request_scope import request_narrowed

    return " by=hidden" if request_narrowed() else author_label([guide.updated_by])


async def _pack_namespace_guide(st: _PackState) -> None:
    """The namespace's guide (`namespace.guide_get`): what the namespace holds and
    how to use it, cut to the section budget, under a line naming its revision,
    writer and summary. Nothing when the namespace has none."""
    from server.identity.app.namespace_guide import current_guide

    input = st.input
    if not st.wanted("namespace_guide"):
        return
    guide = await current_guide(input.org, input.namespace)
    if not guide.found:
        return
    writer = _guide_writer(guide)
    body = guide_item(guide.revision, writer, guide.summary, guide.content)
    budget = _section_budget(input, "namespace_guide", st.default_section_tokens["namespace_guide"])
    # Measured as `put` stores it (escaped), which is what its trim cuts.
    if len(escape_data(body)) > budget:
        body = guide_item(guide.revision, writer, guide.summary, guide.content, cut=True)
    st.put(
        "namespace_guide",
        body,
        citations=[f"guide:{guide.revision}"],
        source_count=1,
        extra_meta={"revision": guide.revision},
    )


async def _advisory_mentor(
    input: ContextPackInput, wanted: Callable[[str], bool], put: Callable[..., object]
) -> None:
    """The store names the plane this agent is not using, from its own ledger profile, at
    session start. Cached per (org, namespace, agent) and calling token; nothing rendered
    when no rule fires; a failed read is an empty section, never an error. Nothing for a
    request narrowed to one user or session: the profile counts every user's calls under
    the agent."""
    from server.auth.context import current_auth
    from server.insights.app import mentor as _mentor_svc

    if not _runs(wanted, input, "mentor"):
        return
    profile = await _mentor_svc.mentor_profile(
        input.org, input.namespace, input.agent or "-", auth=current_auth()
    )
    # The section's budget, as `_PackState.put` reads it: a hint the budget has no room
    # for is left out whole, so `shown` names the hints the pack's section holds.
    budget = _section_budget(
        input, "mentor", _DEFAULT_SECTION_TOKENS[input.mode].get("mentor", 300)
    )
    body, shown = _mentor_svc.pack_section(profile, cap=min(_mentor_svc.PACK_CHARS, budget))
    if body and profile is not None:
        put(
            "mentor",
            body,
            source_count=len(profile.hints),
            extra_meta={
                "codes": [h.code for h in profile.hints],
                "shown": shown,
                "sessions": profile.sessions,
            },
        )


@dataclass(slots=True)
class _PackState:
    """What the section producers write and the assembly reads: the rendered
    sections and their meta (in completion order), whether any section was
    trimmed, and the procedure keys shown / withheld."""

    input: ContextPackInput
    default_section_tokens: dict[str, int]
    sections: dict[str, str] = field(default_factory=dict)
    section_meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    truncated: bool = False
    shown_procedures: list[str] = field(default_factory=list)
    withheld_procedures: list[str] = field(default_factory=list)
    # Per section, the characters it holds past its budget (`put`'s `extra_chars`), such as
    # the guides `other_namespaces` serves beside its share.
    extra_chars: dict[str, int] = field(default_factory=dict)
    # Per section, the stored row (namespace, memory_key) behind each item line, in line
    # order; None for an item that is no stored row. The rows whose line the rendered pack
    # still holds are what the op records as served (`served_rows`).
    item_rows: dict[str, list[tuple[str, str] | None]] = field(default_factory=dict)
    # Beside `item_rows`, what a read receipt records for each item line: the row by its
    # key or at the version of the search hit the line was printed from, or the document
    # passage of a line that is no stored row.
    item_receipts: dict[str, list[Item | None]] = field(default_factory=dict)
    # Beside `item_rows`, the use guidance of each item line that has one.
    item_guidance: dict[str, list[ContextUseGuidance | None]] = field(default_factory=dict)
    # Beside `item_rows`, who said each item line cited from a meeting or chat.
    item_discussion: dict[str, list[ContextDiscussion | None]] = field(default_factory=dict)
    # The sections the request's `deadline_ms` stopped (`ContextPackOutput.partial`).
    cut: list[str] = field(default_factory=list)
    # The advisory sections still running when the others had finished (`_ADVISORY`).
    not_ready: list[str] = field(default_factory=list)
    # The read behind `taken_up_others`, started by the first section that asks.
    taken_up: asyncio.Future[list[str]] | None = None
    # Whether the memories section's search is sent `namespace_scope: taken_up`.
    asked_taken_up: bool = False
    # The loop time at which the sections stop (`_sections_until`); None without a deadline.
    sections_until: float | None = None
    # The weekly count of the caller's ended session and branch memories
    # (`ContextPackOutput.scoped_ended`).
    scoped_ended: ScopedEnded | None = None
    # The read behind the startup slot (`_start_out_of_date`), running beside the
    # sections; None when the pack asked for no slot.
    out_of_date: asyncio.Task[OutOfDateSlot | None] | None = None
    # The slot as it resolved once the sections were gathered: the plain value the
    # renders read (`ContextPackOutput.out_of_date`).
    out_of_date_slot: OutOfDateSlot | None = None
    # Per section, the error code of its producer or renderer that failed: the section's
    # coverage leg is `unavailable` (`_pack_coverage`).
    failed: dict[str, str] = field(default_factory=dict)
    # The coverage sources of the namespaces the knowledge section searched, read beside
    # its search; None when it did not search.
    sources: Sources | None = None
    # The copies the knowledge section's reads left out for their state, and its
    # recheck's: no other section's read counts into the pack's coverage.
    tally: coverage_tally.Tally = field(default_factory=coverage_tally.Tally)
    # The vocabulary section's plan, running beside the sections (`_start_vocabulary`);
    # None when the pack does not serve the section.
    vocabulary_task: asyncio.Task[VocabularyPlan | None] | None = None
    # The plan as it resolved once the sections were gathered, which the renders read.
    vocabulary: VocabularyPlan | None = None
    # The presence read answered yes: only then is a dropped plan noted as a degradation.
    vocabulary_present: bool = False
    # The plan failed or was cut: whether vocabulary is delivered here was not decided.
    vocabulary_failed: bool = False
    # Decided: nothing is delivered here (no deliverable entry, or delivery is off).
    vocabulary_none: bool = False
    # key_text of each name of a governed definition the memories section printed -> its
    # citation; and that citation -> its item's place among the section's items.
    governed_served: dict[str, str] = field(default_factory=dict)
    governed_at: dict[str, int] = field(default_factory=dict)

    def sections_left(self) -> float:
        """Seconds left before the sections stop; `math.inf` without a deadline."""
        if self.sections_until is None:
            return math.inf
        return self.sections_until - asyncio.get_running_loop().time()

    async def slot_result(self) -> OutOfDateSlot | None:
        """The startup slot: None when no slot was asked for or its read failed, which
        is noted and leaves every memory in the pack. Every caller waits for the one
        read, shielded, so a section the deadline cancels does not cancel it."""
        if self.out_of_date is None:
            return None
        try:
            return await asyncio.shield(self.out_of_date)
        except Exception as e:  # noqa: BLE001 — the slot is additive: a failed read keeps the pack's memories
            degradations.partial("context.pack", "out_of_date_unread", e)
            return None

    async def vocabulary_plan(self, *, wait_s: float | None = None) -> VocabularyPlan | None:
        """The vocabulary plan; None when the pack plans none or it failed. Every caller
        waits for the one task, shielded, so a section the deadline cancels does not cancel
        the plan for the others; with `wait_s`, a plan not ready by then answers None to
        this caller only, and runs on for the render. A dropped plan is noted only for a
        namespace whose presence read answered yes, so a pack of a namespace without
        vocabulary stays the same when the read is slow."""
        if self.vocabulary_task is None:
            return None
        try:
            return await asyncio.wait_for(asyncio.shield(self.vocabulary_task), wait_s)
        except TimeoutError as e:
            if wait_s is not None and not self.vocabulary_task.done():
                return None  # only this caller stopped waiting
            _vocabulary_dropped(self, e)
        except Exception as e:  # noqa: BLE001 — the section is additive: a dropped plan leaves the pack whole
            _vocabulary_dropped(self, e)
        return None

    async def taken_up_others(self) -> list[str]:
        """The other memory namespaces of the caller's fan-out that the caller took up
        (`namespace_membership.taken_up`), in the fan-out's order. A grant decides what a
        request may read; this decides what a session is given unasked. One membership
        read a pack, whichever sections serve these namespaces."""
        if self.taken_up is None:
            self.taken_up = asyncio.ensure_future(_taken_up_others(self.input))
        return await self.taken_up

    def put(
        self,
        name: str,
        body: str,
        *,
        citations: list[str] | None = None,
        source_count: int = 0,
        extra_meta: dict[str, Any] | None = None,
        rows: list[tuple[str, str] | None] | None = None,
        receipts: list[Item | None] | None = None,
        guidance: list[UseGuidance | None] | None = None,
        kinds: list[KindState | None] | None = None,
        discussion: list[DiscussionHit | None] | None = None,
        extra_chars: int = 0,
        copied: bool = False,
    ) -> int:
        """`receipts` names what a read receipt records for each item line, in line
        order: a row of `rows` at the version its line was printed from, or the document
        passage a line holds. A section that passes none names its rows by key, for the
        notes of its read. `kinds` names, beside `guidance`, the kind state of each line's
        row, by line and never by key: two rows of one key share a citation. `discussion`
        names, in line order, who said each line cited from a meeting or chat.
        `extra_chars` is what the section holds past its budget: the section is cut to its
        budget with them, and the pack to its own (`_added_budget`). `copied` says the
        section prints copied text: a line of a class copied from outside Loom or read live
        (`UNTRUSTED_CLASSES`), or a decision's check line, which keeps no class
        (`_prints_copied`). Its body is escaped, cut to leave its fence the room it takes
        (`fence_room`), and marked `copied` in its meta, so the rendered pack fences it
        (`_render_pack`). Answers how many leading characters of `body`, escaped where the
        section escapes it, the section keeps after its cut (`trim_kept`)."""
        input = self.input
        default_section_tokens = self.default_section_tokens
        if not body:
            return 0
        self.item_rows[name] = list(rows or [])
        self.item_receipts[name] = (
            [Item(MEMORY, *row) if row else None for row in self.item_rows[name]]
            if receipts is None
            else list(receipts)
        )
        if guidance is not None:
            self.item_guidance[name] = [
                ContextUseGuidance(
                    section=name,
                    citation=citation,
                    item_index=index,
                    use_guidance=item,
                    upstream_changed=True if item.freshness.upstream == "changed" else None,
                    kind_state=kind,
                )
                if item is not None
                else None
                for index, (citation, item, kind) in enumerate(
                    zip(citations or [], guidance, kinds or [None] * len(guidance), strict=True)
                )
            ]
        if discussion is not None:
            self.item_discussion[name] = [
                ContextDiscussion(section=name, citation=citation, item_index=index, discussion=d)
                if d is not None
                else None
                for index, (citation, d) in enumerate(zip(citations or [], discussion, strict=True))
            ]
        if name in RECALLED_SECTIONS:
            body = escape_data(body)
        _budget_chars = (
            _section_budget(input, name, default_section_tokens.get(name, 300)) + extra_chars
        )
        room = fence_room(name) if copied else 0
        trimmed, kept = trim_kept(body, _budget_chars - room)
        was_truncated = kept < len(body)
        self.sections[name] = trimmed
        self.truncated = self.truncated or was_truncated
        self.extra_chars[name] = extra_chars
        meta = {
            "source_count": source_count,
            "citations": citations or [],
            "truncated": was_truncated,
            "char_count": len(trimmed),
            # Per-section pressure: how much of this section's own budget the
            # body used BEFORE trimming, its fence counted (>1.0 means it was cut).
            "tokens_budget": _budget_chars // 4,
            "fill_ratio": round((len(body) + room) / _budget_chars, 3) if _budget_chars else 0.0,
        }
        if copied:
            meta["copied"] = True
        if extra_meta:
            meta.update(extra_meta)
        self.section_meta[name] = meta
        return kept

    def wanted(self, name: str) -> bool:
        return not self.input.only_sections or name in self.input.only_sections


def _vocabulary_dropped(st: _PackState, error: Exception) -> None:
    """Note a vocabulary plan that failed or was cut: a degradation for a namespace whose
    presence read answered yes, else a log line and a count only."""
    if st.vocabulary_present and "vocabulary" not in st.failed:
        degradations.partial("context.pack", "vocabulary_dropped", error)
        st.failed["vocabulary"] = (
            "vocabulary_unread" if isinstance(error, VocabularyUnread) else error_code(error)
        )
    elif not st.vocabulary_present and not st.vocabulary_failed:
        log.info("context.pack: vocabulary plan dropped before its presence read: %s", error)
        if not isinstance(error, VocabularyUnread):  # a failed presence read counted itself
            metrics.record_vocabulary_read("presence", "failed")
    st.vocabulary_failed = True


# How long the startup slot's read may take, when the request's deadline leaves more.
_SLOT_TIMEOUT_S = 1.5  # not a setting: bounds what the slot adds to a session start


def _start_out_of_date(st: _PackState) -> None:
    """Start the startup slot's read beside the sections, for a startup pack whose hook
    prints the attention section (`attention_slot`) in a checkout (X-Loom-Repo). That
    opt-in alone lets the slot's memories leave the pack: the header alone, which the
    MCP transport sends too, changes nothing. The read stops at the request's deadline."""
    from server.memory.app.event_ref_reads import out_of_date_slot

    input = st.input
    tag = current_request_repo()
    if input.mode != "startup" or not input.attention_slot or not tag:
        return
    seconds = max(0.0, min(_SLOT_TIMEOUT_S, st.sections_left()))
    read = out_of_date_slot(input.org, input.namespace, repo_tag=f"repo:{tag}")
    st.out_of_date = asyncio.create_task(asyncio.wait_for(read, seconds))


# not a setting: how long the vocabulary plan may take (a cache hit takes microseconds, a
# cold build of the largest vocabulary about a second), bounding a pack with no deadline
_VOCABULARY_PLAN_S = 2.0
# not a setting: what waiting for the plan may add to the memories section
_VOCABULARY_WAIT_S = 0.5


def _start_vocabulary(st: _PackState) -> None:
    """Start the vocabulary section's plan beside the sections, when the pack serves the
    section: asked for (`include_vocabulary`), or wanted by the mode and `only_sections`.
    `vocabulary_section_tokens` at 0 turns it off whatever a caller's override says. The
    plan renders within what `put` trims the section to: the caller's
    `section_token_budgets["vocabulary"]` when sent, never under 80 tokens, and the
    startup index within its own 100."""
    input = st.input
    if input.include_vocabulary is False or not (
        input.include_vocabulary or st.wanted("vocabulary")
    ):
        return
    default = vocabulary.section_tokens("task")  # the budget try and the manifest report
    if not default:
        st.vocabulary_none = True
        return
    st.default_section_tokens["vocabulary"] = default
    tokens = _section_budget(input, "vocabulary", default) // 4
    if input.mode == "startup":
        tokens = min(vocabulary_render.INDEX_TOKENS, tokens)
    seconds = min(_VOCABULARY_PLAN_S, max(0.0, st.sections_left()))
    st.vocabulary_task = asyncio.create_task(
        asyncio.wait_for(_vocabulary_plan(st, tokens), seconds)
    )


async def _vocabulary_plan(st: _PackState, tokens: int) -> VocabularyPlan | None:
    input = st.input
    present = await vocabulary.has_vocabulary(input.org, input.namespace)
    if present is None:
        raise VocabularyUnread("the presence read failed")
    if not present:
        st.vocabulary_none = True
        return None
    st.vocabulary_present = True
    # the build alone: the presence answer above is the plan's, read and counted once
    v = await vocabulary.compiled_vocabulary(input.org, input.namespace)
    if v is None:
        st.vocabulary_none = True
        return None
    return await vocabulary.plan(
        input.org,
        input.namespace,
        v,
        mode=input.mode,
        text=input.vocabulary_query if input.vocabulary_query is not None else input.query,
        seen=input.vocabulary_seen,
        tokens=tokens,
        manifest=input.vocabulary_manifest,
    )


def _governed_names(hit: Any) -> frozenset[str]:
    """The names of a governed definition hit in the vocabulary's space (`key_text`): its
    term and aliases as written, or the name its key holds when its excerpt is cut short
    of its value."""
    names = written_names(_stored_value(hit)) or [str(hit.memory_key).removeprefix("definition/")]
    return frozenset(key_text(n) for n in names)


@dataclass(frozen=True)
class _SlotMemories:
    """The memories slot 1 prints, in the pack's namespace, by id and by key: they are no
    row of the pack's own sections, where one prints only as another claim of a
    definition a section prints. Empty for no slot."""

    ids: frozenset[str]
    keys: frozenset[str]

    def holds(self, memory_id: str, memory_key: str) -> bool:
        """Whether a section's row is a memory the slot prints. A row is told by its
        memory id, so another memory stored under a listed key stays in its section; a
        row whose id the section did not read ("") is told by its key."""
        return memory_id in self.ids if memory_id else memory_key in self.keys


def _slot_memories(slot: OutOfDateSlot | None) -> _SlotMemories:
    """The memories `slot` lists; none for no slot."""
    items = slot.items if slot else []
    return _SlotMemories(
        frozenset(item.memory_id for item in items), frozenset(item.memory_key for item in items)
    )


async def _pack_working_memory(st: _PackState) -> None:
    input = st.input
    if not st.wanted("working_memory"):
        return
    blocks, lines = await _working_memory_layers(input)
    if not blocks:
        return
    kept = st.put(
        "working_memory",
        "\n".join(lines),
        citations=[f"working_memory:{b.block_key}" for b in blocks],
        source_count=len(blocks),
    )
    # A block the section's cut leaves out reached no reader, so its label stays out of
    # the run's record and off the run's later writes.
    note_served_blocks(b._row for b in carried(blocks, lines, kept, sep="\n"))


async def _pack_memory_stack(st: _PackState, plan: ReadPlan) -> CheckedStack | None:
    if not st.wanted("memory_stack"):
        return None
    from server.memory.app.stack import run_checked_stack

    input, default_section_tokens = st.input, st.default_section_tokens
    stack_budget_chars = _section_budget(
        input,
        "memory_stack",
        default_section_tokens.get("memory_stack", 700),
    )
    return await run_checked_stack(
        MemoryStackInput(
            org=input.org,
            namespace=input.namespace,
            agent=input.agent,
            user_id=input.user_id,
            session_id=input.session_id,
            run_id=input.run_id,
            token_budget=max(200, stack_budget_chars // 4),
            include_knowledge=input.include_knowledge,
            knowledge_top_k=min(input.top_k, 5),
            seed_query=input.situation or input.query,
            procedure_limit=min(input.top_k, 5),
        ),
        plan,
    )


# The stack layers that list the namespace's memories, which slot 1's memories leave.
_SLOT_STACK_LAYERS = frozenset({"pinned", "recent_recall"})


def _claim_item(claim: DisputeItem, read: bool, writer: Callable[[Any], str] = author_label) -> str:
    """Another claim of a disputed definition as a section that lists rows prints it: an
    item of its own after its definition's, as the section of a search prints it. Its
    body is whole, and `one_item` indents the body's later lines under the item, so a
    line of a stored value, which is indented too, cannot pass as a claim. The body
    loses the space it ends with: a line break there would put what ends the item, the
    read or the closing note, on a line of its own. `writer` labels the claim's writer
    as the section labels its rows'."""
    whole = replace(claim, body=claim.body.rstrip())
    return dispute_item_line(whole, body_chars=None, read=read, writer=writer)


def _stored_item(text: str) -> int:
    """The characters of `text`, an item or a part of an item's first line, as a section
    stores it: escaped, with each later line indented (`one_item`)."""
    return len(escape_data(one_item(text)))


def _beside_claims[T](rows: list[T | None], listed: list[ListedDispute]) -> list[T | None]:
    """`rows`, what a section keeps beside each row it lists, with None after each for
    every other claim printed after that row (`ListedDispute.items`): a claim's item
    is no row of the section and has no receipt, guidance or kind of its own. The
    read's receipt names the claim through its definition's guidance."""
    return [x for row, d in zip(rows, listed, strict=True) for x in (row, *[None] * len(d.items))]


def _past_budget(plain: str, full: str, room: int) -> int:
    """The characters a list of rows holds past its budget `room` for what its lines say
    of their definitions' disputes: `full` is the list with that and `plain` without.
    The other claims' lines are inside the budget (`listed_disputes`), so this is what
    the leads and the notes need past what the rows left. The section holds it past
    its own budget (`_PackState.put`), so a definition's dispute costs no row its
    line."""
    stored = len(escape_data(full))
    return max(0, min(stored - len(escape_data(plain)), stored - room))


def _stack_lines(
    own: list[tuple[str, str]], disputes: list[tuple[str, Any, str]], room: int, fence: int
) -> tuple[list[str], list[ListedDispute], int]:
    """The stack section's item lines, each entry's with what it says of its
    definition's dispute as a search text does and then the items of its other claims
    (`listed_disputes`); what was printed for each entry; and what the lines hold past
    `room` (`_past_budget`). `own` is each entry's line in two parts, up to its value
    and the value, and `disputes`, beside it, the entry as `listed_disputes` takes a
    row: its key, its dispute object and its memory id. `room` is what the section's
    budget holds for these lines: the entries' own take it first, and the other claims'
    items are printed in what they leave, the first that holds copied text with the
    section's fence (`fence`)."""
    plain = "\n".join(one_item(head + value) for head, value in own)
    listed = listed_disputes(
        [(key, detail) for key, detail, _ in disputes],
        ids=[memory_id for _, _, memory_id in disputes],
        room=room - len(escape_data(plain)),
        line=_claim_item,
        size=_stored_item,
        fence=fence,
    )
    lines = [
        one_item(line)
        for (head, value), d in zip(own, listed, strict=True)
        # A note ends the value on its last line: a line break before it prints none.
        for line in (
            f"{head}{f'{d.lead} ' if d.lead else ''}{value.rstrip() if d.note else value}{d.note}",
            *d.items,
        )
    ]
    return lines, listed, _past_budget(plain, "\n".join(lines), room)


def _put_memory_stack(st: _PackState, out: MemoryStackOutput) -> None:
    input = st.input
    if not out.entries:
        return
    own: list[tuple[str, str]] = []  # each entry's line: up to its value, and the value
    # Beside `own`: the entry's key, its dispute object and its memory id (`_stack_lines`).
    disputes: list[tuple[str, Any, str]] = []
    citations: list[str] = []
    rows: list[tuple[str, str] | None] = []
    # Beside `rows`: a stored row by its key, a knowledge entry by its document passage.
    receipts: list[Item | None] = []
    layers: list[str] = []
    guidance: list[UseGuidance | None] = []
    kinds: list[KindState | None] = []
    labels: list[str] = []  # the label each line prints, "" for none
    writer_shown = False  # a labelled line is a teammate's (its flag names a writer)
    copied = False  # a line prints a row or passage copied from outside Loom
    # A memory slot 1 prints is no entry here, but one that is another claim of an entry's
    # definition still prints as that claim, as it does in the `memories` section.
    printed = _slot_memories(st.out_of_date_slot)
    for entry in out.entries:
        layer = entry.section
        # A memory the namespace lists: slot 1 may print it, and only it can be a claim
        # of the namespace's definitions.
        home_memory = (
            layer in _SLOT_STACK_LAYERS and (entry.namespace or input.namespace) == input.namespace
        )
        if home_memory and printed.holds(getattr(entry, "_memory_id", ""), entry.memory_key):
            continue
        if layer not in layers:
            layers.append(layer)
        cite = f"stack:{layer}/{entry.memory_key or entry.memory_type}"
        citations.append(cite)
        use_guidance = getattr(entry, "use_guidance", None)
        entry_copied = _copied(entry)
        guidance.append(_served_guidance(use_guidance, entry_copied))
        disputes.append(
            (
                entry.memory_key if home_memory else "",
                dispute_of(use_guidance),
                getattr(entry, "_memory_id", ""),
            )
        )
        kinds.append(getattr(entry, "kind_state", None))
        copied = copied or entry_copied
        stored = layer in STACK_ROW_LAYERS and entry.memory_key
        row = (entry.namespace or input.namespace, entry.memory_key) if stored else None
        rows.append(row)
        receipts.append(Item(MEMORY, *row) if row else getattr(entry, "_document", None))
        author = author_label([entry.actor]) if layer in STACK_ROW_LAYERS else ""
        cited = label_part(f"{layer}/{entry.memory_key}")
        # A pinned or recent row is decided, and neither is refuted nor set aside (the stack
        # leaves both out): only an event, an upstream change, its scope or an unconfirmed
        # meeting or chat decision labels it.
        event = getattr(entry, "event", None)
        label = served_label.line_label(
            "",
            "",
            event,
            not_current="",
            upstream=getattr(entry, "_upstream_change", None),
            scope=getattr(entry, "_scope_label", ""),
            unconfirmed=served_label.unconfirmed_of(entry),
        )
        gone = _gone_label(use_guidance)
        labels.append(label + gone)
        # Every stored line prints `by=`, the caller's own too: the flag says whose it is.
        writer_shown = writer_shown or bool(event and event.writer)
        lead = served_label.lead(label)
        own.append((f"- [{cited}{author}{gone}] {lead}", str(entry.value)))
    legend = served_label.legend(labels, writer_shown=writer_shown)
    # What the section's budget holds for its item lines, as `put` cuts it: beside the
    # legend, and the fence when an entry's own line holds copied text.
    room = _section_budget(
        input, "memory_stack", st.default_section_tokens.get("memory_stack", 300)
    )
    room -= len(escape_data(legend)) + 1 if legend else 0
    room -= fence_room("memory_stack") if copied else 0
    lines, listed, past = _stack_lines(
        own, disputes, room, 0 if copied else fence_room("memory_stack")
    )
    st.put(
        "memory_stack",
        # The legend line is no item (no `- `), so the items stay aligned with `rows`.
        "\n".join([legend, *lines] if legend else lines),
        citations=[
            cited
            for cite, d in zip(citations, listed, strict=True)
            for cited in (cite, *(f"memory:{input.namespace}/{key}" for key in d.keys))
        ],
        rows=_beside_claims(rows, listed),
        receipts=_beside_claims(receipts, listed),
        guidance=_beside_claims(guidance, listed),
        kinds=_beside_claims(kinds, listed),
        source_count=len(lines),
        copied=copied or any(d.copied for d in listed),
        extra_chars=past,
        extra_meta={
            "stack_layers": layers,
            "tokens_used": out.tokens_used,
            "tokens_budget": out.tokens_budget,
            "stack_truncated": out.truncated,
        },
    )


async def _pack_profile(st: _PackState) -> None:
    input = st.input
    if not st.wanted("profile"):
        return
    from server.memory.app.profile import handle_profile_render

    out = await handle_profile_render(
        ProfileRenderInput(
            org=input.org,
            namespace=input.namespace,
            agent=input.agent,
            user_id=input.user_id,
            session_id=input.session_id,
            run_id=input.run_id,
            format="xml",
            scope="namespace",
            read_scope=input.read_scope,
        )
    )
    if out.rendered:
        st.put(
            "profile",
            out.rendered,
            citations=[f"profile:{label}" for label in out.labels],
            source_count=out.section_count,
        )


def _value_text(v: Any) -> str:
    """A stored value as text: a JSON-encoded string ('"…"') decoded to the bare text, a
    dict or list as compact JSON."""
    if isinstance(v, str):
        try:
            dec = json.loads(v)
            return dec if isinstance(dec, str) else v
        except Exception:  # noqa: BLE001 — not JSON: the raw text
            return v
    return json.dumps(v, default=str)


def _startup_listing(
    input: ContextPackInput, namespace: str, line: ServeLine
) -> tuple[Any, dict[str, Any]]:
    """The identity and the statement flags under which a pack lists `namespace`'s rows
    with no query: the home namespace's pins and recent rows, and another namespace's
    pins, on the request's `line`."""
    import server.memory.store as memory_repo

    # The user SENTINEL ("-") means unset, as on the query path; "*" drops the axis. The
    # session axis is bound only under an own_session read scope (`_own_session`).
    ident = memory_repo.Identity(
        org=input.org,
        namespace=namespace,
        agent="*",
        user_id=named(input.user_id) or "*",
        session_id=_own_session(input) or "*",
    )
    # Transcripts, the duplicate, superseded, proposed, lapsed, undecided, refuted and
    # set-aside rows, the rows off the request's line and another repository's leave in the
    # statement, before the limit, or they would take listed rows' places.
    # Across sessions the recall also leaves out what an unfiltered memory.search does
    # (session replays, profiles, reflections).
    shape: dict[str, Any] = {
        "exclude_high_sensitivity": True,
        "exclude_transcripts": True,
        "include_duplicates": False,
        "include_superseded": False,
        "include_proposed": False,
        "include_lapsed": False,
        "standing_only": True,
        "exclude_memory_types": (
            excluded_from_unfiltered_search() if ident.session_id == "*" else []
        ),
        "order_by": "created_at_desc",
        "scope": request_scope(),
        "line": line,
        "repo_tags": current_request_repos(),
    }
    return ident, shape


async def _listed_guidance(org: str, rows: list[Any], namespace: str = "") -> RecallGuidance:
    """The use guidance of each listed row, built on the revision the listing read, the
    event flag of each row that is out of date, the newest change of each row a memory
    it rests on changed, and each decision's trust fields. `namespace`: the pack's own,
    for the listing of its rows, whose definitions read their dispute; none for rows
    listed from another namespace, which read `unknown`."""
    return await recall_guidance_with_events(
        org,
        [
            dict(row.model_dump(), content_sha256=row_content_sha256(row))
            if hasattr(row, "model_dump")
            else {}
            for row in rows
        ],
        namespace=namespace,
    )


def _with_disputes(
    packed: PackedEvidence, home: str, row_of: dict[str, tuple[str, str]], room: int, fence: int
) -> tuple[PackedEvidence, bool, int]:
    """`packed`, the rows a pack with no query lists inside `room`, with what each line
    says of its definition's dispute as a search text does and the items of its other
    claims after it (`listed_disputes`); whether such an item holds text copied from
    outside Loom; and what the list holds past `room` (`_past_budget`). `row_of` is each
    row's key and memory id by its citation, in the pack's namespace `home`. The rows
    are the ones the list prints with no dispute to show: the other claims' items are
    printed in the room those rows left, the first that holds copied text with the
    section's fence (`fence`). A claim's item follows its definition's in the list and
    its citations (`EvidenceItem.follows`), labelled with its citation and its writer
    as the section's item of a search is (`_writer_label`: no `by=` on the caller's own
    write), with no guidance or kind of its own."""

    def cited_item(claim: DisputeItem, read: bool) -> str:
        cited = replace(claim, memory_key=f"memory:{home}/{claim.memory_key}")
        return _claim_item(cited, read, writer=_writer_label)

    rows = [row_of[item.citation] for item in packed.kept]
    listed = listed_disputes(
        [
            (key, dispute_of(item.use_guidance))
            for (key, _), item in zip(rows, packed.kept, strict=True)
        ],
        ids=[memory_id for _, memory_id in rows],
        room=room - len(escape_data(packed.rendered)),
        line=cited_item,
        size=_stored_item,
        fence=fence,
    )
    if all(d == ListedDispute() for d in listed):
        return packed, False, 0
    lines: list[EvidenceItem] = []
    for item, d in zip(packed.kept, listed, strict=True):
        # A note ends the text on its last line: a line break before it prints none.
        text = (item.text.rstrip() if d.note else item.text) + d.note
        lines.append(replace(item, text=f"{d.lead} {text}" if d.lead else text))
        lines.extend(
            EvidenceItem(f"memory:{home}/{key}", line, follows=item.citation, as_given=True)
            for key, line in zip(d.keys, d.items, strict=True)
        )
    # The rows and the claims are chosen: this call prints each of them.
    whole = replace(pack_evidence(lines, char_budget=sys.maxsize), truncated=packed.truncated)
    past = _past_budget(packed.rendered, whole.rendered, room)
    return whole, any(d.copied for d in listed), past


async def _pack_startup_recall(st: _PackState) -> None:
    """Zero-query startup recall: at session start an agent wants cheap
    pins + recency, not a paid semantic search. Pull pinned memories first,
    then the most-recent active ones (recency-ordered), read their code links
    as a search does, dedup, and render the memories block — no embedding
    round-trip. Fires only for mode='startup' with no query; real queries still
    go through search. A listed definition that is left in disagreement with another
    of its name says so as a search text does (`_with_disputes`)."""
    input = st.input
    default_section_tokens = st.default_section_tokens
    import server.memory.store as memory_repo
    from server.memory.app.code_link_reads import annotate_hits

    ident, shape = _startup_listing(
        input, input.namespace, await current_serve_line(input.org, input.namespace)
    )
    k = input.top_k
    try:
        pinned = await memory_repo.list_by_namespace(ident, pinned_only=True, limit=k, **shape)
        recent = (
            []
            if input.startup_pins_only
            else await memory_repo.list_by_namespace(ident, limit=k * 2, **shape)
        )
    except Exception as e:  # noqa: BLE001 — recall is best-effort
        degradations.partial("context.pack", "startup_recall_dropped", e)
        log.warning("context.pack startup recall failed: %s", e)
        return

    hits = [
        SimpleNamespace(
            row=r, memory_key=r.memory_key, _row_identity=(r.agent, r.user_id, r.session_id)
        )
        for r in [*pinned, *recent]  # pins first, then recency
        if r.status in ("active", "conflicted")
    ]
    # Before the dedup by key and the cut to k, so a memory left out for gone code, or one
    # the repository's instruction file already carries, gives its place to the next
    # listed row; the recent listing is 2k rows and is not read again.
    await annotate_hits(input, hits)
    stated = await drop_stated(
        input.org, input.namespace, hits, op="context.pack", surface="startup"
    )
    # A memory slot 1 prints leaves before the cut too, so the listing still shows k rows.
    # Another memory stored under its key stays, one row a key.
    printed = _slot_memories(await st.slot_result())
    by_key: dict[str, Any] = {}
    for h in hits:
        if not printed.holds(str(getattr(h.row, "memory_id", "") or ""), h.memory_key):
            by_key.setdefault(h.memory_key, h)
    hits = list(by_key.values())[:k]
    if not hits:
        return
    for h in hits:
        note_row(h.row)  # the revision this recall read

    guidance, flags, upstream, trust = await _listed_guidance(
        input.org, [h.row for h in hits], input.namespace
    )
    if input.startup_pins_only:
        # A dispute warns the reader. Its other claims can include unpinned text.
        guidance = [
            g.model_copy(
                update={
                    "definition_dispute": detail.model_copy(
                        update={"others": [], "incomplete": True}
                    )
                }
            )
            if (detail := g.definition_dispute) is not None and detail.others
            else g
            for g in guidance
        ]
    labels = [
        # No undecided row is listed: a pinned idea prints the option alone, and only an
        # event, an upstream change, the row's scope or an unconfirmed discussion
        # decision labels a row. The listing leaves out refuted and set-aside rows too
        # (`standing_only`), so none prints that label.
        served_label.line_label(
            "",
            "",
            flag,
            not_current="",
            upstream=changed,
            scope=printed_scope_label(h),
            unconfirmed=served_label.unconfirmed_of(t),
        )
        for h, flag, changed, t in zip(hits, flags, upstream, trust, strict=True)
    ]
    evidence = [
        EvidenceItem(
            citation=f"memory:{input.namespace}/{r.memory_key}",
            text=_code_now(h, flag or changed) + memory_stage.decided_value(_value_text(r.value)),
            served_label=label,
            source="fact",
            group=_line_group(h, input.namespace),
            score=float(r.confidence or 0.0),
            temporal_anchor=(
                r.valid_at.isoformat()
                if r.valid_at
                else r.created_at.isoformat()
                if r.created_at
                else ""
            ),
            conflict=(r.status == "conflicted"),
            author=_writer_label([getattr(r, "actor", "")]),
            code_state=_code_label(h),
            code_rev=str(getattr(h, "code_rev", "") or ""),
            # the row's first write: a pin, a lock or a write of the text moves
            # `updated_at`, never this
            code_first_written=r.created_at.isoformat() if r.created_at else "",
            use_guidance=use_guidance,
            kind_state=kind_state(r.memory_type, r.tags),
            changed_in=session_change.changed_in(getattr(r, "tags", None)),
            discussion_labels=_gone_label(use_guidance),
            skip_if_unfit=is_hint_key(r.memory_key),
            copied=_row_copied(r),
        )
        for h, use_guidance, flag, changed, label in zip(
            hits, guidance, flags, upstream, labels, strict=True
        )
        for r in [h.row]
    ]
    room = _section_budget(input, "memories", default_section_tokens.get("memories", 300))
    room -= _fence_reserve("memories", evidence)
    # Each listed row by its citation: its key and its memory id.
    row_of = {
        f"memory:{input.namespace}/{h.memory_key}": (
            h.memory_key,
            str(getattr(h.row, "memory_id", "") or ""),
        )
        for h in hits
    }
    packed, claims_copied, past = _with_disputes(
        pack_evidence(evidence, char_budget=room),
        input.namespace,
        row_of,
        room,
        0 if _any_copied(evidence) else fence_room("memories"),
    )
    meta: dict[str, Any] = {
        "recall_mode": "startup_pins" if input.startup_pins_only else "startup_pins_recency",
        "query_free": True,
        "evidence_groups": packed.groups,
        "evidence_truncated": packed.truncated,
    }
    if stated:  # left out while nothing was dropped
        meta["in_instruction_file_dropped"] = stated
    st.put(
        "memories",
        packed.rendered,
        citations=packed.citations,
        # Another claim's item is no row of the list (`_with_disputes`), whether or not
        # the listing read the row it names.
        rows=[
            None if item.follows else (input.namespace, row_of[item.citation][0])
            for item in packed.kept
        ],
        guidance=_served_guidances(packed.kept),
        kinds=[item.kind_state for item in packed.kept],
        source_count=packed.source_count,
        copied=_any_copied(packed.kept) or claims_copied,
        extra_chars=past,
        extra_meta=meta,
    )


# The other namespaces one pack serves, and the pinned rows of each. The section's budget
# is split between the namespaces served: one served alone has room for five one-line
# rows, and each of three for about two.
_OTHER_NAMESPACES = 3  # not a setting: the section's token budget is the caller's knob
_OTHER_NAMESPACE_PINS = 5  # not a setting: the section's token budget is the caller's knob
# The taken-up namespaces one pack reads to find the ones to serve, at a guide read and
# a pin read each.
_OTHER_NAMESPACES_READ = 9  # not a setting: bounds the guide and pin reads at eighteen statements
# The namespaces the section's last line names of those it does not serve.
_OTHER_NAMESPACES_NAMED = 5  # not a setting: keeps one line of the section short
# The characters the section's guides share, head lines and joining newlines included
# (`_other_guide_items`): a team's guide of a few sections whole when it is the only one.
_OTHER_GUIDES_CHARS = 2_000  # not a setting: bounds the section at its budget plus this


async def _taken_up_others(input: ContextPackInput) -> list[str]:
    """`_PackState.taken_up_others`, read: the fan-out's own gates decide what is
    readable, and `taken_up` only narrows it."""
    from server.identity.app.namespace_membership import taken_up_memory_namespaces

    return await taken_up_memory_namespaces(input.org, input.namespace)


@dataclass(frozen=True, slots=True)
class _OtherNamespace:
    """What a pack read of another namespace: its current guide and its pinned rows."""

    namespace: str
    guide: Any
    pins: list[Any]


async def _read_other_namespace(input: ContextPackInput, namespace: str) -> _OtherNamespace:
    """The guide and the newest pinned rows of `namespace`, listed as the home namespace's
    startup recall lists its own (`_startup_listing`): no high-sensitivity row, no
    transcript, no duplicate, superseded, proposed, lapsed, undecided, refuted or set-aside
    row, none of another repository, no private note, inside the request's read scope. The
    limit therefore counts `active` and `conflicted` rows only. A pin the request's
    repository already carries in an instruction file is left out after the limit
    (`drop_stated`)."""
    import server.memory.store as memory_repo
    from server.identity.app.namespace_guide import current_guide

    ident, shape = _startup_listing(
        input, namespace, await current_serve_line(input.org, namespace)
    )
    guide = await current_guide(input.org, namespace)
    pins = await memory_repo.list_by_namespace(
        ident,
        pinned_only=True,
        limit=_OTHER_NAMESPACE_PINS,
        private_tag="",
        **shape,
    )
    listed = [SimpleNamespace(row=pin, memory_key=pin.memory_key) for pin in pins]
    await drop_stated(input.org, namespace, listed, op="context.pack", surface="other_namespaces")
    return _OtherNamespace(namespace, guide, [hit.row for hit in listed])


async def _other_namespaces_to_serve(
    input: ContextPackInput, taken: list[str]
) -> tuple[list[_OtherNamespace], list[str]]:
    """The first three of `taken`, in its order, that have a guide or a pinned row, and
    the namespaces left for the section's last line: the ones after them that have
    either, and the ones not read. Reads three at a time and stops at three found or
    nine read, so a caller whose first three have something pays for those alone."""
    readable = taken[:_OTHER_NAMESPACES_READ]
    found: list[_OtherNamespace] = []
    read = 0
    while len(found) < _OTHER_NAMESPACES and read < len(readable):
        batch = readable[read : read + _OTHER_NAMESPACES]
        others = await gather_or_cancel(*(_read_other_namespace(input, ns) for ns in batch))
        found += [other for other in others if other.guide.found or other.pins]
        read += len(batch)
    rest = [other.namespace for other in found[_OTHER_NAMESPACES:]] + taken[read:]
    return found[:_OTHER_NAMESPACES], rest


def _other_guide_items(served: list[_OtherNamespace]) -> list[str]:
    """Each served namespace's guide item ('' for none), in served order, from the one
    allowance the guides share (`_OTHER_GUIDES_CHARS`), split evenly between the guides
    left from the shortest up: a guide that fits its share is served whole, what it leaves
    goes to the longer ones, and one past its share is cut with the call that reads it
    whole."""
    whole = {
        i: _other_guide_item(other.namespace, other.guide, sys.maxsize)
        for i, other in enumerate(served)
        if other.guide.found
    }
    items = [""] * len(served)
    left, guides = _OTHER_GUIDES_CHARS, len(whole)
    for i in sorted(whole, key=lambda i: len(whole[i])):
        # A share ends with the newline that joins the item to the next part.
        room = left // guides - 1
        cut = len(whole[i]) > room
        items[i] = (
            _other_guide_item(served[i].namespace, served[i].guide, room) if cut else whole[i]
        )
        left -= len(items[i]) + 1 if items[i] else 0
        guides -= 1
    return items


def _other_guide_item(namespace: str, guide: Any, room: int) -> str:
    """Another namespace's guide as one item of at most `room` characters: a head line
    naming the namespace, the revision, the writer and the summary, with the text
    indented under it. A cut one ends with the call that reads it whole. '' when the
    namespace has no guide, or `room` holds no head line beside that call."""
    if not guide.found:
        return ""
    label = f"- [{label_part(f'guide:{namespace}/{guide.revision}')}{_guide_writer(guide)}]"
    # Escaped as `put` stores it, so the cut is made on the stored length.
    item = escape_data(one_item(f"{label} {guide.summary}".rstrip() + f"\n{guide.content}"))
    if len(item) <= room:
        return item
    pointer = f"\n  (full text: namespace.guide_get namespace={namespace})"
    kept = room - len(pointer)
    return item[:kept].rstrip() + pointer if kept >= len(escape_data(label)) else ""


def _listed_evidence(namespace: str, rows: list[Any], listed: RecallGuidance) -> list[EvidenceItem]:
    """Another namespace's rows (its pins, or a person's private notes) as evidence, in the
    order listed, each with its use guidance and its label (out of date, upstream changed,
    its scope, or an unconfirmed discussion decision), from `listed`, the guidance read of
    `rows`. Every line names its writer: none of them is in the `memories` section, where
    a line with no `by=` is the reader's own."""
    return [
        EvidenceItem(
            citation=f"memory:{namespace}/{r.memory_key}",
            text=memory_stage.decided_value(_value_text(r.value)),
            # A listed row is decided: only an event, an upstream change, its scope or an
            # unconfirmed discussion decision labels it. Listed as the startup recall
            # lists, with no refuted or set-aside row.
            served_label=served_label.line_label(
                "",
                "",
                flag,
                not_current="",
                upstream=changed,
                scope=line_scope_label(r.tags),
                unconfirmed=served_label.unconfirmed_of(t),
            ),
            source="fact",
            group=f"fact:{namespace}",
            temporal_anchor=(
                r.valid_at.isoformat()
                if r.valid_at
                else r.created_at.isoformat()
                if r.created_at
                else ""
            ),
            conflict=(r.status == "conflicted"),
            author=author_label([getattr(r, "actor", "")]),
            use_guidance=use_guidance,
            kind_state=kind_state(r.memory_type, r.tags),
            discussion_labels=_gone_label(use_guidance),
            skip_if_unfit=is_hint_key(r.memory_key),
            copied=_row_copied(r),
        )
        for r, use_guidance, flag, changed, t in zip(
            rows, listed.guidance, listed.flags, listed.upstream, listed.trust, strict=True
        )
    ]


def _other_pins(
    namespace: str, pins: list[Any], listed: RecallGuidance, room: int
) -> PackedEvidence:
    """Another namespace's pinned rows as evidence lines of at most `room` characters, in
    the order listed (newest first)."""
    evidence = _listed_evidence(namespace, pins, listed)
    return pack_evidence(evidence, char_budget=room, max_per_group=_OTHER_NAMESPACE_PINS)


def _more_namespaces(rest: list[str]) -> str:
    """The section's last line, with the newline before it: how many namespaces
    `_other_namespaces_to_serve` left for it, the first of them by name, and how to
    read one. '' when it left none."""
    if not rest:
        return ""
    names = ", ".join(rest[:_OTHER_NAMESPACES_NAMED])
    return f"\n({len(rest)} more: {names}; ask with namespace={rest[0]})"


async def _pack_other_namespaces(st: _PackState) -> None:
    """The guide and the pinned rows of the first three other memory namespaces the caller
    took up (`_PackState.taken_up_others`) that have either (`_other_namespaces_to_serve`):
    what a shared namespace's members agreed every session starts with. Pins only, never the
    newest rows, so the bytes change only when someone pins, unpins or edits a guide, a
    pin lapses, or a PR or issue a pin names merges or closes. The section's budget is
    split evenly between the namespaces served for their pinned rows, and the guides are
    served beside it from one allowance they share (`_other_guide_items`); the namespaces
    whose pinned rows did not all fit are named in the section's `pins_cut`. Nothing for a
    request narrowed to one user or session. A failed guide or pin read raises, and the
    section is left out whole. A failed guidance read leaves the pin's guidance `unknown`
    and is named in `degraded`."""
    input = st.input
    if not _runs(st.wanted, input, "other_namespaces"):
        return
    served, rest = await _other_namespaces_to_serve(input, await st.taken_up_others())
    if not served:
        return
    # A pin copied from outside Loom fences the section: its room is kept before the split.
    budget = _section_budget(
        input, "other_namespaces", st.default_section_tokens["other_namespaces"]
    ) - (
        fence_room("other_namespaces")
        if any(_row_copied(pin) for other in served for pin in other.pins)
        else 0
    )
    more = _more_namespaces(rest)
    # A share ends with the newline that joins it to the next part.
    room = (budget - len(more)) // len(served) - 1
    parts: list[str] = []
    citations: list[str] = []
    rows: list[tuple[str, str] | None] = []
    guidance: list[UseGuidance | None] = []
    kinds: list[KindState | None] = []
    shown: list[str] = []
    pins_cut: list[str] = []
    copied = False  # a pin printed was copied from outside Loom
    # One guidance read for the pins of every namespace served.
    listed = await _listed_guidance(input.org, [pin for other in served for pin in other.pins])
    start = 0
    # The guide items and the newline after each, served beside the shares.
    guides_chars = 0
    for other, guide in zip(served, _other_guide_items(served), strict=True):
        end = start + len(other.pins)
        packed = _other_pins(
            other.namespace,
            other.pins,
            RecallGuidance(
                listed.guidance[start:end],
                listed.flags[start:end],
                listed.upstream[start:end],
                listed.trust[start:end],
            ),
            room,
        )
        start = end
        if guide:
            guides_chars += len(guide) + 1
            parts.append(guide)
            citations.append(f"guide:{other.namespace}/{other.guide.revision}")
            rows.append(None)  # a guide is no memory row: it has no receipt
            guidance.append(None)  # and no use guidance
            kinds.append(None)
        if packed.rendered:
            parts.append(packed.rendered)
            copied = copied or _any_copied(packed.kept)
            citations.extend(packed.citations)
            guidance.extend(_served_guidances(packed.kept))
            kinds.extend(item.kind_state for item in packed.kept)
            # Of two rows under one key the newer is printed (`pack_evidence`).
            row_of: dict[str, Any] = {}
            for r in other.pins:
                row_of.setdefault(f"memory:{other.namespace}/{r.memory_key}", r)
            for cite in packed.citations:
                note_row(row_of[cite])  # the revision this section read
                rows.append((other.namespace, str(row_of[cite].memory_key)))
        if guide or packed.rendered:
            shown.append(other.namespace)
        if packed.truncated:
            pins_cut.append(other.namespace)
    if not parts:
        return
    st.put(
        "other_namespaces",
        "\n".join(parts) + more,
        citations=citations,
        rows=rows,
        guidance=guidance,
        kinds=kinds,
        source_count=len(rows),
        extra_meta={"namespaces": shown, "pins_cut": pins_cut},
        extra_chars=guides_chars,
        copied=copied,
    )


_PRIVATE_NOTES: Final = "private_notes"
_PRIVATE_LISTED = 5  # not a setting: the section's token budget is the caller's knob
# The section's default tokens in a pack with a query, whatever its mode: three lines at most.
_PRIVATE_HITS_TOKENS = 150


def _wants_private_notes(st: _PackState) -> bool:
    """Whether the pack serves the caller's private notes: the request wants their section
    or `memories`, which brings it, so a client that asks for `memories` alone gets them. No
    other person can have reviewed one."""
    asked = st.wanted(_PRIVATE_NOTES) or st.wanted("memories")
    return asked and not st.input.reviewed_only


async def _pack_private_notes(st: _PackState) -> None:
    """The caller's own private notes about the pack's namespace, at a session start with no
    query: the pinned ones, then the newest. A pack with a query prints the ones its memory
    search found (`_put_private_hits`)."""
    input = st.input
    if input.query or input.mode != "startup" or not _wants_private_notes(st):
        return
    read = await private_notes.beside("context.pack", partial(_listed_private_notes, input), None)
    if read is None:
        return
    home, rows, listed = read
    # Shaped as a search's hits, for the call that reads a cut note whole (`_get_call`).
    notes = [
        SimpleNamespace(
            row=r,
            namespace=home,
            memory_key=r.memory_key,
            _row_identity=(r.agent, r.user_id, r.session_id),
        )
        for r in rows
    ]
    packed, printed, cut = _cut_lines(
        input,
        _PRIVATE_NOTES,
        _listed_evidence(home, rows, listed),
        notes,
        st.default_section_tokens[_PRIVATE_NOTES],
    )
    for note in printed:
        note_row(note.row)  # the revision this section read
    _put_private_notes(
        st, packed, [hit_row(n) for n in printed], extra_meta={"evidence_truncated": cut}
    )


async def _listed_private_notes(
    input: ContextPackInput,
) -> tuple[str, list[Any], RecallGuidance] | None:
    """The caller's home, the notes about the pack's namespace it lists there and the use
    guidance of each; None for a caller who has none. Listed as the namespace's own startup
    recall lists (`_startup_listing`)."""
    import server.memory.store as memory_repo

    to = await private_notes.held(input.org, input.namespace)
    if to is None:
        return None
    ident, shape = _startup_listing(
        input, to.home, await current_serve_line(input.org, input.namespace)
    )
    shape |= {"private_tag": private_notes.tag(to.team), "limit": _PRIVATE_LISTED}
    pins = memory_repo.list_by_namespace(ident, pinned_only=True, **shape)
    newest: list[Any]
    if input.startup_pins_only:
        pinned, newest = await pins, []
    else:
        pinned, newest = await gather_or_cancel(pins, memory_repo.list_by_namespace(ident, **shape))
    by_key: dict[str, Any] = {}
    for r in [*pinned, *newest]:
        by_key.setdefault(r.memory_key, r)
    rows = list(by_key.values())[:_PRIVATE_LISTED]
    return (to.home, rows, await _listed_guidance(input.org, rows)) if rows else None


def _put_private_hits(st: _PackState, out: MemorySearchOutput) -> None:
    """The private notes the pack's search found, with that search's own verdict: the team's
    search can abstain beside them, and they beside it."""
    input = st.input
    hits = _without_transcript_rows(out.private_results)
    if input.mode == "startup":
        hits = _standing_only(hits)
    if not hits:
        return
    abstain, confidence = out._private_verdict
    packed, printed, cut = _hit_lines(input, _PRIVATE_NOTES, hits, _PRIVATE_HITS_TOKENS)
    _put_private_notes(
        st,
        packed,
        [hit_row(h, input.namespace) for h in printed],
        receipts=[hit_item(h, input.namespace) for h in printed],
        extra_meta={
            "abstain": abstain,
            "retrieval_confidence": confidence,
            "evidence_truncated": cut,
        },
    )


def _put_private_notes(
    st: _PackState,
    packed: PackedEvidence,
    rows: list[tuple[str, str] | None],
    *,
    receipts: list[Item | None] | None = None,
    extra_meta: dict[str, Any],
) -> None:
    """The `private_notes` section: `packed`'s lines, under the head line that names the one
    person they are for, served beside the section's budget."""
    if not packed.rendered:
        return
    head = f"{private_notes.head_line()}\n"
    st.put(
        _PRIVATE_NOTES,
        head + packed.rendered,
        citations=packed.citations,
        rows=rows,
        receipts=receipts,
        guidance=_served_guidances(packed.kept),
        kinds=[item.kind_state for item in packed.kept],
        source_count=packed.source_count,
        copied=_any_copied(packed.kept),
        extra_chars=len(escape_data(head)) + packed.names_chars,
        extra_meta=extra_meta,
    )


async def _pack_skills(st: _PackState) -> None:
    """One line for each published skill of the pack's namespace, then of the other
    memory namespaces the caller took up (`_PackState.taken_up_others`), that asks to
    be listed (`skills.session_listing`). A line is no fetch: `skill.get` loads the
    skill and notes the receipt. The bytes change only when a skill is published or
    archived, a description changes or the caller takes up a namespace. A failed
    taken-up read lists the pack's namespace alone. Nothing for a request narrowed to
    one user or session. A failed listing read raises, and the section is left out."""
    from server.identity.app.skills import session_listing

    input = st.input
    if not _runs(st.wanted, input, "skills"):
        return
    try:
        others = await st.taken_up_others()
    except Exception as e:  # noqa: BLE001 — the pack's own namespace is listed without the others
        degradations.partial("context.pack", "skills_home_only", e)
        log.warning("context.pack: skills of other namespaces not listed: %s", e)
        others = []
    budget = _section_budget(input, "skills", st.default_section_tokens["skills"])
    listing = await session_listing(input.org, [input.namespace, *others], budget)
    if not listing.body:
        return
    st.put(
        "skills",
        listing.body,
        citations=[f"skill:{skill}" for skill in listing.skills],
        source_count=len(listing.skills),
        extra_meta={"left_out": listing.left_out},
    )


_KeyWriters = dict[tuple[str, str], list[dict[str, str]]]


def _writer_label(actors: Any) -> str:
    """` by=<actor>` for a memory line (`author_label`: `unknown` for a row with no
    recorded writer); '' when its one writer is the caller's own principal
    (`writer_actor`). A memory line with no `by=` is therefore the reader's own write,
    and every other person's write names its writer."""
    names = {a for a in actors or [] if a}
    mine = writer_actor()
    return "" if mine and names == {mine} else author_label(names)


def _hit_author(
    actors: _KeyWriters,
    input: ContextPackInput,
    h: Any,
    *,
    label: Callable[[Any], str] = author_label,
) -> str:
    """` by=` for the row a hit came from, as `label` writes it: `author_label` for a
    decision line, which names every writer, and `_writer_label` for a memory line.
    Rows under the hit's key are narrowed by the identity the hit carries (user, session,
    agent, where the leg read them); when the rows left were written by more than one
    actor the label says `unknown`, never a writer whose row this may not be."""
    # Governed text is the approved shared copy, not the namespace's own row of the key.
    if getattr(h, "governed", False):
        return author_label([])
    rows = actors.get(hit_row(h, input.namespace)) or []
    is_fact_row = names_row(h) and getattr(h, "source", "fact") != "chunk"
    row = hit_row_key(h, input.namespace) if is_fact_row else None
    # A fact hit names its memory row. A chunk's identity is its chunk row's, and a shared
    # hit's the promoted row's, which has no actor here: both narrow by the hit's own
    # user, session and agent fields.
    narrow: list[tuple[str, Any]]
    if row is not None and row.agent != SHARED_AGENT:
        narrow = [("agent", row.agent), ("user_id", row.user_id), ("session_id", row.session_id)]
    else:
        narrow = [
            ("user_id", getattr(h, "user_id", "")),
            ("session_id", getattr(h, "session_id", "")),
            ("agent", getattr(h, "_row_agent", None)),
        ]
    for col, value in narrow:
        if value:
            rows = [r for r in rows if r[col] == value]
    names = {r["actor"] for r in rows}
    return label(names if len(names) == 1 else [])


async def _hit_actors(input: ContextPackInput, hits: list[Any]) -> _KeyWriters:
    """Each hit's recorded writers, read inside the request's read scope. {} when the
    read fails: the lines then say by=unknown rather than naming anyone."""
    import server.memory.store as memory_repo

    try:
        return await memory_repo.actors_by_key(
            input.org,
            [hit_row(h, input.namespace) for h in hits],
            scope=request_scope(),
        )
    except Exception as e:  # noqa: BLE001 — authorship labels are best-effort; lines say by=unknown
        degradations.partial("context.pack", "authors_unknown", e)
        log.warning("context.pack: memory authors unavailable: %s", e)
        return {}


def _code_label(hit: Any) -> str:
    """The hit's code state as a line's label: `<state>@<commit>` when a commit put it
    there (`code_change.label`), the state alone otherwise; '' when it names no code."""
    state, commit = _code_state_and_commit(hit)
    return code_change.label(state, commit) or state


def _code_state_and_commit(hit: Any) -> tuple[str, str]:
    """The hit's `code_state` and `code_changed_since`."""
    return (
        str(getattr(hit, "code_state", "") or ""),
        str(getattr(hit, "code_changed_since", "") or ""),
    )


def _code_now(hit: Any, quiet: Any) -> str:
    """`(code moved: …) ` ahead of the text of a hit whose code is now at another name or
    path than it was written against (`code_moved`); '' otherwise, and on the line of an
    out-of-date or upstream-changed hit (`quiet`), whose label is its one parenthetical.
    The line's label carries the state."""
    if quiet:
        return ""
    moved = code_change.note("", moved=getattr(hit, "code_moved", None) or [])
    return f"{moved.lstrip()} " if moved else ""


def _line_text(hit: Any) -> str:
    """The hit's excerpt for its line, without the ` (#<key>)` it ends with
    (`build_excerpt`) when the line's citation shows that key as stored: the key is
    then on the line once. A key the label escapes (`label_part`) stays after the text
    as written, where a reader copies it from."""
    text = str(hit.content_excerpt or "")
    key = str(hit.memory_key)
    return text.removesuffix(f" (#{key})") if label_part(key) == key else text


def _stored_value(hit: Any) -> Any:
    """A hit's stored value decoded when its excerpt (`build_excerpt`) holds all of it:
    the excerpt without the key it ends with, read as JSON. None for an excerpt cut short
    of its value."""
    text = str(hit.content_excerpt or "").removesuffix(f" (#{hit.memory_key})")
    try:
        return json.loads(text)
    except ValueError:
        return None


def _stored_text(hit: Any) -> str | None:
    """The text of a hit's stored value when its excerpt holds all of it (`_stored_value`);
    None for a value that is no string."""
    decoded = _stored_value(hit)
    return decoded if isinstance(decoded, str) else None


def _session_changes(served: list[tuple[str, Any, tuple[str, ...]]]) -> dict[str, Any]:
    """`session_changes` for the memories section's meta, absent when it lists nothing:
    by citation, the commit of each record served that states code as it was before a
    change its session made, and what to state of a fix record whose commit a checkout
    holds (`session_change.served`). A client that holds the checkout reads from it
    which records its checkout already holds the change of. `served` is (citation, hit,
    the hit's tags) in line order."""
    changes = {
        cite: note
        for cite, hit, tags in served
        if (note := session_change.served(tags, _stored_text(hit), _line_text(hit)))
    }
    return {"session_changes": changes} if changes else {}


# A record with more places than this is listed with none: the list rides every pack
# that serves it, and a part of it would not say which code the record is about.
_PLACES_PER_RECORD = 6


def _code_places(served: list[tuple[str, Any]], namespace: str) -> dict[str, Any]:
    """`code_places` for the memories section's meta, absent when it lists nothing: by
    citation, the `path`, `name` and `code_namespace` of the code each record served is
    linked to and was found at (`code_change.located`, read from the hit's `_code_links`),
    each place once, in path order. A client that holds the checkout reads from it which
    records `memory.for_file` gives it at the read of one of those files, so a place is
    listed only where that read reaches the record: `memory.for_file` reads the request's
    own namespace (`namespace`, the pack's) and the code namespace it follows links into,
    so a record in any other namespace has no place listed. `served` is (citation, hit)
    in line order."""
    places: dict[str, list[dict[str, str]]] = {}
    for cite, hit in served:
        home = str(getattr(hit, "namespace", "") or namespace)
        found = sorted(
            {
                (
                    str(link["path"]),
                    str(link.get("qualified_name") or ""),
                    str(link["code_namespace"]),
                )
                for link in getattr(hit, "_code_links", None) or ()
                if code_change.located(link)
                and link["path"]
                and home in (namespace, link["code_namespace"])
            }
        )
        if 0 < len(found) <= _PLACES_PER_RECORD:
            places[cite] = [{"path": p, "name": n, "code_namespace": c} for p, n, c in found]
    return {"code_places": places} if places else {}


async def _pack_decisions_from_hits(
    st: _PackState, decision_hits: list[Any], actors: _KeyWriters, search: MemorySearchOutput
) -> None:
    """Decision-typed hits leave the memories block and render as their
    own tagged section with the structured record (scenario, outcome,
    realized outcome). One search, two planes on the wire: the reader
    sees which plane each line came from. An undecided hit was left out before
    (`serve_line.pack_hits`). The section opens with the label legend, holds what its lines
    say of a replaced decision past its budget (`names_room`), and its meta carries the
    `search`'s verdict, as the memories section's does."""
    from server.memory.app.search.scoring import one_per_key

    input = st.input
    # a decision recorded in several sessions is one line
    decision_hits = one_per_key(decision_hits, input.namespace)
    records, trusts = await asyncio.gather(
        _pack_records(input, [str(h.memory_key) for h in decision_hits]),
        _decision_trust(input, decision_hits),
    )
    lines: list[str] = []
    citations: list[str] = []
    labels: list[str] = []  # the label each line prints, "" for none
    names_leads = [replaced_names.lead(h) for h in decision_hits]
    copied = False  # a line prints copied text (`_prints_copied`)
    for h, t, names_lead in zip(decision_hits, trusts, names_leads, strict=True):
        ns = getattr(h, "namespace", "") or input.namespace
        rec = records.get(str(h.memory_key)) or {}
        excerpt = str(getattr(h, "content_excerpt", "") or "").strip()
        if rec and getattr(h, "use_guidance", None) is not None:
            # The record is read by key, so bind its statement to the guided revision. The
            # stored excerpt is compared, never its served text.
            statement = memory_value(rec, proposed=rec.get("stage") == "proposed")
            digest = getattr(h, "_guidance_content_sha256", "")
            matches = served_content_sha256(statement) == digest if digest else statement == excerpt
            if ns != input.namespace or not matches:
                rec = {}
        stage = str(getattr(h, "stage", "") or "")
        event = getattr(h, "event", None)
        label = served_label.line_label(
            stage,
            "",  # who said it: read for an undecided row alone
            event,
            not_current=served_label.not_current_of(h),
            contradicted_on=str(getattr(h, "contradicted_by_user", "") or ""),
            upstream=getattr(h, "upstream_change", None),
            scope=printed_scope_label(h),
            # The section's own trust read, which a hit served without its fields has too.
            unconfirmed=served_label.unconfirmed_of(t if t is not None else h),
        )
        quote = _turn_quote(t)
        turn = _turn_labels(t, quote)
        if t is not None and t.source_gone:
            turn += served_label.SOURCE_GONE_LABEL
        labels.append(label + names_lead + turn)
        served = served_label.text(
            excerpt,
            stage,
            str(getattr(h, "memory_type", "") or ""),
            json_text=True,
            memory_key=str(h.memory_key),
        )
        scenario = str(rec.get("scenario") or "").strip() or served
        # One date per line: the said day in the bracket replaces the record's after it.
        said = quote is not None and quote.said_at is not None
        made = "" if said else str(rec.get("made_at") or "")[:10]
        author = _hit_author(actors, input, h)
        line = f"- [{label_part(f'{ns}/{h.memory_key}')}{author}{turn}]"
        # The event's or upstream label is the line's one parenthetical: no code note
        # beside it.
        quiet = event or label.startswith(served_label.UPSTREAM_MARK)
        line += (f" {made}" if made else "") + ("" if quiet else code_change.hit_note(h))
        line += f" {served_label.lead(label)}{names_lead}{scenario}{_record_tail(rec)}"
        # A cut of the section or the pack never leaves the line without its check lines
        # (`context_layout.item_safe_cut`).
        checks = check_lines(t.check_flags) if t is not None else []
        copied = copied or _prints_copied(h, checks)
        lines.append("\n".join([one_item(line), *checks]))
        citations.append(f"decision:{ns}/{h.memory_key}")
    # Every decision line names its writer (`by=`), so the said part says whose that is.
    opening = [
        code_change.compared(_code_state_and_commit(h)[0] for h in decision_hits),
        served_label.legend(labels, writer_shown=True),
    ]
    lines[:0] = [sentence for sentence in opening if sentence]
    hits_copied = [_copied(h) for h in decision_hits]
    st.put(
        "decisions",
        "\n".join(lines),
        citations=citations,
        # An abstaining search's rows are no answer: the verdict below marks them so, and
        # a client drops them (the prompt-recall hook does), so none counts as served. The
        # text still prints them, so each has its receipt.
        rows=None if search.abstain else [hit_row(h, input.namespace) for h in decision_hits],
        receipts=[hit_item(h, input.namespace) for h in decision_hits],
        guidance=[
            _served_guidance(getattr(h, "use_guidance", None), is_copied)
            for h, is_copied in zip(decision_hits, hits_copied, strict=True)
        ],
        kinds=[getattr(h, "kind_state", None) for h in decision_hits],
        source_count=len(decision_hits),
        copied=copied,
        extra_chars=names_room(names_leads),
        # When every hit is a decision there is no memories section to carry it.
        extra_meta={
            "abstain": search.abstain,
            "retrieval_confidence": search.retrieval_confidence,
            "retrieval_risk": search.retrieval_risk,
        },
    )
    for entry, t in zip(st.item_guidance.get("decisions") or [], trusts, strict=False):
        if entry is not None:
            apply_trust(entry, t)


async def _pack_records(input: ContextPackInput, keys: list[str]) -> dict[str, dict[str, Any]]:
    """The decision records of `keys`, read by key alone, across users; none under a
    bounded read, which keeps each hit's excerpt. So does a `reviewed_only` pack: a record
    read by key may be another writer's row, or may have changed after the review, and the
    hit's text is what the review covers."""
    if request_scope().narrowed or input.reviewed_only:
        return {}
    try:
        from server.core.ch import get_client
        from server.memory.app.decision import _decision_records

        return await _decision_records(get_client(), input.org, input.namespace, keys)
    except Exception as e:  # noqa: BLE001 — the excerpt is the fallback
        degradations.partial("context.pack", "decision_records_unread", e)
        log.warning("context.pack: decision records unavailable: %s", e)
        return {}


async def _decision_trust(input: ContextPackInput, hits: list[Any]) -> list[TrustFields | None]:
    """Each decision hit's trust fields, with its cited document's links: one read for the
    section."""
    rows = [hit_trust_row(h, input.namespace, i) for i, h in enumerate(hits)]
    trust = await trust_fields(input.org, [r for r in rows if r], with_links=True)
    return [trust.get(str(r["memory_id"])) if r else None for r in rows]


def _turn_quote(t: TrustFields | None) -> QuoteOut | None:
    """The outcome quote of a meeting's or a written thread's decision, when it was
    located in a turn: the quote its line labels; None for any other decision."""
    q = t.quote if t is not None else None
    if t is None or t.origin not in DISCUSSION_ORIGINS or q is None or q.turn_id is None:
        return None
    return q


def _turn_labels(t: TrustFields | None, q: QuoteOut | None) -> str:
    """The day, speaker, time, offset and link labels of `q`, the `_turn_quote` of `t`;
    '' without one."""
    if t is None or q is None:
        return ""
    return turn_labels(
        speaker=q.speaker,
        said_at=q.said_at,
        offset_ms=q.offset_start_ms,
        origin=t.origin,
        precision=q.time_precision,
        link=q.link,
        file=q.recording_file,
        files=q.recording_files,
    )


def _record_tail(rec: dict[str, Any]) -> str:
    """What a decisions line adds from its record: the outcome, the reasoning it states and
    the realized outcome."""
    tail = ""
    if outcome := str(rec.get("outcome") or "").strip():
        tail += f" → decided: {outcome}"
    if states_reason(rec):
        tail += f" (because {str(rec.get('reasoning') or '').strip()[:160]})"
    if realized := str(rec.get("realized_outcome") or "").strip():
        succ = rec.get("success")
        verdict = " (succeeded)" if succ is True else " (failed)" if succ is False else ""
        tail += f"; realized: {realized}{verdict}"
    return tail


def _copied(item: Any) -> bool:
    """Whether a search hit, a stack entry or a passage names a class of text copied from
    outside Loom or read live (`UNTRUSTED_CLASSES`)."""
    return getattr(item, "source_class", None) in UNTRUSTED_CLASSES


def _row_copied(row: Any) -> bool:
    """Whether a stored memory row is read as text copied from outside Loom or read live:
    it stores a class of `UNTRUSTED_CLASSES`, none, or one Loom does not know, as every
    read of such a row names it (`provenance.copied_of`)."""
    return bool(copied_of(str(getattr(row, "source_class", "") or "")))


def _guidance_copied(guidance: UseGuidance | None) -> bool:
    """Whether a use guidance says its row's text is read as copied: it names a class of
    `UNTRUSTED_CLASSES`, or `unknown`, which it names for a row that stores no class or
    one Loom does not know (`provenance.copied_of`). False with no guidance."""
    return guidance is not None and bool(copied_of(guidance.source_class))


def _served_guidance(guidance: UseGuidance | None, copied: bool) -> UseGuidance | None:
    """`guidance` as the pack lists it (`use_guidance[]`), in a record of its own, under
    no record that names its line's class. The fence reads a guidance of class `unknown`
    by the record that holds it, and nothing holds this one, so on a line the pack reads
    as `copied` it names `imported`, the class that line's row is read by: the scope of a
    definition's dispute it carries is then fenced as the line's text is. On any other
    line it is listed as it is."""
    if guidance is None or not copied or guidance.source_class != UNKNOWN:
        return guidance
    return guidance.model_copy(update={"source_class": "imported"})


def _served_guidances(items: list[EvidenceItem]) -> list[UseGuidance | None]:
    """The use guidance of each evidence line, as the pack lists it (`_served_guidance`)."""
    return [_served_guidance(item.use_guidance, item.copied) for item in items]


def _prints_copied(row: Any, checks: Sequence[str]) -> bool:
    """Whether the line of `row` with its check lines `checks` prints copied text, so the
    pack fences its section: the row names a copied class (`_copied`), or a check line
    prints (`check_flags.check_lines`), whatever the row's class. A check line quotes a
    meeting's words and may suggest a glossary term that was copied, and the flag keeps no
    class for either; the pack fences whole sections, and escapes any marker a line holds."""
    return _copied(row) or bool(checks)


def _any_copied(items: list[EvidenceItem]) -> bool:
    """Whether a line of `items` prints copied text: its own of a copied class, or a check
    line (`EvidenceItem.copied`)."""
    return any(item.copied for item in items)


def _fence_reserve(name: str, items: list[EvidenceItem]) -> int:
    """The room a list of section `name` keeps for the section's fence
    (`context_layout.fence_room`) when a line of `items` prints copied text
    (`_any_copied`), whether or not the cut keeps that line; 0 otherwise."""
    return fence_room(name) if _any_copied(items) else 0


def _hit_citation(h: Any, home: str) -> str:
    """`memory:<namespace>/<key>` of a search hit, with `#<resource>` for one that names
    a source resource; a hit with no namespace is of the pack's own (`home`)."""
    cite = f"memory:{h.namespace or home}/{h.memory_key}"
    resource = getattr(h, "source_resource_id", "") or ""
    return f"{cite}#{resource}" if resource else cite


def _hit_evidence(
    h: Any, home: str, *, group: str, score: float, author: str, changed_in: str = ""
) -> EvidenceItem:
    """A search hit as one line of a recalled section. Its section says which group it
    is capped in, the score it is ordered by, how its writer is named and whether the
    session-change comparison applies. The hit's stage serves its text and, with its
    event, labels the line (`served_label`)."""
    stage = str(getattr(h, "stage", "") or "")
    event = getattr(h, "event", None)
    served = served_label.text(
        _line_text(h),
        stage,
        str(getattr(h, "memory_type", "") or ""),
        json_text=True,
        memory_key=str(h.memory_key),
    )
    label = served_label.line_label(
        stage,
        "",  # who said it: read for an undecided row alone
        event,
        not_current=served_label.not_current_of(h),
        contradicted_on=str(getattr(h, "contradicted_by_user", "") or ""),
        upstream=getattr(h, "upstream_change", None),
        scope=printed_scope_label(h),
        unconfirmed=served_label.unconfirmed_of(h),
    )
    checks = tuple(check_lines(getattr(h, "check_flags", None) or ()))
    return EvidenceItem(
        citation=_hit_citation(h, home),
        text=_code_now(h, event or label.startswith(served_label.UPSTREAM_MARK)) + served,
        served_label=label,
        names_lead=replaced_names.lead(h),
        source=getattr(h, "source", "fact") or "fact",
        group=group,
        score=score,
        # Prefer the in-text event date (temporal_anchor) over the session date
        # (valid_at): the rendered date is when the event happened, falling back to
        # when it was discussed.
        temporal_anchor=(getattr(h, "temporal_anchor", "") or getattr(h, "valid_at", "") or ""),
        # the row state rides `status`; `memory_type` is never "conflicted"
        conflict=getattr(h, "status", "") == "conflicted",
        author=author,
        derived_from=tuple(getattr(h, "derived_from", None) or ()),
        code_state=_code_label(h),
        code_rev=str(getattr(h, "code_rev", "") or ""),
        code_written=str(getattr(h, "created_at", "") or ""),
        use_guidance=getattr(h, "use_guidance", None),
        kind_state=getattr(h, "kind_state", None),
        changed_in=changed_in,
        rest_call=rest_call(h),
        discussion_labels=_gone_label(getattr(h, "use_guidance", None)),
        # A meeting decision's words to check, which the item drops with rather than lose.
        after=checks,
        skip_if_unfit=is_hint_key(getattr(h, "memory_key", "")),
        copied=_prints_copied(h, checks),
    )


def _gone_label(guidance: UseGuidance | None) -> str:
    """The bracket label ` source_gone=true` of a decision a person keeps after its
    document was removed, which its guidance, decided with its trust fields, names
    (`source_removed`); "" for any other row."""
    removed = guidance is not None and "source_removed" in guidance.reasons
    return served_label.SOURCE_GONE_LABEL if removed else ""


def _asks_taken_up(st: _PackState) -> bool:
    """Whether the pack's memory search is asked for the taken-up hits: the request
    names the scope, wants the `memories` section, has a query, and is not narrowed to
    one user or session."""
    from server.identity.app.request_scope import request_narrowed

    input = st.input
    return bool(
        input.namespace_scope == "taken_up"
        and st.wanted("memories")
        and input.query
        and not request_narrowed()
    )


async def _taken_up_scope(st: _PackState) -> list[str]:
    """The namespaces the pack's memory search reads under `namespace_scope: taken_up`:
    the ones the caller took up (`_PackState.taken_up_others`, the read `other_namespaces`
    and `skills` share). [] when the request does not ask (`_asks_taken_up`) or the caller
    took none up: the search is then sent with no scope. A failed take-up read is named
    in `degraded` and the home memories are served without the hits."""
    if not _asks_taken_up(st):
        return []
    try:
        return await st.taken_up_others()
    except Exception as e:  # noqa: BLE001 — the home memories are served without the taken-up hits
        degradations.partial("context.pack", "taken_up_memories_dropped", e)
        log.warning("context.pack: taken-up namespaces not read: %s", e)
        return []


def _taken_up_bound(input: ContextPackInput) -> float:
    """The seconds the pack's search holds its answer for the taken-up hits at most:
    the search's own bound, or a quarter of the request's deadline when that is less.
    The search cuts it further by the time the sections have left (`taken_up.resolved`)."""
    return (
        min(taken_up.BOUND_S, input.deadline_ms / 4000) if input.deadline_ms else taken_up.BOUND_S
    )


def _put_taken_up(st: _PackState, taken: list[Any], out: Any) -> None:
    """The `taken_up_memories` section: the search's taken-up hits, one line each, in
    the search's order. Every line names its namespace and its writer (the reader's own
    row included): none of them is in the `memories` section, where a line with no `by=`
    is the reader's own. A decision-typed hit stays a line here; the `decisions` section
    holds the pack's own namespace's. A taken-up hit is never an abstained one, so each
    printed row is named as served, under the namespace that holds it. A hit's text is
    its excerpt, which alone can be as long as the section: a line longer than its share
    of the section is cut and ends with the `memory.get` that reads the row, or with the
    bare mark where that call leaves the share no text (`cut_to_fit`). A hit whose label
    fills its share is left out and `evidence_truncated` is true; with every hit left
    out there is no section."""
    input = st.input
    packed, printed, cut = _hit_lines(
        input, "taken_up_memories", taken, st.default_section_tokens["taken_up_memories"]
    )
    st.put(
        "taken_up_memories",
        packed.rendered,
        citations=packed.citations,
        rows=[hit_row(h, input.namespace) for h in printed],
        receipts=[hit_item(h, input.namespace) for h in printed],
        guidance=_served_guidances(packed.kept),
        kinds=[item.kind_state for item in packed.kept],
        source_count=packed.source_count,
        copied=_any_copied(packed.kept),
        extra_meta={
            "namespaces": list(dict.fromkeys(str(h.namespace) for h in printed)),
            "namespaces_skipped": list(out.namespaces_skipped),
            "evidence_truncated": cut,
        },
    )


def _hit_lines(
    input: ContextPackInput, name: str, hits: list[Any], tokens: int
) -> tuple[PackedEvidence, list[Any], bool]:
    """`_cut_lines` of hits of namespaces other than the pack's, each line naming its
    writer."""
    whole = [
        _hit_evidence(
            h,
            input.namespace,
            group=f"{name}:{h.namespace}",
            score=float(h.similarity or 0.0),
            author=author_label([getattr(h, "author", "")]),
        )
        for h in hits
    ]
    return _cut_lines(input, name, whole, hits, tokens)


def _cut_lines(
    input: ContextPackInput, name: str, whole: list[EvidenceItem], hits: list[Any], tokens: int
) -> tuple[PackedEvidence, list[Any], bool]:
    """`whole`, the evidence of `hits`, as the lines of section `name`, `tokens` its default
    budget, each cut to its share of it; the hits printed; and whether one was left out, also
    when its label filled its share and it has no line."""
    budget = _section_budget(input, name, tokens) - _fence_reserve(name, whole)
    evidence = cut_to_fit(whole, [_get_call(h, input) for h in hits], char_budget=budget)
    packed = pack_evidence(evidence, char_budget=budget)
    hit_behind = {id(item): h for item, h in zip(evidence, hits, strict=True)}
    printed = [hit_behind[id(item)] for item in packed.kept]
    return packed, printed, packed.truncated or not all(item.text for item in evidence)


def _standing_only(hits: list[Any]) -> list[Any]:
    """`hits` without the refuted and set-aside ones (`record_kinds.pursuit`), as the
    startup listing leaves them out."""
    return [h for h in hits if not record_kinds.pursuit(getattr(h, "kind_state", None))]


async def _pack_memories(st: _PackState) -> None:
    input = st.input
    default_section_tokens = st.default_section_tokens
    memories = _runs(st.wanted, input, "memories")
    notes = _wants_private_notes(st)
    if not memories and not (notes and input.query):
        return
    if not input.query:
        # Zero-query startup pack: opinionated pins+recency recall so a
        # session bootstrap gets useful memories without a paid search.
        # Other modes stay query-driven (`_has_words`). The recall is
        # a listing, which no review check filters: a `reviewed_only` pack leaves the
        # section out and names it (`_name_left_out`). A listing takes no scan slot.
        if not input.reviewed_only:
            await _as_listing(_pack_startup_recall(st))
        return
    from server.memory.app.search import handle_memory_search

    # The block assembler runs inside memory.search, so thread pack's
    # per-section budget down in TOKENS to match it. _section_budget
    # returns chars (tokens*4); convert back.
    _memories_token_budget = (
        _section_budget(input, "memories", default_section_tokens.get("memories", 300)) // 4
    )
    others = await _taken_up_scope(st)
    st.asked_taken_up = bool(others)
    # The user SENTINEL ("-") means unset; memory.search reads None as "no filter", so
    # map it rather than filtering on a literal "-". The session filters only under an
    # own_session read scope; otherwise it rides as the reader's, for the ledgers.
    search_input = MemorySearchInput(
        org=input.org,
        namespace=input.namespace,
        agent="*",
        user_id=named(input.user_id),
        session_id=_own_session(input),
        read_scope=input.read_scope,
        query=input.query,
        # A few more than the pack prints: the search drops the undecided hits after its cut,
        # and the pack drops below the ones off the request's line and, at session start,
        # the refuted and set-aside ones.
        top_k=input.top_k + OUT_OF_LINE_SLACK + UNSETTLED_SLACK,
        exclude_keys=input.exclude_keys,
        auto_touch=False,
        quality_filter=True,  # facts, not junk
        # The write-time clip whatever the namespace's retrieval defaults set; the pack
        # budgets tokens itself.
        bodies="full",
        short_summaries=True,  # a summary's head, so it leaves the budget to the rest
        recipe=(
            "quality"
            if input.mode == "debug"
            else "fast"
            if input.mode == "startup"
            else "balanced"
        ),
        # The review check serves no chunk, so a `reviewed_only` pack asks for none.
        include_top_n_unmatched=20 if input.include_chunks and not input.reviewed_only else 0,
        include_tags=True,
        reviewed_only=input.reviewed_only,
        # Unset, the search follows the deployment's default scope.
        namespace_scope="taken_up" if others else None,
    )
    search_input._context_pack_block_tokens = int(_memories_token_budget)
    search_input._reader_session_id = named(input.session_id)
    # A pack runs on every chat turn: its read costs embeddings and ClickHouse reads,
    # and no LLM call in any mode, while the recipe keeps its recall width, less the
    # set-expansion legs. A caller that wants those or the recipe's LLM legs calls
    # memory.search.
    search_input._llm_free = True
    # Marks a pack's search: its legs leave the caller's private notes to `private_results`,
    # and it drops the undecided hits before its verdict, and a taken-up hit off the line
    # before it cuts those.
    search_input._serve_line = line = await current_serve_line(input.org, input.namespace)
    # A row of another repository leaves in each leg's statement, whatever its rank.
    search_input._repo_tags = repo_tags = current_request_repos()
    search_input._private_notes = notes
    search_input._names_replaced = True
    # The search reads the list this pack resolved: one take-up read a pack. Its wait
    # for the taken-up hits ends while the sections have time left, so a home answer
    # that came in time is this section's whatever a taken-up namespace does.
    scope = (
        taken_up.resolved(others, seconds=_taken_up_bound(input), due=st.sections_until)
        if others
        else nullcontext()
    )
    with scope:
        out = await handle_memory_search(search_input)
    _put_private_hits(st, out)
    if not memories:
        return
    found = list(out.results)
    taken_up_found = list(out.taken_up_results)
    if input.mode == "startup":
        # A refuted or set-aside memory answers queries, never the primer: the memories and
        # decisions sections print none, as the listing without a query.
        found = _standing_only(found)
        taken_up_found = _standing_only(taken_up_found)
    found, taken_up_found = pack_hits(
        found, taken_up_found, line, repo_tags=repo_tags, top_k=input.top_k
    )
    # read before the filter below takes the tags off the hits
    tags_of = {id(h): tuple(getattr(h, "tags", None) or ()) for h in found}
    hits = _without_transcript_rows(found)
    # A memory slot 1 prints leaves both the memories and the decisions sections. A hit is
    # told by the id of the head it was served from, and by its key when none was read.
    printed = _slot_memories(await st.slot_result())
    hits = [
        h
        for h in hits
        if (h.namespace or input.namespace) != input.namespace
        or not printed.holds(getattr(h, "_memory_id", ""), h.memory_key)
    ]
    actors = await _hit_actors(input, hits) if hits else {}
    if any(getattr(h, "governed", None) for h in hits):
        # A governed definition of a term the vocabulary section serves with its code refs
        # is left out (R3.8); a plan not ready in time shadows nothing here.
        plan = await st.vocabulary_plan(wait_s=_VOCABULARY_WAIT_S)
        if plan is not None and plan.shadow:
            hits = [
                h
                for h in hits
                if not (getattr(h, "governed", None) and _governed_names(h) & plan.shadow)
            ]
    if input.include_decisions and st.wanted("decisions"):
        decision_hits = [h for h in hits if str(getattr(h, "memory_type", "") or "") == "decision"]
        if decision_hits:
            dec_ids = {id(h) for h in decision_hits}
            hits = [h for h in hits if id(h) not in dec_ids]
            await _pack_decisions_from_hits(st, decision_hits, actors, out)
    # Put whatever the home search found: a taken-up row is the answer exactly when
    # the pack's own namespace has none. No await from here to the `memories` put, so
    # a deadline that stops this section leaves the taken-up one out with it.
    if taken := _without_transcript_rows(taken_up_found):
        _put_taken_up(st, taken, out)
    _put_memories(st, out, hits, actors, tags_of)


def _line_group(h: Any, namespace: str) -> str:
    """The packing group of a hit's line: its resource, else its source and namespace. A
    governed definition is a group of its own, so the per-group cap never moves one below
    another row, and so is a hint note, so one skipped as too long holds no fact slot."""
    if getattr(h, "governed", None):
        return f"governed:{h.memory_key}"
    if is_hint_key(h.memory_key):
        return str(h.memory_key)
    source = getattr(h, "source", "fact") or "fact"
    ns = getattr(h, "namespace", "") or namespace
    return getattr(h, "source_resource_id", "") or f"{source}:{ns}"


def _put_memories(
    st: _PackState,
    out: MemorySearchOutput,
    hits: list[Any],
    actors: _KeyWriters,
    tags_of: dict[int, tuple[str, ...]],
) -> None:
    """The `memories` section: the search's hits as evidence lines within the section's
    budget. The search's `identity` block prints nothing but one line for each name a
    person marked not an entity: first in the section, inside its budget, or alone when
    no hit is printed."""
    input = st.input
    hidden = "\n".join(
        hidden_name_line(entry.asked, entry.namespace, input.namespace)
        for entry in out.identity or ()
        if entry.hidden
    )
    if not hits:
        st.put("memories", hidden)  # the lines alone: an empty body puts no section
        return
    section = _MemoryLines(input.namespace)
    for h in hits:
        item = _hit_evidence(
            h,
            input.namespace,
            group=_line_group(h, input.namespace),
            score=float(getattr(h, "rank_score", 0.0) or 0.0),
            author=_hit_author(actors, input, h, label=_writer_label),
            changed_in=session_change.changed_in(tags_of[id(h)]),
        )
        section.add(item, h)
    lines = section.with_other_claims()
    room = _section_budget(input, "memories", st.default_section_tokens.get("memories", 300))
    room -= _fence_reserve("memories", lines)
    if hidden:
        room -= len(hidden) + 1  # the lines and their newline lead the section
    packed = pack_evidence(
        lines,
        char_budget=room,
        # Keep relevance (rank) order in the packed block; the event
        # date rides each line as a label, not as a sort key.
    )
    # The citations of the hits printed: another definition's line is no hit.
    hit_of = section.hit_of
    cited = [c for c in packed.citations if c in hit_of]
    if st.vocabulary_task is not None:
        for at, item in enumerate(packed.kept):
            hit = hit_of.get(item.citation)
            if hit is not None and getattr(hit, "governed", None):
                st.governed_at.setdefault(item.citation, at)
                for name in _governed_names(hit):
                    st.governed_served.setdefault(name, item.citation)
    st.put(
        "memories",
        "\n".join(part for part in (hidden, packed.rendered) if part),
        citations=packed.citations,
        # see _pack_decisions_from_hits: an abstaining search shows no answer
        rows=None if out.abstain else [section.row_of[c] for c in packed.citations],
        # Two rows of one key share a citation and one is printed: the receipt names
        # that one, at its own version.
        receipts=[section.receipt_of[id(item)] for item in packed.kept],
        guidance=_served_guidances(packed.kept),
        kinds=[item.kind_state for item in packed.kept],
        source_count=packed.source_count,
        copied=_any_copied(packed.kept),
        extra_chars=packed.names_chars,
        extra_meta={
            "evidence_groups": packed.groups,
            "evidence_truncated": packed.truncated,
            "abstain": out.abstain,
            "abstain_reason": out.abstain_reason,
            "retrieval_confidence": out.retrieval_confidence,
            "retrieval_risk": out.retrieval_risk,
            "route_agreement": out.route_agreement,
            **_session_changes([(c, hit_of[c], tags_of[id(hit_of[c])]) for c in cited]),
            **_code_places([(c, hit_of[c]) for c in cited], input.namespace),
        },
    )


@dataclass
class _MemoryLines:
    """The `memories` section's hits as its lines, and what each line stands for."""

    home: str  # the pack's namespace
    items: list[EvidenceItem] = field(default_factory=list)
    hits: list[Any] = field(default_factory=list)
    # By citation: the stored row behind the line (a chunk's parent), and its first hit.
    row_of: dict[str, tuple[str, str]] = field(default_factory=dict)
    hit_of: dict[str, Any] = field(default_factory=dict)
    # By the `id` of a line's item, what a read receipt records for it.
    receipt_of: dict[int, Item | None] = field(default_factory=dict)

    def add(self, item: EvidenceItem, hit: Any) -> None:
        self.items.append(item)
        self.hits.append(hit)
        self.row_of[item.citation] = hit_row(hit, self.home)
        self.hit_of.setdefault(item.citation, hit)

    def with_other_claims(self) -> list[EvidenceItem]:
        """The section's items with the other claims of its disputed definitions, as the
        dispute mark of each definition hit serves them. A disputed definition's item
        carries, for `pack_evidence`, the citations of the claims its own mark lists
        and the mark's `incomplete` (`EvidenceItem.others`).

        Another claim is data: an item of its own after its definition's line, under a
        lead that prefers no claim, with its own writer label, never the definition's.
        A claim that is itself a hit is printed once, where it ranks, and its text
        starts with the lead. A printed claim is a row of the section, with a receipt
        at the version the mark names and no guidance of its own."""
        home = self.home
        # Only a hit of the pack's namespace can be a claim of its definitions.
        keys = [h.memory_key if (h.namespace or home) == home else "" for h in self.hits]
        details = [dispute_of(getattr(h, "use_guidance", None)) for h in self.hits]
        leads, under = place_dispute_items(list(zip(keys, details, strict=True)))
        cited: dict[str, str] = {}
        for key, item in zip(keys, self.items, strict=True):
            if key:
                cited.setdefault(key, item.citation)
        lines: list[EvidenceItem] = []
        for hit, item, detail, lead, claims in zip(
            self.hits, self.items, details, leads, under, strict=True
        ):
            line = replace(item, text=f"{lead} {item.text}") if lead else item
            if detail is not None and disputed(detail):
                listed = tuple(
                    cited.get(o.memory_key) or f"memory:{home}/{o.memory_key}"
                    for o in detail.others
                )
                line = replace(line, others=OtherDefinitions(listed, detail.incomplete))
            lines.append(line)
            self.receipt_of[id(line)] = hit_item(hit, home)
            versions = {i.key: i for i in other_claims(getattr(hit, "use_guidance", None), home)}
            for claim in claims:
                other = EvidenceItem(
                    citation=f"memory:{home}/{claim.memory_key}",
                    text=f"{claim.lead} {claim.body}",
                    author=_writer_label([claim.actor]),
                    follows=item.citation,
                    copied=claim.copied,
                )
                lines.append(other)
                self.row_of[other.citation] = (home, claim.memory_key)
                self.receipt_of[id(other)] = versions.get(claim.memory_key)
        return lines


async def _pack_procedures(st: _PackState) -> None:
    input = st.input
    if not _runs(st.wanted, input, "procedures"):
        return
    situation = input.situation or input.query
    from server.memory.app.procedure import handle_procedure_match, own_procedures

    # Two-factor match when the caller separated the state it is in from
    # the objective it pursues: the situation scores the precondition
    # axis, the query the goal axis. One string alone matches by situation.
    goal = (
        input.query.strip()
        if input.situation and input.query and input.query.strip() != situation.strip()
        else None
    )
    match_input = ProcedureMatchInput(
        org=input.org,
        namespace=input.namespace,
        agent="*",
        user_id=input.user_id,
        session_id=_own_session(input) or _WM_SENTINEL,
        situation=situation,
        goal=goal,
        top_k=min(input.top_k, 5),
    )
    match_input._serve_line = await current_serve_line(input.org, input.namespace)
    match_input._repo_tags = current_request_repos()
    out = await handle_procedure_match(match_input)
    matches = own_procedures(list(out.matches))
    explore_meta: dict[str, Any] = {}
    if matches and _explore_this_pack(input, situation):
        # Exploration: withhold the top match so the ledger learns how the run goes without
        # it. Deterministic per (org, namespace, session, run, situation): a session that
        # asks twice gets the same answer twice.
        held = matches.pop(0)
        st.withheld_procedures.append(str(held.memory_key))
        explore_meta = {"explore": True, "withheld": [str(held.memory_key)]}
    if matches:
        lines = []
        citations = []
        for m in matches:
            steps = "; ".join(m.steps[:6])
            citations.append(f"procedure:{m.namespace}/{m.memory_key}")
            st.shown_procedures.append(str(m.memory_key))
            # Trust labels ride the line: an unexercised machine-mined
            # procedure is advice to weigh, not a script; fail-prone steps
            # are pitfalls the runs exposed.
            status = getattr(m, "status", "authored")
            label = " (unproven)" if status == "candidate" else ""
            prone = list(getattr(m, "fail_prone_steps", []) or [])
            avoid = f" | pitfalls: {'; '.join(prone[:3])}" if prone else ""
            lines.append(_procedure_line(m, label, steps, avoid))
        # A match's guidance names its row's class, `unknown` for a row that stores none.
        guides = [getattr(m, "use_guidance", None) for m in matches]
        guides_copied = [_guidance_copied(g) for g in guides]
        st.put(
            "procedures",
            "\n".join(lines),
            citations=citations,
            rows=[(str(m.namespace or input.namespace), str(m.memory_key)) for m in matches],
            guidance=[
                _served_guidance(g, is_copied)
                for g, is_copied in zip(guides, guides_copied, strict=True)
            ],
            source_count=len(matches),
            copied=any(guides_copied),
            extra_meta=explore_meta or None,
        )


async def _pack_knowledge(
    st: _PackState, request: SearchRequest | None, plan: ReadPlan
) -> CheckedPassages | None:
    if request is None:
        return None
    from server.knowledge.app.knowledge_search import not_noise
    from server.knowledge.app.source_passages import collect

    # A worker copy's source state is read with the passages' marks (`CheckedPack._marked`);
    # the source states of the coverage while the passages are searched.
    with coverage_tally.collect(st.tally):
        passages, st.sources = await beside(
            collect(request, plan, st.input.agent, keep=not_noise()),
            st.input.org,
            request.namespaces,
            mirrors=plan.searched_sources,
            left=st.sections_left,
        )
    return passages


def _knowledge_item(
    input: ContextPackInput, h: _SearchHit, place: int, results: int
) -> EvidenceItem:
    """A passage's line: cited by its section, not just its document, when the chunk knows
    where it sits (`knowledge:ns/uri#A > B > C`); a passage of a meeting or chat dated by
    when it was said and labelled with who said it (`discussion_hits.evidence_labels`),
    and a transcript's followed by its low-confidence words."""
    from server.knowledge.app import discussion_hits

    said = h.discussion
    unsure = discussion_hits.low_confidence_line(said, h.content) if said is not None else ""
    return EvidenceItem(
        citation=(
            f"knowledge:{h.namespace or input.namespace}/{h.source_uri}"
            + (f"#{h.section}" if getattr(h, "section", "") else "")
        ),
        # a section an open mark ranks lower is led by the note a hit carries
        text=f"{h.stale_note.strip()}\n{h.content}" if h._lowered_by is not None else h.content,
        source="knowledge",
        group=h.source_uri,
        # The passages come in served order, a stale one already moved below its fresh
        # peers: the pack sorts by score, so each scores by its place, not its rank score.
        score=float(results - place),
        temporal_anchor=discussion_hits.said_day(said) if said is not None else "",
        use_guidance=getattr(h, "use_guidance", None),
        discussion_labels=discussion_hits.evidence_labels(said, source_link=h.source_link)
        if said is not None
        else "",
        after=(unsure,) if unsure else (),
        copied=_copied(h),
    )


def _put_knowledge(st: _PackState, results: list[_SearchHit]) -> None:
    input, default_section_tokens = st.input, st.default_section_tokens
    if results:
        evidence = [
            _knowledge_item(input, h, place, len(results)) for place, h in enumerate(results)
        ]
        packed = pack_evidence(
            evidence,
            char_budget=_section_budget(
                input,
                "knowledge",
                default_section_tokens.get("knowledge", 300),
            )
            - _fence_reserve("knowledge", evidence),
        )
        # A passage is no stored row: the section names no served row, and a receipt
        # for the chunk each printed line came from.
        hit_behind = {id(item): h for item, h in zip(evidence, results, strict=True)}
        st.put(
            "knowledge",
            packed.rendered,
            citations=packed.citations,
            receipts=[document_item(hit_behind[id(item)], input.namespace) for item in packed.kept],
            guidance=_served_guidances(packed.kept),
            discussion=[hit_behind[id(item)].discussion for item in packed.kept],
            source_count=packed.source_count,
            copied=_any_copied(packed.kept),
            extra_meta={
                "evidence_groups": packed.groups,
                "evidence_truncated": packed.truncated,
            },
        )


async def _pack_conversations(st: _PackState) -> None:
    """Past-session turns that match the query, by words alone: a turn near in meaning but
    not about the prompt would be injected without the agent asking. The section is left
    out unless a turn holds two of the query's rare words (one under `history_cue`, whose
    own words never count). The request's current session is already in context and is
    not searched. A failure of this section leaves the rest of the pack (`_optional_section`)."""
    from server.auth.fanout import namespaces_to_search
    from server.knowledge.app import session_search

    input = st.input
    if not _runs(st.wanted, input, "conversations"):
        return
    query = _conversation_query(input)
    namespaces, _skipped = await namespaces_to_search(input.org, input.namespace, "all_mine")
    page = await session_search.search(
        session_search.SessionQuery(
            org=input.org,
            namespace=input.namespace,
            agent="*",
            namespaces=namespaces,
            query=query,
            phrase=None,
            mode="lexical",
            order="relevance",
            since=None,
            until=None,
            mine=False,
            thread_id=None,
            role=None,
            run_id=None,
            user_id=None,
            top_k=input.top_k,
            lexical_weight=1.0,
            scope=request_scope(),
            exclude_thread=named(input.session_id),
        )
    )
    # Rare words of the query one turn must hold: one with a history cue, which is the
    # other half of the evidence that the turn is about the prompt.
    need = 1 if input.history_cue else 2
    if not any(h.rare_matched >= need for h in page.hits):
        return
    lines = [turn_line(h, home=input.namespace) for h in page.hits]
    char_budget = _section_budget(
        input, "conversations", st.default_section_tokens.get("conversations", 300)
    )
    rendered, fitted = fit_lines(CONVERSATIONS_HEADER, lines, char_budget)
    shown = page.hits[:fitted]
    st.put(
        "conversations",
        rendered,
        citations=[h.ref for h in shown],
        source_count=len(shown),
        extra_meta={"lexical_hits": len(shown), "evidence_truncated": len(shown) < len(lines)},
    )


def _conversation_query(input: ContextPackInput) -> str:
    """The words the conversations section searches by: the query, less a history cue's
    own words under `history_cue`; "" when no word is left long enough to index."""
    query = _without_cue_words(input.query) if input.history_cue else input.query
    return query if bm25.query_tokens(query, min_len=bm25.MIN_TERM_LEN) else ""


def _without_cue_words(query: str) -> str:
    """`query` without the words of a history cue ("why did we", "last time"): under a cue
    they would count as rare words of a short prompt and match turns that merely hold
    them."""
    return " ".join(
        w for w in query.split() if w.strip(string.punctuation).casefold() not in HISTORY_CUE_WORDS
    )


async def _pack_runs(st: _PackState) -> None:
    input = st.input
    # The manifest of recent sessions and runs, for the agent that reads its own history.
    # Opt-in; identity-scoped; fail-open inside runs_manifest.
    if not _runs(st.wanted, input, "runs"):
        return
    from server.memory.app.runs_manifest import runs_manifest

    body, count = await runs_manifest(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        limit=int(input.runs_limit),
    )
    if body:
        st.put("runs", body, source_count=count, extra_meta={"sessions": count})


# The sections that search. Under the Postgres authority their reads share the pack's one
# claim on the org's scan slots (`run_checked_pack`). The others are listings, whose own
# reads take no slot, as outside a pack; a search one runs (the stack's procedure match and
# knowledge layer) counts on the pack's claim.
_SEARCHES = frozenset({"memories", "procedures", "knowledge", "conversations"})
# Sections a pack that runs others waits for only while those run: each is cached per
# process, and a cold read goes on without the pack (`SingleFlight.run`).
_ADVISORY = frozenset({"namespace_health", "mentor"})


async def _as_listing[T](work: Awaitable[T]) -> T:
    """`work` as a listing of the pack: its own reads take no scan slot, and a search it
    runs counts on the pack's claim."""
    with scan_slots.listing():
        return await work


async def _optional_section(
    name: str, work: Awaitable[Any], failed: dict[str, str] | None = None
) -> Any:
    """`work`'s answer, or None when it raised, which is noted and, in `failed`, recorded
    under `name` by its error code."""
    try:
        return await work
    except Exception as error:  # noqa: BLE001 — a failed optional section leaves other sections available
        degradations.partial("context.pack", f"{name}_dropped", error)
        log.warning("context.pack: section %s failed: %s", name, error)
        if failed is not None:
            failed[name] = error_code(error)
        return None


# Of a request's `deadline_ms`, the share its sections have, counted from the request's
# arrival. The caller has its answer inside the deadline when the round trip and the
# pack's assembly fit in the rest; nothing here bounds those two.
_SECTION_SHARE = 0.75


def _sections_until(input: ContextPackInput) -> float | None:
    """The loop time at which the sections stop; None without a deadline."""
    if not input.deadline_ms:
        return None
    left = input.deadline_ms * _SECTION_SHARE / 1000.0 - request_work.age_s()
    return asyncio.get_running_loop().time() + left


async def _await_sections(
    until: float | None, sections: dict[str, Awaitable[Any]], advisory: Collection[str]
) -> tuple[list[Any], list[str], bool]:
    """Each section's result, in the dict's order, once every section but the `advisory`
    ones has finished, or at loop time `until`; the sections still running then, and whether
    `until` came first. A section still running yields None and its task is cancelled; an
    inference thread or a ClickHouse statement it started is not stopped with it. A section
    the wait holds (one not `advisory`) that ends cancelled ends the wait: the others are
    cancelled, then `CancelledError` is raised. With `until`, the sections are started with
    that cut declared, a fixed one (`cut_deadline`): a search's wait for the local
    reranker's slot ends before it, and no wait is taken for an inference that would end
    past it."""
    loop = asyncio.get_running_loop()
    with cut_deadline.cut_at(until) if until is not None else nullcontext():
        tasks = {name: asyncio.ensure_future(work) for name, work in sections.items()}
    try:
        held = {task for name, task in tasks.items() if name not in advisory}
        timed_out = False
        while held:
            left = None if until is None else max(0.0, until - loop.time())
            done, held = await asyncio.wait(held, timeout=left, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                timed_out = True
                break
            if any(task.cancelled() for task in done):
                raise asyncio.CancelledError
        stopped = [name for name, task in tasks.items() if not task.done()]
        answers = [task.result() if task.done() else None for task in tasks.values()]
        return answers, stopped, timed_out
    finally:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)


def _section_work(
    st: _PackState, request: SearchRequest | None, plan: ReadPlan
) -> dict[str, Awaitable[Any]]:
    """The producer of every section but `decisions` and `taken_up_memories`, which the
    memories section writes from its hits, as it does `private_notes` for a query."""
    input = st.input
    return {
        "skills": _pack_skills(st),
        "other_namespaces": _pack_other_namespaces(st),
        "working_memory": _pack_working_memory(st),
        "profile": _pack_profile(st),
        "namespace_health": _advisory_health(input, st.wanted, st.put),
        "namespace_guide": _pack_namespace_guide(st),
        "mentor": _advisory_mentor(input, st.wanted, st.put),
        "memory_stack": _pack_memory_stack(st, plan),
        "memories": _pack_memories(st),
        "procedures": _pack_procedures(st),
        "knowledge": _pack_knowledge(st, request, plan),
        "conversations": _pack_conversations(st),
        "runs": _pack_runs(st),
        _PRIVATE_NOTES: _pack_private_notes(st),
    }


# The weekly count of ended scoped memories runs beside the sections, under this name; it
# is no section and renders nothing.
_SCOPED_ENDED = "scoped_ended"


async def _pack_scoped_ended(st: _PackState) -> None:
    """A startup pack that names `scoped_ended_since` counts the caller's session and
    branch memories that ended since then. A read that fails is noted by `scoped_ended`
    and leaves no count, as one the deadline cuts does: the plugin asks again."""
    input = st.input
    if input.mode == "startup" and input.scoped_ended_since is not None:
        since = to_naive_utc(input.scoped_ended_since)
        st.scoped_ended = await scoped_ended(input.org, input.namespace, since)


# The sections a pack runs, in `_section_work`'s order: the order of its coverage legs. No
# leg names `private_notes`: every caller's pack would say something of them.
_PACK_SECTIONS: tuple[str, ...] = (
    "skills",
    "other_namespaces",
    "working_memory",
    "profile",
    "namespace_health",
    "namespace_guide",
    "mentor",
    "memory_stack",
    "memories",
    "procedures",
    "knowledge",
    "conversations",
    "runs",
)
# The sections whose reads count what the request's per-item scope leaves out.
_COUNTING_SECTIONS = ("memory_stack", "knowledge")
# The sections a `reviewed_only` pack never serves: every one but the memory search, whose
# check filters its rows. Listings and other planes hold no review by another person and
# are cut before a filter could run.
_NEVER_REVIEWED: tuple[str, ...] = tuple(name for name in _PACK_SECTIONS if name != "memories")
_LEFT_OUT = {"skipped": "reviewed_only"}


def _name_left_out(st: _PackState) -> None:
    """Name, in `section_meta`, each section a `reviewed_only` pack leaves out that the
    request asked for: one of `_NEVER_REVIEWED` the request wants (and whose flag is
    set, for the three served under one), and `memories` for a pack with no query, whose
    startup recall is a listing. A named section has no body and no block."""
    input = st.input
    for name in _NEVER_REVIEWED:
        if _asked(st.wanted, input, name):
            st.section_meta[name] = dict(_LEFT_OUT)
    if st.wanted("memories") and not input.query:
        st.section_meta["memories"] = dict(_LEFT_OUT)


def _left_out_line(section_meta: dict[str, dict[str, Any]]) -> str:
    """The last line of a `reviewed_only` pack's text: the sections left out, in the
    order of `section_meta` (block order). "" when none is."""
    names = [name for name, meta in section_meta.items() if meta.get("skipped") == "reviewed_only"]
    return f"Left out (reviewed_only): {', '.join(names)}" if names else ""


async def _gather_sections(
    st: _PackState, request: SearchRequest | None, plan: ReadPlan, until: float | None = None
) -> tuple[CheckedStack | None, CheckedPassages | None]:
    input = st.input
    if input.reviewed_only:
        # The memory search alone runs: its check filters the rows before the cut, and
        # the `decisions` and `taken_up_memories` sections are written from its hits. No
        # producer of another section is started (`_name_left_out`).
        work: dict[str, Awaitable[Any]] = {"memories": _pack_memories(st)}
    else:
        work = _section_work(st, request, plan)
    sections: dict[str, Awaitable[Any]] = {
        name: _optional_section(name, task if name in _SEARCHES else _as_listing(task), st.failed)
        for name, task in work.items()
    }
    if not input.reviewed_only:
        sections[_SCOPED_ENDED] = _as_listing(_pack_scoped_ended(st))
    # A pack that runs no other section waits for the advisory ones like any section. A
    # section whose scope already failed (`st.failed`) returns at once and does not count.
    runs_others = any(
        _runs(st.wanted, input, name) and name not in st.failed
        for name in _PACK_SECTIONS
        if name not in _ADVISORY
    )
    advisory = _ADVISORY if runs_others else ()
    answers, stopped, timed_out = await _await_sections(until, sections, advisory)
    if timed_out:
        # an unfinished count leaves no section out: the pack answers no count. Nor do the
        # private notes, whose read runs, and is cut, for a caller who has none too.
        st.cut.extend(name for name in stopped if name not in (_SCOPED_ENDED, _PRIVATE_NOTES))
        # the decisions section is written from the memories section's hits
        if "memories" in st.cut and input.include_decisions and st.wanted("decisions"):
            st.cut.append("decisions")
        # and so is the taken-up section, for a request the scope applied to
        if "memories" in st.cut and st.asked_taken_up:
            st.cut.append("taken_up_memories")
    else:
        st.not_ready.extend(stopped)
    # A section that counts what the request's per-item scope leaves out and did not finish
    # leaves the count partial, which would read as exact: the pack answers none.
    if any(name in st.cut or name in st.failed for name in _COUNTING_SECTIONS):
        per_item_scope.note_uncounted()
    # Read by name: a section added to `work` moves no other section's answer.
    results = dict(zip(sections, answers, strict=True))
    return (
        cast("CheckedStack | None", results.get("memory_stack")),
        cast("CheckedPassages | None", results.get("knowledge")),
    )


def _in_block_order(
    st: _PackState,
) -> tuple[dict[str, str], dict[str, dict[str, Any]], list[tuple[str, str]]]:
    """The sections and their meta in block order, and every section name
    in that order paired with its body (empty when it rendered nothing)."""
    input = st.input
    ordered_names = _ordered_section_names(input.block_order)
    # The section coroutines run concurrently and each writes its own key into
    # `sections` / `section_meta` when it finishes, so insertion order is completion order:
    # two identical calls could serialise the same content with the keys in a different
    # order. Provider prompt caches (and any KV-cache layer in front of a self-hosted engine)
    # match on a byte-identical prefix, so a reordered key is a cache miss on everything
    # after it. Rebuild both dicts in block order so the wire bytes are a function of the
    # content alone.
    sections = {name: st.sections[name] for name in ordered_names if st.sections.get(name)}
    section_meta = {
        name: st.section_meta[name] for name in ordered_names if name in st.section_meta
    }
    ordered = [(name, sections.get(name, "")) for name in ordered_names]
    return sections, section_meta, ordered


def _context_blocks(
    ordered: list[tuple[str, str]], section_meta: dict[str, dict[str, Any]]
) -> list[ContextBlock]:
    """One ContextBlock per section that rendered, priority = block order."""

    blocks = [
        ContextBlock(
            label=_BLOCK_LABELS.get(name, name),
            section=name,
            rendered=body,
            tokens_estimate=_tokens_estimate(body),
            citations=list(section_meta.get(name, {}).get("citations") or []),
            priority=idx,
            truncated=bool(section_meta.get(name, {}).get("truncated")),
            source_count=int(section_meta.get(name, {}).get("source_count") or 0),
        )
        for idx, (name, body) in enumerate(ordered)
        if body
    ]
    return blocks


def _clone_pack(prefix: _PackState) -> _PackState:
    return _PackState(
        input=prefix.input,
        default_section_tokens=dict(prefix.default_section_tokens),
        sections=dict(prefix.sections),
        section_meta=copy.deepcopy(prefix.section_meta),
        truncated=prefix.truncated,
        shown_procedures=list(prefix.shown_procedures),
        withheld_procedures=list(prefix.withheld_procedures),
        extra_chars=dict(prefix.extra_chars),
        item_rows={name: list(rows) for name, rows in prefix.item_rows.items()},
        item_receipts={name: list(items) for name, items in prefix.item_receipts.items()},
        item_guidance={name: list(items) for name, items in prefix.item_guidance.items()},
        item_discussion={name: list(items) for name, items in prefix.item_discussion.items()},
        cut=list(prefix.cut),
        not_ready=list(prefix.not_ready),
        scoped_ended=prefix.scoped_ended,
        # the resolved value only: no render waits for the read
        out_of_date_slot=prefix.out_of_date_slot,
        failed=dict(prefix.failed),
        sources=prefix.sources,
        tally=prefix.tally,
        # the resolved plan only: no render waits for it
        vocabulary=prefix.vocabulary,
        vocabulary_present=prefix.vocabulary_present,
        vocabulary_failed=prefix.vocabulary_failed,
        vocabulary_none=prefix.vocabulary_none,
        governed_served=dict(prefix.governed_served),
        governed_at=dict(prefix.governed_at),
    )


def _without_private_notes(prefix: _PackState) -> _PackState:
    """The pack of `prefix` as the team's rows alone make it."""
    st = _clone_pack(prefix)
    for held in (st.sections, st.section_meta, st.item_rows, st.item_receipts, st.item_guidance):
        held.pop(_PRIVATE_NOTES)
    return st


def _put_optional(
    st: _PackState,
    name: str,
    put: Callable[[_PackState], None],
    contributions: set[str] | None = None,
) -> _PackState:
    staged = _clone_pack(st)
    try:
        put(staged)
    except Exception as error:  # noqa: BLE001 — a failed optional renderer leaves its prefix intact
        degradations.partial("context.pack", f"{name}_dropped", error)
        log.warning("context.pack: section %s failed: %s", name, error)
        st.failed[name] = error_code(error)
        return st
    if contributions is not None and staged != st:
        contributions.add(name)
    return staged


def _put_vocabulary(st: _PackState) -> None:
    """The vocabulary section: at startup the index, else the lines of the entries the
    prompt names, less those a printed governed definition of the same term replaces
    (an entry whose line shows the reader no code refs, R3.8). The meta is written
    whenever the plan ran, the body empty or not; without a plan, only a request that
    asked for vocabulary gets one (`dropped` when it could not be decided, `none` when
    nothing is delivered here), so the pack of a namespace without vocabulary is
    unchanged."""
    plan = st.vocabulary
    input = st.input
    if plan is None:
        explicit = input.include_vocabulary is True
        if st.vocabulary_failed and (
            st.vocabulary_present or explicit or input.vocabulary_manifest
        ):
            st.section_meta["vocabulary"] = {"dropped": True}
        elif explicit and st.vocabulary_none:
            st.section_meta["vocabulary"] = {
                "served_ids": [],
                "shadowed": [],
                "matched": 0,
                "complete": True,
                "none": True,
            }
        return
    shadowed: list[dict[str, str]] = []
    if plan.block is None:
        body, complete = vocabulary_render.index_body(plan.compiled, tokens=plan.tokens)
        served: tuple[str, ...] = ()
    else:
        line_of = dict(zip(plan.block.served, plan.block.lines, strict=True))
        for entry_id in plan.block.served:
            e = plan.compiled.by_id[entry_id]
            by = next(
                (st.governed_served[k] for k in sorted(e.keys_text) if k in st.governed_served), ""
            )
            if by and not vocabulary_render.readable_refs(e, plan.view):
                shadowed.append({"id": e.id, "by": by, "line": escape_data(line_of[e.id])})
        gone = {s["id"] for s in shadowed}
        served = tuple(i for i in plan.block.served if i not in gone)
        # the block's own lines: no later match moves up into a shadowed line's room
        body = vocabulary_render.joined([line_of[i] for i in served])
        # every named term the session does not hold has its line in the block: none past
        # the five a prompt delivers, none over the budget
        complete = not plan.block.past_cap and not plan.block.left_out
    meta: dict[str, Any] = {
        "served_ids": list(served),
        "shadowed": shadowed,
        "matched": len(plan.matches),
        "complete": complete,
    }
    if plan.compiled.capped:
        meta["capped"] = plan.compiled.capped
    if plan.stale_count:
        meta["stale_count"] = plan.stale_count
    st.put(
        "vocabulary",
        body,
        citations=[f"vocabulary:{i}" for i in served],
        source_count=len(served),
        extra_meta=meta,
    )
    if not body:
        st.section_meta["vocabulary"] = meta  # put writes nothing for an empty body


def _give_back_shadowed(
    st: _PackState, present: list[tuple[str, str]], parts: list[str], rendered: str
) -> bool:
    """Put back in the vocabulary section each line a governed definition shadowed when
    the pack's cut dropped that definition, so the agent reads one of the two; whether
    the section changed. Only when the cut left everything up to the section's place
    whole: the section then grows, and the budget with it, ahead of every part the cut
    reaches. The section is put again without the cut definitions, so its lines keep the
    block's order and its meta is the one `put` writes."""
    meta = st.section_meta.get("vocabulary")
    if not meta or not meta.get("shadowed"):
        return False
    names = [name for name, _ in present]
    kept = served_item_counts(rendered, names, require_citation=True).get("memories", 0)
    if all(st.governed_at[s["by"]] < kept for s in meta["shadowed"]):
        return False
    order = _ordered_section_names(st.input.block_order)
    place = order.index("vocabulary")
    head = [part for name, part in zip(names, parts, strict=True) if order.index(name) <= place]
    if not rendered.startswith("\n\n".join([DATA_NOTE, *head])):
        return False
    st.governed_served = {
        k: by for k, by in st.governed_served.items() if st.governed_at[by] < kept
    }
    _put_vocabulary(st)
    return True


def _added_budget(
    st: _PackState, ordered: list[tuple[str, str]], section_meta: dict[str, dict[str, Any]]
) -> tuple[dict[str, int], int]:
    """What each section served on top of `token_budget` adds (`added_chars`, fenced when
    it holds copied text), noted in its meta, and the pack's character budget with them and
    with what every other section holds past its own."""
    added = added_chars(
        ordered,
        ADDED_SECTIONS,
        st.default_section_tokens,
        st.extra_chars,
        _copied_sections(section_meta),
    )
    for name, chars in added.items():
        section_meta[name]["added_chars"] = chars
    past = sum(st.extra_chars.get(name, 0) for name, body in ordered if body and name not in added)
    # Every section with a mark holds the legend of those words; the pack prints it once
    # (`served_label.legend_once`).
    repeated = max(0, sum(served_label.REPLACED_PART in body for _, body in ordered) - 1)
    past -= repeated * NAMES_LEGEND_CHARS
    return added, int(st.input.token_budget) * 4 + sum(added.values()) + past


def _copied_sections(section_meta: dict[str, dict[str, Any]]) -> frozenset[str]:
    """The sections `put` marked as holding copied text, which the rendered pack fences."""
    return frozenset(name for name, meta in section_meta.items() if meta.get("copied"))


def _render_checked_pack(
    prefix: _PackState,
    stack: MemoryStackOutput | None,
    hits: list[_SearchHit] | None,
    *,
    contributions: set[str] | None = None,
) -> ContextPackOutput:
    st = _clone_pack(prefix)
    if stack is not None:
        st = _put_optional(
            st, "memory_stack", lambda target: _put_memory_stack(target, stack), contributions
        )
    if hits is not None:
        st = _put_optional(
            st, "knowledge", lambda target: _put_knowledge(target, hits), contributions
        )
    st = _put_optional(st, "vocabulary", _put_vocabulary)
    input = st.input
    sections, section_meta, ordered = _in_block_order(st)
    blocks = _context_blocks(ordered, section_meta)
    # The sections served on top of `token_budget` lengthen the pack by what they hold,
    # so the home sections are cut where they are cut without them.
    added, char_budget = _added_budget(st, ordered, section_meta)
    # The line that names the sections left out is reserved inside the budget before the
    # sections are fitted, so the cut never falls in it.
    left_out = _left_out_line(section_meta)
    reserved = len(left_out) + 2 if left_out else 0
    present, rendered_parts, rendered, was_truncated = _render_pack(
        ordered, char_budget - reserved, _copied_sections(section_meta)
    )
    if _give_back_shadowed(st, present, rendered_parts, rendered):
        # The vocabulary section grew by the lines a cut governed definition shadowed, and
        # the budget by what the section now adds, as for a section served so from the
        # start.
        sections, section_meta, ordered = _in_block_order(st)
        blocks = _context_blocks(ordered, section_meta)
        added, char_budget = _added_budget(st, ordered, section_meta)
        present, rendered_parts, rendered, was_truncated = _render_pack(
            ordered, char_budget - reserved, _copied_sections(section_meta)
        )
    truncated = st.truncated or was_truncated
    stable_sections, prefix_len, stable_hash = _stable_prefix(
        input, present, rendered_parts, rendered
    )

    shown = [name for name, _ in present]
    # Per section, the item lines whose guidance the pack lists.
    guided = served_item_counts(rendered, shown, require_citation=True)
    # The line is the whole text when no section has any.
    text = "\n\n".join(part for part in (rendered, left_out) if part)
    section_count = len([v for v in sections.values() if v])
    out = ContextPackOutput(
        procedure_keys=list(dict.fromkeys(st.shown_procedures)),
        procedure_keys_withheld=list(dict.fromkeys(st.withheld_procedures)),
        rendered=text,
        sections=sections,
        blocks=blocks,
        use_guidance=[
            item
            for name, lines in guided.items()
            for item in st.item_guidance.get(name, [])[:lines]
            if item is not None
        ],
        discussion=[
            item
            for name, lines in guided.items()
            for item in st.item_discussion.get(name, [])[:lines]
            if item is not None
        ],
        section_meta=section_meta,
        section_count=section_count,
        truncated=truncated,
        token_budget=input.token_budget,
        mode=input.mode,
        tokens_estimate=_tokens_estimate(text),
        fill_ratio=round(
            home_tokens(text, present, added, char_budget - input.token_budget * 4)
            / input.token_budget,
            3,
        )
        if input.token_budget
        else 0.0,
        stable_sections=stable_sections,
        stable_prefix_chars=prefix_len,
        stable_hash=stable_hash,
        partial=bool(st.cut),
        partial_reason=(
            f"deadline {input.deadline_ms} ms: {', '.join(st.cut)} not finished" if st.cut else ""
        ),
        scoped_ended=st.scoped_ended,
        out_of_date=st.out_of_date_slot,
        coverage=_pack_coverage(st, empty=section_count == 0),
        vocabulary_manifest=st.vocabulary.manifest if st.vocabulary is not None else None,
    )
    out._served_rows = served_rows(rendered, shown, st.item_rows)
    # A listed guidance that holds a dispute mark serves the other definitions' text, so
    # each is an item too, in the namespace of the row it is listed with.
    out._served_items = served_rows(rendered, shown, st.item_receipts) + [
        other
        for name, lines in guided.items()
        for receipt, item in zip(
            st.item_receipts.get(name, [])[:lines],
            st.item_guidance.get(name, [])[:lines],
            strict=False,
        )
        if receipt is not None and item is not None
        for other in other_claims(item.use_guidance, receipt.namespace)
    ]
    if _PRIVATE_NOTES in st.sections:
        out._team_part = _render_checked_pack(_without_private_notes(prefix), stack, hits)
    return out


def _pack_coverage(st: _PackState, *, empty: bool) -> Coverage:
    """The pack's coverage in the summary view: one leg per section it lists
    (`_listed`), in pack order (`_pack_leg`); the sources of the namespaces its knowledge
    section searched; the copies that section's reads left out for their state and the
    chunks they left out for the audience (`st.tally`); and the namespaces the request
    withheld for their default label, counted apart from any copy
    (`reach.withheld_counts`). `empty` says no section rendered anything. When the request
    lost a namespace to its audience, every leg reads partly searched for it but the
    knowledge leg, whose reads counted what the audience cost them: that one reads so when
    part of it went uncounted."""
    cut = reach.audience_cut()
    legs = [
        audience_marked(
            _pack_leg(st, name),
            st.tally.audience_uncounted if name == "knowledge" else cut,
        )
        for name in _PACK_SECTIONS
        if _listed(st.wanted, st.input, name)
    ]
    served = any(leg.leg == "knowledge" and leg.state in SERVED_STATES for leg in legs)
    sources = st.sources if served and isinstance(st.sources, list) else []
    return present_coverage(
        legs,
        sources=sources,
        withheld=(st.tally.counts() if served else {}) | reach.withheld_counts(),
        empty=empty,
        view="summary",
        narrowed=reach.narrowed(),
    )


def _pack_leg(st: _PackState, name: str) -> LegCoverage:
    """Section `name`'s leg: skipped when `reviewed_only` left it out (`filtered_out`) or
    its producer did not run it (`_skip_reason`); cut off when the deadline stopped it, or
    when it is advice the other sections finished before (`not_ready`); unavailable with
    the code of the error its producer or renderer raised; partly searched when the
    knowledge section's source states could not be read (`sources_unread`); else
    searched."""
    if st.section_meta.get(name, {}).get("skipped") == "reviewed_only":
        return LegCoverage(leg=name, state="skipped", reason="filtered_out")
    if (reason := _skip_reason(st.input, name)) is not None:
        return LegCoverage(leg=name, state="skipped", reason=reason)
    if name in st.cut:
        return LegCoverage(leg=name, state="cut_off", reason="deadline")
    if name in st.not_ready:
        return LegCoverage(leg=name, state="cut_off", reason="not_ready")
    if name in st.failed:
        return LegCoverage(leg=name, state="unavailable", reason=st.failed[name])
    if name == "knowledge" and isinstance(st.sources, SourcesUnread):
        return LegCoverage(leg=name, state="partial", reason="sources_unread")
    return LegCoverage(leg=name, state="searched")


@dataclass
class CheckedPack:
    _prefix: _PackState
    _stack: CheckedStack | None
    _direct: CheckedPassages | None
    marked: bool
    lost: bool = False
    _contributions: set[str] = field(default_factory=set, init=False)
    _ordinary_mode: bool = field(default=False, init=False)
    _failed: bool = field(default=False, init=False)
    _ordinary_ready: bool = field(default=False, init=False)
    _output: ContextPackOutput | None = field(default=None, init=False)
    _checking: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    def publication_proofs(self) -> tuple[SearchProofs, ...]:
        if self._ordinary_mode or self.lost or self._failed:
            return ()
        proofs: list[SearchProofs] = []
        if "knowledge" in self._contributions and self._direct is not None:
            proofs.extend(self._direct.publication_proofs())
        if "memory_stack" in self._contributions and self._stack is not None:
            proofs.extend(self._stack.publication_proofs())
        return tuple(proofs)

    async def _marked(self, hits: list[_SearchHit]) -> list[_SearchHit]:
        """The passages with what their documents say: use guidance by the code each
        section describes and whether a worker copy's source is syncing, and those a mark
        ranks lower led by its note and moved down."""
        from server.knowledge.app import hit_marks

        return await hit_marks.mark_passages(self._prefix.input.org, hits, op="context.pack")

    def fresh(self) -> bool:
        if self._failed:
            return False
        if self._ordinary_mode:
            return self._ordinary_ready
        return all(
            child is None or (not child.lost and child.fresh())
            for child in (self._direct, self._stack)
        )

    async def _fallback(self) -> ContextPackOutput:
        from server.knowledge.app.source_corpus import LostCorpus

        if self._failed:
            raise LostCorpus()
        if self._ordinary_mode and self._output is not None:
            return self._output.model_copy(deep=True)
        self._ordinary_mode, self.lost = True, True
        try:
            direct, stack = None, None
            if self._direct is not None:
                try:
                    with coverage_tally.collect(self._prefix.tally):
                        direct = await self._marked(await self._direct.ordinary())
                except Exception as exc:  # noqa: BLE001 — a failed ordinary section is omitted without retry
                    degradations.partial("context.pack", "knowledge_dropped", exc)
                    self._prefix.failed["knowledge"] = error_code(exc)
                    self._direct.discard()
                    self._direct = None
            if self._stack is not None:
                try:
                    stack = await self._stack.ordinary()
                except Exception as exc:  # noqa: BLE001 — a failed ordinary section is omitted without retry
                    degradations.partial("context.pack", "memory_stack_dropped", exc)
                    self._prefix.failed["memory_stack"] = error_code(exc)
                    self._stack.discard()
                    self._stack = None
            self._output = _render_checked_pack(self._prefix, stack, direct)
            self._ordinary_ready = True
            return self._output.model_copy(deep=True)
        except BaseException:
            self._failed = True
            raise

    async def ordinary(self) -> ContextPackOutput:
        async with self._checking:
            with private_work() if self.marked else nullcontext():
                return await self._fallback()

    async def current(self) -> ContextPackOutput:
        from server.knowledge.app.source_corpus import LostCorpus

        async with self._checking:
            with private_work() if self.marked else nullcontext():
                if self._failed:
                    raise LostCorpus()
                if self._ordinary_mode:
                    return await self._fallback()
                try:
                    direct, stack, failed = None, None, False
                    if self._direct is not None:
                        try:
                            with coverage_tally.collect(self._prefix.tally):
                                direct = await self._marked(await self._direct.current())
                        except Exception as exc:  # noqa: BLE001 — a failed optional section cannot expose a partial mixed pack
                            degradations.partial("context.pack", "knowledge_dropped", exc)
                            self._prefix.failed["knowledge"] = error_code(exc)
                            self._direct.discard()
                            self._direct, failed = None, True
                    if self._stack is not None:
                        try:
                            stack = await self._stack.current()
                        except Exception as exc:  # noqa: BLE001 — a failed optional section cannot expose a partial mixed pack
                            degradations.partial("context.pack", "memory_stack_dropped", exc)
                            self._prefix.failed["memory_stack"] = error_code(exc)
                            self._stack.discard()
                            self._stack, failed = None, True
                    if failed or not self.fresh():
                        return await self._fallback()
                    contributions: set[str] = set()
                    output = _render_checked_pack(
                        self._prefix, stack, direct, contributions=contributions
                    )
                    if not self.fresh():
                        return await self._fallback()
                    self._contributions = contributions
                    return output
                except BaseException:
                    self._failed = True
                    raise


async def run_checked_pack(input: ContextPackInput) -> CheckedPack:
    input = input.model_copy(deep=True)
    until = _sections_until(input)
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app import knowledge_search, source_access

    st = _PackState(input, dict(_DEFAULT_SECTION_TOKENS[input.mode]), sections_until=until)
    request = None
    scopes: set[str] = set()
    if input.reviewed_only:
        # No knowledge scope is resolved and no source access prepared: the sections that
        # read documents are left out.
        _name_left_out(st)
    elif _runs(st.wanted, input, "knowledge"):
        try:
            request = await knowledge_search.resolve_search(
                KnowledgeSearchInput(
                    org=input.org,
                    namespace=input.namespace,
                    query=input.query,
                    top_k=input.top_k,
                    namespace_scope="all_mine",
                    rerank="none",
                )
            )
            scopes.update(request.namespaces)
        except Exception as err:  # noqa: BLE001 — scope failure omits only the optional direct knowledge section
            degradations.partial("context.pack", "knowledge_scope_dropped", err)
            log.warning("context.pack: knowledge scope unavailable")
            st.failed["knowledge"] = error_code(err)
    if input.include_knowledge and st.wanted("memory_stack") and not input.reviewed_only:
        scopes.add(input.namespace)
    # The knowledge section counts the copies a stale list holds back (`ReadPlan.keeps_stale`).
    plan = (
        await source_access.prepare(
            input.org, sorted(scopes), keeps_stale=request is not None, counts_left_out=True
        )
        if scopes
        else source_access.ReadPlan(input.org)
    )
    with private_work() if plan.marked else nullcontext():
        _start_out_of_date(st)
        _start_vocabulary(st)
        # Under the Postgres authority the search sections' ClickHouse reads, and those of a
        # search a listing runs, count on one scan slot claim of the org for the whole pack,
        # not one a section (`_SEARCHES`).
        with scan_slots.counting(input.org):
            stack, direct = await _gather_sections(st, request, plan, until)
        # Resolved once, before any render: the renders run on clones and never wait. The
        # read ran beside the sections, so it is done here in the normal case.
        st.out_of_date_slot = await st.slot_result()
        st.vocabulary = await st.vocabulary_plan()
        return CheckedPack(st, stack, direct, plan.marked)


async def handle_context_pack(input: ContextPackInput) -> ContextPackOutput:
    from server.knowledge.app import source_publication

    checked = await run_checked_pack(input)
    output = await checked.current()
    for proof in checked.publication_proofs():
        source_publication.retain(proof)
    # Every render sets it (`_render_checked_pack`); the metric never fails the pack.
    if output.coverage is not None:
        metrics.record_coverage("context.pack", output.coverage)
    return output


async def _working_memory_layers(input: Any) -> tuple[list[Any], list[str]]:
    """The pack's working-memory blocks, narrowest scope first, one per key, and the line
    each renders as. None is noted for the run's record here: the section notes the blocks
    its text carries (`_pack_working_memory`).

    A pack for a RUN also carries the session's blocks (run `-`). A pack for a SESSION also
    carries the agent's blocks (session `-`, run `-`), where the plugin's "where was I" note
    (`session:<project>`) and any note an MCP client left for the next agent live. The
    SessionStart primer names its new session, so the agent layer is the only one holding
    anything the first time; without it the primer would never show the note it was written
    for."""
    from html import escape as _esc

    from server.memory.app.working_memory import handle_working_memory_render

    mine = str(getattr(input, "session_block", "") or "")
    run = input.run_id or _WM_SENTINEL
    session = input.session_id or _WM_SENTINEL
    layers = [(session, run)]
    if run != _WM_SENTINEL:
        layers.append((session, _WM_SENTINEL))
    if session != _WM_SENTINEL:
        layers.append((_WM_SENTINEL, _WM_SENTINEL))
    blocks: list[Any] = []
    for sid, rid in layers:
        out = await handle_working_memory_render(
            WorkingMemoryRenderInput(
                org=input.org,
                namespace=input.namespace,
                agent=input.agent,
                user_id=input.user_id,
                session_id=sid,
                run_id=rid,
                format="xml",
                limit=20,
            )
        )
        seen = {b.block_key for b in blocks}
        blocks.extend(b for b in out.blocks if b.block_key not in seen and _own_bookmark(b, mine))
    # Each block is rendered whole, so a multi-line note (the plugin's session state) keeps
    # its body.
    lines = [
        f'<working-memory block="{_esc(b.block_key, quote=True)}">'
        f"{escape_data(b.content)}</working-memory>"
        for b in blocks
    ]
    return blocks, lines
