"""The question walk of an `assist` pass: the order its steps run in and the code each
ends a question with, what stops the walk for every question, the key a drafted answer
would be stored under, and what the pass row and `curator.status` hold of the walk. An
open missing-knowledge report is a question too: it is decided before the gaps, needs
no gap recording, shares the pass's bounds and is sent nowhere when it reads as
sensitive.

A tick runs over the worker test's world (a run ledger kept in a list, the registry,
the lease and the clock answered by the test). The report read, the gap build, the
eligibility check, the claims, the stored fact and the search are answered by the test,
and each read is logged in the order it was made. The `drafting` fixture lets the draft
step run after the walk, over a scripted model and a review queue kept in a dict.
"""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.knowledge.app import gap_drafts, report_questions
from server.knowledge.app.gap_drafts import BuiltGap
from server.knowledge.app.report_questions import ReportQuestion
from server.knowledge.domain.gaps import gap_id
from server.knowledge.store import reports as reports_store
from server.memory.api.models_crud import MemorySetOutput
from server.memory.app import (
    curator_draft_review,
    curator_drafts,
    curator_opinions,
    curator_questions,
    curator_status,
)
from server.memory.app import curator_gates as gates
from server.memory.domain import curator as codes
from server.memory.domain import curator_prompts as prompts
from server.memory.domain.definitions import CURATOR_DRAFT_KIND
from server.memory.workers import curator as worker
from server.settings import settings
from server.tasks.app import run
from server.tasks.domain.session_runs import PASS_AGENT
from server.workers import pass_context
from tests.unit import test_curator_worker as _worker_tests
from tests.unit.clickhouse_local import CLICKHOUSE, ddl
from tests.unit.clickhouse_local import run as run_local
from tests.unit.switch_state import switch_off, switch_stale

# The walk itself: the worker test's world answers it with no walk.
_WALK = curator_questions.walk
# The eligibility check itself: the `asked` fixture answers it by gap id.
_ELIGIBILITY = gap_drafts.eligibility

world = _worker_tests.world
ORG, NOW, DAY, COUNTS = (
    _worker_tests.ORG,
    _worker_tests.NOW,
    _worker_tests.DAY,
    _worker_tests.COUNTS,
)
NS = "team"
# The steps a question's reads belong to, in the order the walk makes them.
STEPS = ("eligibility", "definition", "draft", "stored", "other_wording", "search")
# The codes that end the walk: every question of a pass is counted under the one.
_ENDS_THE_WALK = ("gaps_off", "capture_off")


def _gap(n: int, *samples: str) -> BuiltGap:
    """The gap of a question nobody else in these tests asks."""
    head = f"QUESTION-MARK-{n} how do we deploy"
    return BuiltGap(gap_id(ORG, NS, head), head, samples)


def _passage(text: str) -> SimpleNamespace:
    return SimpleNamespace(context="Runbook", content=text)


# The day every walk of these tests reads its report window for.
WINDOW = date(2030, 3, 1)
FILED = datetime(2030, 2, 1, tzinfo=UTC)


def _report(n: int, problem: str = "") -> ReportQuestion:
    """An open missing-knowledge report, filed `n` hours after the first."""
    text = problem or f"REPORT-MARK-{n} nothing says how refunds work"
    return ReportQuestion(f"rep-{n:04d}", text, FILED + timedelta(hours=n))


def _hit(text: str) -> SimpleNamespace:
    """A passage of a shared document, as the draft step reads one."""
    return SimpleNamespace(
        context="Handbook", content=text, source_uri="kb://refunds.md", revision=3, chunk_idx=0
    )


class _Questions:
    """What the walk reads besides the worker's world, set by the test."""

    def __init__(self, world: Any) -> None:
        self.world = world
        # The open missing-knowledge reports, oldest filed first, or what the read raises.
        self.reports: list[ReportQuestion] | Exception = []
        # The (day, limit) of each report read, and the limit of each gap read.
        self.report_reads: list[tuple[date, int]] = []
        self.gap_limits: list[int] = []
        # The walk of the last pass, as the draft step got it.
        self.walked: curator_questions.Walk | None = None
        self.gaps: list[BuiltGap] = []
        # The epoch second the latest gap build was written at.
        self.built_s = NOW - 3600
        # The capture level, or what its read raises.
        self.capture: str | Exception = "query"
        # Whether a source of the namespace is mirrored, or what the read raises.
        self.mirrored: bool | Exception = False
        self.shared: bool | Exception = True
        self.over_cap = False
        # gap id -> the code `gap_drafts.eligibility` answers, or what it raises.
        self.ineligible: dict[str, str | Exception] = {}
        # (source kind, resource id) of each review candidate.
        self.claims: set[tuple[str, str]] = set()
        # The keys a fact is stored under, deleted or not.
        self.stored: set[str] = set()
        # head -> the passages the shared search answers, or what it raises.
        self.passages: dict[str, list[Any] | Exception] = {}
        # In order: (step, the gap id, key or head it read).
        self.reads: list[tuple[str, str]] = []
        # Whether each eligibility check counted marked askers alone, in order.
        self.marked_only: list[bool] = []
        self.cost_events: list[dict[str, Any]] = []
        self.failures: list[tuple[str, str]] = []
        # Called before each question's first read with its gap id.
        self.before: Any = lambda gap: None

    def steps(self) -> list[str]:
        """The steps that read, in order, each once."""
        return list(dict.fromkeys(step for step, _ in self.reads))

    async def tick(self) -> dict[str, Any]:
        """One tick a cadence later than the last, and the row of its pass."""
        self.world.clock.advance(DAY + 1)
        assert (await worker.run_pass())["passes"] == 1
        return self.world.ledger.passes(NS)[-1]


@pytest.fixture
def asked(world: Any, monkeypatch: pytest.MonkeyPatch) -> _Questions:
    q = _Questions(world)
    world.modes = {NS: "assist"}
    switch_off()

    async def run_step(org: str, namespace: str, began: float) -> Any:
        return curator_opinions.ModelWork()

    async def walk(org: str, namespace: str, began: float) -> Any:
        # The worker names no day; the tests fix the one the window is read for.
        q.walked = await _WALK(org, namespace, began, WINDOW)
        return q.walked

    async def open_missing_questions(
        org: str, namespace: str, day: date, limit: int
    ) -> list[ReportQuestion]:
        assert (org, namespace) == (ORG, NS)
        q.report_reads.append((day, limit))
        if isinstance(q.reports, Exception):
            raise q.reports
        return q.reports[:limit]

    async def most_asked(org: str, namespace: str, limit: int) -> tuple[int, list[BuiltGap]]:
        assert (org, namespace) == (ORG, NS)
        q.gap_limits.append(limit)
        return (q.built_s, q.gaps[:limit])

    async def eligibility(
        org: str, namespace: str, gap: str, since_s: int, minimum: int, *, marked_only: bool = False
    ) -> tuple[str, list[str]]:
        # No erasure since the build, and the asker floor as the deployment sets it.
        assert (org, namespace, since_s, minimum) == (ORG, NS, q.built_s, 3)
        q.before(gap)
        q.reads.append(("eligibility", gap))
        q.marked_only.append(marked_only)
        code = q.ineligible.get(gap, "")
        if isinstance(code, Exception):
            raise code
        return code, ([] if code else ["a question"])

    async def already_claimed(org: str, namespace: str, kind: str, resource_id: str) -> bool:
        assert (org, namespace) == (ORG, NS)
        mine = {gap.gap_id for gap in q.gaps}
        if not isinstance(q.reports, Exception):
            mine |= {codes.report_source(report.report_id) for report in q.reports}
        step = (
            "definition"
            if kind == "knowledge_gap"
            else "draft"
            if resource_id in mine
            else "other_wording"
        )
        if codes.report_of(resource_id):
            # A report's first read is its claim.
            q.before(resource_id)
        q.reads.append((step, resource_id))
        return (kind, resource_id) in q.claims

    async def get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        # The identity a promotion writes its fact under, read where the last write is,
        # a deleted fact included.
        assert (identity.org, identity.namespace, identity.agent) == (ORG, NS, PASS_AGENT)
        assert (identity.user_id, identity.session_id) == ("-", "-")
        assert kw == {
            "scope": curator_questions.WHOLE_NAMESPACE,
            "fresh": True,
            "strong": True,
            "include_tombstoned": True,
        }
        q.reads.append(("stored", key))
        return object() if key in q.stored else None

    async def shared_passages(org: str, namespace: str, query: str, top_k: int) -> list[Any]:
        assert (org, namespace, top_k) == (ORG, NS, 4)
        # The search is a call made for the org, under the namespace it reads.
        billed = curator_questions.customer._attribution.get()
        assert billed is not None and (billed.org, billed.namespace) == (ORG, NS)
        q.reads.append(("search", query))
        found = q.passages.get(query, [])
        if isinstance(found, Exception):
            raise found
        return found

    async def level_uncached(org: str, namespace: str) -> str:
        if isinstance(q.capture, Exception):
            raise q.capture
        return q.capture

    async def mirrored(org: str, namespace: str) -> bool:
        if isinstance(q.mirrored, Exception):
            raise q.mirrored
        return q.mirrored

    async def has_shared_document(org: str, namespace: str) -> bool:
        if isinstance(q.shared, Exception):
            raise q.shared
        return q.shared

    async def namespace_over_cap(org: str, namespace: str, **kw: Any) -> bool:
        return q.over_cap

    monkeypatch.setattr(curator_questions, "walk", walk)
    monkeypatch.setattr(report_questions, "open_missing_questions", open_missing_questions)
    monkeypatch.setattr(curator_questions, "time", world.clock)
    monkeypatch.setattr(curator_opinions, "run_step", run_step)
    monkeypatch.setattr(gap_drafts, "most_asked", most_asked)
    monkeypatch.setattr(gap_drafts, "eligibility", eligibility)
    monkeypatch.setattr(curator_questions.definition_drafts, "already_claimed", already_claimed)
    monkeypatch.setattr(curator_questions.memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(curator_questions.knowledge_search, "shared_passages", shared_passages)
    monkeypatch.setattr(gates.capture_consent, "level_uncached", level_uncached)
    monkeypatch.setattr(gates.source_access, "has_active_mirrored_sources", mirrored)
    monkeypatch.setattr(gates.document_reads, "has_shared_document", has_shared_document)
    monkeypatch.setattr(gates, "namespace_over_cap", namespace_over_cap)
    monkeypatch.setattr(
        curator_questions, "emit_worker_cost_event_for", lambda **kw: q.cost_events.append(kw)
    )
    monkeypatch.setattr(
        pass_context, "note_failure", lambda e, what="": q.failures.append((what, str(e)))
    )
    monkeypatch.setattr(settings, "knowledge_gaps_enabled", True)
    monkeypatch.setattr(settings, "knowledge_gaps_min_askers", 3)
    monkeypatch.setattr(settings, "curator_cap_share", 0.25)
    return q


def _questions(row: dict[str, Any]) -> dict[str, Any]:
    return row["metadata"]["questions"]


def _codes(row: dict[str, Any]) -> list[str]:
    """The code of each question the row holds, most asked first."""
    return list(_questions(row)["by_hash"].values())


# ---------------------------------------------------------------- the order of the steps

# Each code with the step whose read ends the question under it, and how the test makes
# that step end it. Every later step would end the question too, were it reached.
_ENDS: dict[str, tuple[str, Any]] = {
    "gap_ineligible": (
        "eligibility",
        lambda q, g: q.ineligible.update({g.gap_id: gap_drafts.INELIGIBLE}),
    ),
    "older_misses": (
        "eligibility",
        lambda q, g: q.ineligible.update({g.gap_id: gap_drafts.OLDER_MISSES}),
    ),
    "erasure": ("eligibility", lambda q, g: q.ineligible.update({g.gap_id: gap_drafts.ERASURE})),
    "definition_draft_exists": (
        "definition",
        lambda q, g: q.claims.add(("knowledge_gap", g.gap_id)),
    ),
    "already_drafted": ("draft", lambda q, g: q.claims.add(("curator_draft", g.gap_id))),
    "drafted_other_wording": (
        "other_wording",
        lambda q, g: q.claims.add(("curator_draft", gap_id(ORG, NS, g.samples[1]))),
    ),
    "no_evidence": ("search", lambda q, g: q.passages.update({g.head: []})),
    "sensitive_passage": (
        "search",
        lambda q, g: q.passages.update({g.head: [_passage("the deploy password=hunter2xyzzy42")]}),
    ),
    "draftable": ("search", lambda q, g: None),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("code", list(_ENDS))
async def test_the_steps_run_in_order_and_the_first_to_end_wins(
    asked: _Questions, code: str
) -> None:
    """A step that ran after an earlier one ended the question would read what the
    question no longer needs, and the search would embed a question nobody may draft
    for; a wrong code would tell the admin to fix the wrong thing."""
    gap = _gap(1, "how do we ship", "deploy steps")
    asked.gaps = [gap]
    asked.passages = {gap.head: [_passage("Deploys go out on Tuesdays.")]}
    step, end = _ENDS[code]
    # Every step after the one under test would end the question as well.
    later = [c for c, (s, _) in _ENDS.items() if STEPS.index(s) > STEPS.index(step)]
    for other in later:
        if other != "draftable":
            _ENDS[other][1](asked, gap)
    end(asked, gap)

    row = await asked.tick()
    assert _codes(row) == [code]
    assert _questions(row)["counts"] == {"draftable": int(code == "draftable"), code: 1}
    # The reads stop at the step that ended the question, and come in the walk's order.
    assert asked.steps() == list(STEPS[: STEPS.index(step) + 1])
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "ok")


@pytest.mark.asyncio
async def test_a_fact_under_the_draft_key_counts_as_drafted(asked: _Questions) -> None:
    """An accepted draft whose candidate was erased leaves the fact as the only record:
    without this read the question would be drafted a second time."""
    first, second = _gap(1, "how do we ship"), _gap(2)
    asked.gaps = [first, second]
    asked.passages = {g.head: [_passage("Deploys go out on Tuesdays.")] for g in asked.gaps}
    asked.stored = {curator_questions.draft_key(first.gap_id)}
    row = await asked.tick()
    assert _codes(row) == ["already_drafted", "draftable"]
    assert _questions(row)["counts"] == {"draftable": 1, "already_drafted": 1}
    # The first question ended at the stored fact: no other wording was read, no search.
    assert [step for step, _ in asked.reads[:4]] == ["eligibility", "definition", "draft", "stored"]
    assert [head for step, head in asked.reads if step == "search"] == [second.head]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "stop"),
    [
        ("gaps_off", lambda q, mp: mp.setattr(settings, "knowledge_gaps_enabled", False)),
        ("capture_off", lambda q, mp: setattr(q, "capture", "off")),
    ],
)
async def test_gaps_off_and_no_query_text_stop_the_walk(
    asked: _Questions, monkeypatch: pytest.MonkeyPatch, code: str, stop: Any
) -> None:
    """Gaps off and a namespace that keeps no query text decide every question at
    once: a search made there would embed a question nobody may keep, or text the
    namespace refused."""
    asked.gaps = [_gap(n) for n in (1, 2, 3)]
    asked.passages = {g.head: [_passage("Deploys go out on Tuesdays.")] for g in asked.gaps}
    stop(asked, monkeypatch)
    row = await asked.tick()
    assert _codes(row) == [code] * 3
    assert _questions(row)["counts"] == {"draftable": 0, code: 3}
    # No question was read: no eligibility check, no claim, no fact and no search.
    assert asked.reads == []
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "ok")


def _counted(
    asked: _Questions, monkeypatch: pytest.MonkeyPatch, misses: dict[str, list[tuple[str, bool]]]
) -> None:
    """Decide step 1 with the eligibility check itself, over `misses`: by question,
    each miss as (its asker, whether it carries the rule mark). The store's two reads
    answer what their statements answer: the gap's row, and per question that reaches
    the floor its distinct askers and those of them with a marked miss."""

    async def validity(org: str, namespace: str, since_s: int, minimum: int) -> str:
        return ""

    async def gap_for_draft(org: str, namespace: str, gap: str) -> dict[str, Any]:
        asked.reads.append(("eligibility", gap))
        found = next(g for g in asked.gaps if g.gap_id == gap)
        return {"head": found.head, "samples": list(found.samples)}

    async def draft_queries(
        org: str, namespace: str, queries: list[str], min_askers: int
    ) -> list[tuple[str, int, int]]:
        assert (org, namespace, min_askers) == (ORG, NS, 3)
        counted = []
        for query in sorted(set(queries)):
            rows = misses.get(query, [])
            askers = {asker for asker, _ in rows}
            if len(askers) >= min_askers:
                counted.append((query, len(askers), len({a for a, marked in rows if marked})))
        return counted

    monkeypatch.setattr(gap_drafts, "eligibility", _ELIGIBILITY)
    monkeypatch.setattr(gap_drafts, "validity", validity)
    monkeypatch.setattr(gap_drafts.repo, "gap_for_draft", gap_for_draft)
    monkeypatch.setattr(gap_drafts.repo, "draft_queries", draft_queries)


def _misses(marked: int, unmarked: int) -> list[tuple[str, bool]]:
    """The misses of `marked` people whose search was recorded under the rule and of
    `unmarked` other people whose search was not."""
    return [(f"m{n}", True) for n in range(marked)] + [(f"u{n}", False) for n in range(unmarked)]


@pytest.mark.asyncio
async def test_marked_askers_decide_the_floor_in_a_mirrored_namespace(
    asked: _Questions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a namespace with a mirrored source an unmarked miss may depend on what a
    mirror held for its asker: counted towards the floor it would draft from a
    question too few people are known to have asked without one, and held against the
    floor it would keep a question three marked askers support from its draft."""
    enough, short = _gap(1), _gap(2)
    asked.gaps = [enough, short]
    asked.passages = {g.head: [_passage("Deploys go out on Tuesdays.")] for g in asked.gaps}
    asked.mirrored = True
    _counted(asked, monkeypatch, {enough.head: _misses(3, 1), short.head: _misses(2, 1)})
    row = await asked.tick()
    assert _codes(row) == ["draftable", "older_misses"]
    assert _questions(row)["counts"] == {"draftable": 1, "older_misses": 1}
    # The question that waits ended at step 1: no claim was read and no search made.
    assert [step for step, read in asked.reads if read in (short.gap_id, short.head)] == [
        "eligibility"
    ]
    assert [head for step, head in asked.reads if step == "search"] == [enough.head]


@pytest.mark.asyncio
async def test_a_namespace_without_a_mirrored_source_counts_every_asker(
    asked: _Questions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace with no mirrored source has no miss that depends on a mirror: were
    its unmarked misses left out, it would lose every question asked before the mark
    was written."""
    mixed, unmarked, short = _gap(1), _gap(2), _gap(3)
    asked.gaps = [mixed, unmarked, short]
    asked.passages = {g.head: [_passage("Deploys go out on Tuesdays.")] for g in asked.gaps}
    _counted(
        asked,
        monkeypatch,
        {mixed.head: _misses(2, 1), unmarked.head: _misses(0, 3), short.head: _misses(2, 0)},
    )
    row = await asked.tick()
    assert _codes(row) == ["draftable", "draftable", "gap_ineligible"]


@pytest.mark.asyncio
async def test_the_walk_no_longer_stops_for_a_mirrored_source(asked: _Questions) -> None:
    """A walk that stopped for a mirrored source would draft nothing for the namespace
    with the most documents; one that went on counting every asker there would count
    misses that depend on a mirror."""
    asked.gaps = [_gap(n) for n in (1, 2, 3)]
    asked.passages = {g.head: [_passage("Deploys go out on Tuesdays.")] for g in asked.gaps}
    asked.mirrored = True
    row = await asked.tick()
    assert _codes(row) == ["draftable"] * 3
    # Every question was read through to its search, each counted by marked askers.
    assert asked.steps() == ["eligibility", "definition", "draft", "stored", "search"]
    assert asked.marked_only == [True] * 3
    assert "mirrored_source" not in codes.QUESTION_TITLES
    # Without a mirrored source the walk counts as `knowledge.gaps.draft` does.
    asked.mirrored, asked.marked_only = False, []
    row = await asked.tick()
    assert (_codes(row), asked.marked_only) == (["draftable"] * 3, [False] * 3)


@pytest.mark.asyncio
async def test_a_mirror_read_that_fails_counts_marked_askers_only(
    asked: _Questions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registration that cannot be read may be a mirrored source: counted as none,
    the walk would count misses that depend on a mirror. A marked miss is safe to
    count in any namespace, so the walk goes on with those alone."""
    marked, unmarked = _gap(1), _gap(2)
    asked.gaps = [marked, unmarked]
    asked.passages = {g.head: [_passage("Deploys go out on Tuesdays.")] for g in asked.gaps}
    asked.mirrored = ConnectionError("no answer")
    _counted(asked, monkeypatch, {marked.head: _misses(3, 0), unmarked.head: _misses(0, 3)})
    row = await asked.tick()
    assert _codes(row) == ["draftable", "older_misses"]
    assert asked.failures == [("mirrored_source", "no answer")]
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "ok")


@pytest.mark.asyncio
async def test_a_check_that_cannot_be_read_is_not_met(asked: _Questions) -> None:
    """A consent or an eligibility rule that could not be read and counted as met
    would let the walk search for a question it may not keep."""
    gap = _gap(1)
    asked.gaps = [gap]
    asked.passages = {gap.head: [_passage("Deploys go out on Tuesdays.")]}
    unread = ConnectionError("no answer")
    asked.capture = unread
    row = await asked.tick()
    assert (_codes(row), asked.reads) == (["capture_off"], [])
    asked.capture = "query"
    # The eligibility check raises for a consent it cannot read: the question ends there.
    asked.ineligible = {gap.gap_id: unread}
    row = await asked.tick()
    assert (_codes(row), asked.steps()) == (["gap_ineligible"], ["eligibility"])
    asked.ineligible, asked.reads = {}, []
    # A namespace whose shared documents cannot be read has none: no search is made.
    asked.shared = unread
    row = await asked.tick()
    assert _codes(row) == ["no_evidence"] and "search" not in asked.steps()
    assert [what for what, _ in asked.failures] == ["prerequisite", "eligibility", "prerequisite"]


@pytest.mark.asyncio
async def test_a_namespace_without_a_shared_document_makes_no_search(asked: _Questions) -> None:
    """The entry `shared_documents` of the setup list is this read: every question a
    search would decide has no evidence, and none is embedded."""
    asked.gaps = [_gap(1), _gap(2)]
    asked.shared = False
    row = await asked.tick()
    assert _codes(row) == ["no_evidence", "no_evidence"]
    assert "search" not in asked.steps() and asked.cost_events == []


@pytest.mark.asyncio
async def test_no_walk_without_the_orgs_model_calls_or_the_curators_share(
    asked: _Questions,
) -> None:
    """The search embeds the question: made for an org that switched its model calls
    off, or past the curator's share of the cap, it would send and spend what the
    switch and the cap forbid."""
    gap = _gap(1)
    asked.gaps = [gap]
    asked.passages = {gap.head: [_passage("Deploys go out on Tuesdays.")]}
    for close in (lambda: switch_off(ORG), switch_stale, lambda: setattr(asked, "over_cap", True)):
        switch_off()
        asked.over_cap = False
        close()
        row = await asked.tick()
        assert "questions" not in row["metadata"] and asked.reads == []
        assert (row["status"], row["metadata"]["outcome"]) == ("completed", "ok")
        assert row["metadata"]["counts"] == COUNTS
    # What stops every question is said whatever the switch and the cap are.
    asked.capture = "off"
    row = await asked.tick()
    assert _codes(row) == ["capture_off"]
    asked.capture, asked.over_cap = "query", False
    switch_off()
    row = await asked.tick()
    assert _codes(row) == ["draftable"]
    # The search's spend is the namespace's, under the curator's operation.
    (event,) = asked.cost_events
    assert {k: v for k, v in event.items() if k != "started"} == {
        "org": ORG,
        "namespace": NS,
        "operation": "worker.curator",
        "agent": PASS_AGENT,
    }


# ---------------------------------------------------------------- a report as a question

# What the scripted model answers, and the passage it quotes.
ANSWERED = "Refunds are paid within thirty days of the request, to the card that was charged."
QUOTE = "Refunds are paid within thirty days of the request"
VALUE = "A refund is paid within thirty days of the request."
# The claim check itself: the `asked` fixture answers it from a set.
_CLAIMED = curator_questions.definition_drafts.already_claimed


class _Drafting:
    """What the draft step reads and writes after the walk, set by the test."""

    def __init__(self) -> None:
        self.answer = json.dumps(
            {"answer": "fact", "value": VALUE, "quotes": [{"passage": 1, "text": QUOTE}]}
        )
        # The user message of each call the model got.
        self.prompts: list[str] = []
        # The candidates the review queue holds, by id.
        self.queue: dict[str, dict[str, Any]] = {}
        # The drafted answers that waited for review before the pass.
        self.open_drafts = 0


@pytest.fixture
def drafting(asked: _Questions, monkeypatch: pytest.MonkeyPatch) -> _Drafting:
    """The draft step runs after the walk of `asked`: a deployment with a provider and
    a fleet that keeps drafts private, a scripted model, a citation check that finds
    every quote, a write path that would take every answer and a queue kept here."""
    d = _Drafting()
    step = curator_drafts

    async def yes(*_: Any, **__: Any) -> bool:
        return True

    async def open_drafts(org: str, namespace: str, kind: str, *, limit: int) -> int:
        assert kind == CURATOR_DRAFT_KIND
        return min(limit, d.open_drafts + len(d.queue))

    async def resolve_or_off(org: str, namespace: str) -> str:
        return "off"

    class Model:
        async def complete(self, system: str, user: str, **kw: Any) -> Any:
            d.prompts.append(user)
            return SimpleNamespace(text=d.answer)

    async def check_citations(org: str, namespace: str, citations: Any) -> Any:
        found = SimpleNamespace(
            verdict="found", recheck=f"0:20:{'a' * 64}", text_sha256="b" * 64, _doc_sha256="c" * 64
        )
        return SimpleNamespace(citations=[found for _ in citations])

    async def still_open(org: str, namespace: str, report_id: str) -> str:
        return report_questions.OPEN

    async def handle_memory_set(input: Any) -> MemorySetOutput:
        return MemorySetOutput(
            version=0, memory_key="k", conflict_verdict="clear", noop=True, dry_run=True
        )

    @asynccontextmanager
    async def holding(name: str, *, ttl_s: float, wait_s: float = 0.0) -> Any:
        yield True

    async def find_candidate(org: str, namespace: str, cid: str) -> Any:
        return d.queue.get(cid)

    async def persist(row: dict[str, Any], *, wait_s: float = 0.0) -> None:
        d.queue[row["candidate_id"]] = row

    async def no_rolling_copy(org: str, keys: Any) -> dict[Any, bool]:
        return dict.fromkeys(keys, False)  # every passage is an upload's

    monkeypatch.setattr(step.hit_documents, "rolling_rows", no_rolling_copy)
    monkeypatch.setattr(worker, "_memory_room", yes)
    monkeypatch.setattr(gates, "no_model_error", lambda: "")
    monkeypatch.setattr(curator_draft_review, "fleet_ready", yes)
    monkeypatch.setattr(gates.learnings, "open_drafts", open_drafts)
    monkeypatch.setattr(step.capture_consent, "resolve_or_off", resolve_or_off)
    monkeypatch.setattr(step.llm_client, "get_llm_client", Model)
    monkeypatch.setattr(step, "check_citations", check_citations)
    monkeypatch.setattr(report_questions, "still_open", still_open)
    monkeypatch.setattr(step, "handle_memory_set", handle_memory_set)
    monkeypatch.setattr(step.leases, "holding", holding)
    monkeypatch.setattr(step.learnings, "find_candidate", find_candidate)
    monkeypatch.setattr(step.definition_queue, "persist", persist)
    monkeypatch.setattr(step, "emit_worker_cost_event_for", lambda **kw: None)
    monkeypatch.setattr(step, "time", asked.world.clock)
    return d


@pytest.mark.asyncio
async def test_an_open_missing_report_is_a_question_before_the_gaps(asked: _Questions) -> None:
    """Fails when a gap is decided before a report, when the newer report comes first,
    when a report's source id is not `report:` and its id, or when a report costs the
    gaps more places than it takes."""
    older, newer, gap = _report(1), _report(2), _gap(1)
    asked.reports, asked.gaps = [older, newer], [gap]
    asked.passages = {
        text: [_passage(ANSWERED)] for text in (older.problem, newer.problem, gap.head)
    }
    row = await asked.tick()

    assert _codes(row) == ["draftable"] * 3
    assert list(_questions(row)["by_hash"]) == [
        curator_questions.report_question_hash(older.report_id),
        curator_questions.report_question_hash(newer.report_id),
        curator_questions.question_hash(gap.gap_id),
    ]
    searched = [text for step, text in asked.reads if step == "search"]
    assert searched == [older.problem, newer.problem, gap.head]
    # One read of the window, for at most ten, and the gaps get the places left.
    assert (asked.report_reads, asked.gap_limits) == ([(WINDOW, 10)], [18])
    assert asked.walked is not None
    first, second, third = (question for question, _ in asked.walked.draftable)
    assert (first.source_id, second.source_id) == ("report:rep-0001", "report:rep-0002")
    assert (first.report_id, first.gap, first.text) == (older.report_id, None, older.problem)
    assert first.key == curator_questions.report_draft_key(older.report_id)
    assert (third.source_id, third.report_id, third.gap) == (gap.gap_id, "", gap)
    # A report has no asker to count: its reads are its claim, its key and the search.
    assert [step for step, _ in asked.reads[:3]] == ["draft", "stored", "search"]
    assert asked.reads[0] == ("draft", "report:rep-0001")

    # With no open report the gaps keep every place.
    asked.reports, asked.gap_limits = [], []
    await asked.tick()
    assert asked.gap_limits == [codes.QUESTIONS_A_PASS] == [20]


@pytest.mark.asyncio
async def test_a_report_is_a_question_with_gap_recording_off(
    asked: _Questions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the walk returns before it reads a report in a namespace with no gap
    build, or stops a report for gap recording or query capture being off: a report is
    filed on purpose, and needs neither."""
    report = _report(1)
    asked.reports, asked.built_s = [report], 0
    asked.passages = {report.problem: [_passage(ANSWERED)]}
    monkeypatch.setattr(settings, "knowledge_gaps_enabled", False)
    asked.capture = "off"
    row = await asked.tick()
    assert _codes(row) == ["draftable"]
    assert asked.steps() == ["draft", "stored", "search"]

    # With gaps in the build they are stopped as ever, after the report, and unread.
    asked.gaps, asked.built_s, asked.reads = [_gap(1), _gap(2)], NOW - 3600, []
    row = await asked.tick()
    assert _codes(row) == ["draftable", "gaps_off", "gaps_off"]
    assert _questions(row)["counts"] == {"draftable": 1, "gaps_off": 2}
    assert asked.steps() == ["draft", "stored", "search"]
    # A namespace with a mirrored source walks its reports too: its passages are its own.
    asked.mirrored = True
    row = await asked.tick()
    assert _codes(row)[0] == "draftable"


# What stops a report question, with how the pass row counts it: None for a pass that
# decided no question at all.
_STOPS: dict[str, tuple[Any, list[str] | None]] = {
    "nothing": (lambda q, d: None, ["drafted"]),
    "the model switch": (lambda q, d: switch_off(ORG), None),
    "the cap share": (lambda q, d: setattr(q, "over_cap", True), None),
    "the open-draft cap": (
        lambda q, d: setattr(d, "open_drafts", codes.DRAFT_OPEN_MAX),
        ["draft_cap"],
    ),
    "the time bound": (
        lambda q, d: setattr(
            q, "before", lambda source: q.world.clock.advance(codes.DRAFT_START_SECONDS)
        ),
        ["time_bound"],
    ),
    "no shared document": (lambda q, d: setattr(q, "shared", False), ["no_evidence"]),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", list(_STOPS))
async def test_each_draft_stop_stops_a_report_question(
    asked: _Questions, drafting: _Drafting, stop: str
) -> None:
    """Fails when a report is searched for or drafted past a stop that holds for a gap:
    the org's model switch, the curator's share of the cap, the cap on open drafts,
    the pass's time bound or a namespace with no shared document. With no stop the
    report is drafted, so each case is a stop and not a broken fixture."""
    report = _report(1)
    asked.reports = [report]
    asked.passages = {report.problem: [_hit(ANSWERED)]}
    arrange, expected = _STOPS[stop]
    arrange(asked, drafting)
    row = await asked.tick()

    if expected is None:
        assert "questions" not in row["metadata"] and asked.reads == []
    else:
        assert _codes(row) == expected
    drafted = expected == ["drafted"]
    assert len(drafting.prompts) == len(drafting.queue) == int(drafted)
    if stop == "no shared document":
        assert "search" not in asked.steps()
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "ok")


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_report_with_a_target_or_awaiting_evidence_is_no_question(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a report about an item, a report of another kind, or one that waits
    for evidence, is resolved or is dismissed is read as a question, at the walk's read
    or at the draft step's second read; the statement runs on clickhouse-local."""
    filed = {
        "open": ("missing", "open", ""),
        "taken": ("missing", "taken", ""),
        "targeted": ("missing", "open", "memory"),
        "incorrect": ("incorrect", "open", "memory"),
        "outdated": ("outdated", "taken", "document"),
        "evidence": ("missing", "needs_evidence", ""),
        "resolved": ("missing", "resolved", ""),
        "dismissed": ("missing", "dismissed", ""),
    }
    values = ", ".join(
        f"('o', 'ns', '{name}', 1, '{kind}', '{state}', '{target}', 'the words of {name}', "
        f"toDateTime64('2030-01-01 00:00:00', 3) + {n})"
        for n, (name, (kind, state, target)) in enumerate(filed.items())
    )
    run_local(
        [
            ddl("knowledge_reports"),
            "INSERT INTO loom.knowledge_reports (org, namespace, report_id, version, kind, "
            f"state, target_kind, problem, created_at) VALUES {values}",
        ],
        "SELECT 1",
        path=tmp_path,
    )

    class _Local:
        async def query_all(self, sql: str, params: Any = None) -> list[Any]:
            return run_local([], sql, params, path=tmp_path)

        async def query_one(self, sql: str, params: Any = None) -> Any:
            rows = run_local([], sql, params, path=tmp_path)
            return rows[0] if rows else None

    monkeypatch.setattr(reports_store, "_default_client", _Local)
    questions = await report_questions.open_missing_questions("o", "ns", WINDOW, 10)
    assert [(q.report_id, q.problem) for q in questions] == [
        ("open", "the words of open"),
        ("taken", "the words of taken"),
    ]
    again = {name: await report_questions.still_open("o", "ns", name) for name in filed}
    assert again == {name: "open" if name in ("open", "taken") else "closed" for name in filed}
    assert await report_questions.still_open("o", "ns", "never-filed") == "gone"
    # Another namespace's report is not this one's.
    assert await report_questions.still_open("o", "other", "open") == "gone"


@pytest.mark.asyncio
@pytest.mark.parametrize("claim", ["an open draft", "a decided draft", "a fact", "a deleted fact"])
async def test_a_report_already_drafted_is_not_drafted_again(
    asked: _Questions, monkeypatch: pytest.MonkeyPatch, claim: str
) -> None:
    """Fails when a report with a draft waiting, a draft a reviewer decided, or a fact
    under its draft key, deleted or not, is searched for again: a rejected answer would
    come back at the next pass, and an accepted one would be drafted twice."""
    report = _report(1)
    asked.reports = [report]
    asked.passages = {report.problem: [_passage(ANSWERED)]}
    source = codes.report_source(report.report_id)
    drafted = curator_questions.definition_drafts.candidate_id(ORG, NS, "curator_draft", source)

    async def find_candidate(org: str, namespace: str, cid: str) -> Any:
        asked.reads.append(("draft", cid))
        status = {"an open draft": "pending", "a decided draft": "rejected"}.get(claim)
        return {"status": status} if status and cid == drafted else None

    # The claim is read by the candidate's id, in any status.
    monkeypatch.setattr(curator_questions.definition_drafts, "already_claimed", _CLAIMED)
    monkeypatch.setattr(
        curator_questions.definition_drafts.learnings, "find_candidate", find_candidate
    )
    if "fact" in claim:
        # The fixture's read asks for a deleted fact too, and answers both alike.
        asked.stored = {curator_questions.report_draft_key(report.report_id)}
    row = await asked.tick()
    assert _codes(row) == ["already_drafted"]
    assert asked.steps() == (["draft", "stored"] if "fact" in claim else ["draft"])
    assert asked.reads[0] == ("draft", drafted)


@pytest.mark.asyncio
async def test_unanswerable_reports_leave_the_gaps_their_places(asked: _Questions) -> None:
    """Fails when fewer than ten gaps are walked in a namespace with more open reports
    than a pass reads: reports no document answers would starve the repeated questions."""
    asked.reports = [_report(n) for n in range(1, 16)]
    asked.gaps = [_gap(n) for n in range(1, 21)]
    asked.passages = {gap.head: [_passage(ANSWERED)] for gap in asked.gaps}
    row = await asked.tick()

    decided = _codes(row)
    assert len(decided) == codes.QUESTIONS_A_PASS == 20
    assert decided[:10] == ["no_evidence"] * 10 and decided[10:] == ["draftable"] * 10
    assert (asked.report_reads, asked.gap_limits) == ([(WINDOW, 10)], [10])
    assert codes.REPORT_QUESTIONS_A_PASS == 10
    walked = [head for step, head in asked.reads if step == "search"]
    assert walked[10:] == [gap.head for gap in asked.gaps[:10]]
    assert len(run._dumps(row["metadata"])) < codes.PASS_METADATA_MAX


@pytest.mark.asyncio
async def test_reports_and_gaps_share_the_pass_s_model_calls(
    asked: _Questions, drafting: _Drafting
) -> None:
    """Fails when the reports have calls of their own beside the gaps': a pass would
    then send and spend more than `DRAFT_CALLS_A_PASS` calls."""
    asked.reports = [_report(n) for n in range(1, 7)]
    asked.gaps = [_gap(1), _gap(2)]
    asked.passages = {
        text: [_hit(ANSWERED)]
        for text in [*(r.problem for r in asked.reports), *(g.head for g in asked.gaps)]
    }
    row = await asked.tick()

    assert len(drafting.prompts) == codes.DRAFT_CALLS_A_PASS == 5
    assert _codes(row) == ["drafted"] * 5 + ["draftable"] * 3
    assert row["metadata"]["llm_calls"] == 5
    # The five oldest reports were drafted: one candidate each, named by its report.
    assert sorted(c["source_resource_id"] for c in drafting.queue.values()) == [
        f"report:rep-{n:04d}" for n in range(1, 6)
    ]


@pytest.mark.asyncio
async def test_a_sensitive_report_is_sent_nowhere(asked: _Questions, drafting: _Drafting) -> None:
    """Fails when a report whose text reads as `high` reaches the embedder or the
    model, at the start of the text or past the cut: the screen reads the whole text
    before anything is cut or sent."""
    secret = "the deploy password=hunter2xyzzy42"
    early = _report(1, f"{secret} is in the wiki, where should it live")
    late = _report(2, "where is the runbook " * 40 + secret)
    clean = _report(3)
    assert late.problem.index(secret) > codes.REPORT_QUESTION_CHARS
    asked.reports = [early, late, clean]
    asked.passages = {clean.problem: [_hit(ANSWERED)]}
    row = await asked.tick()

    assert _codes(row) == ["sensitive_report", "sensitive_report", "drafted"]
    assert _questions(row)["counts"] == {"draftable": 0, "sensitive_report": 2, "drafted": 1}
    # Neither was read for a claim, searched for or shown to the model.
    assert [key for _, key in asked.reads] == [
        "report:rep-0003",
        curator_questions.report_draft_key(clean.report_id),
        clean.problem,
    ]
    assert len(asked.cost_events) == 1
    (prompt,) = drafting.prompts
    assert "hunter2" not in prompt and "runbook" not in prompt
    assert "hunter2" not in json.dumps(row["metadata"])
    served = curator_status._last_pass(
        {**row, "started_at": run.UNIX_EPOCH, "metadata": run._dumps(row["metadata"])}
    ).model_dump()["questions"]
    assert {
        "code": "sensitive_report",
        "title": "The report's text reads as sensitive",
        "count": 2,
    } in served


@pytest.mark.asyncio
async def test_a_long_report_is_cut_inside_the_fence(
    asked: _Questions, drafting: _Drafting
) -> None:
    """Fails when more than 600 characters of a report reach the search or the model,
    or when any of them stands outside the question's fence in the prompt."""
    problem = " ".join(f"zq{n:04d}" for n in range(300))[:2000]
    assert len(problem) == 2000
    cut = problem[: codes.REPORT_QUESTION_CHARS]
    assert len(cut) == 600
    asked.reports = [_report(1, problem)]
    asked.passages = {cut: [_hit(ANSWERED)]}
    row = await asked.tick()

    assert _codes(row) == ["drafted"]
    assert [text for step, text in asked.reads if step == "search"] == [cut]
    (prompt,) = drafting.prompts
    fenced = re.findall(r"<<memory (\S+) (\w+)>>\n(.*?)\n<</memory \2>>", prompt, flags=re.S)
    assert [(label, body) for label, _, body in fenced if label == "question"] == [
        ("question", cut)
    ]
    # The word the cut ends in is the last the prompt holds, and none is outside a fence.
    assert problem[600:620].split()[1] not in prompt
    outside = re.sub(r"<<memory \S+ (\w+)>>\n.*?\n<</memory \1>>", "", prompt, flags=re.S)
    assert "zq" not in outside and "zq" not in json.dumps(row["metadata"])


@pytest.mark.asyncio
async def test_findings_mode_reads_no_report_text(asked: _Questions) -> None:
    """Fails when a pass outside `assist` reads the reports: a namespace that chose
    `findings` consented to no report text reaching a model's side of the pass."""
    asked.reports = [_report(1)]
    asked.world.modes = {NS: "findings"}
    row = await asked.tick()
    assert asked.report_reads == [] and "questions" not in row["metadata"]
    asked.world.modes = {NS: "assist"}
    await asked.tick()
    assert asked.report_reads == [(WINDOW, 10)]


@pytest.mark.asyncio
async def test_a_failed_report_read_leaves_the_gap_questions(asked: _Questions) -> None:
    """Fails when a report read that raises loses the walk: the gaps the pass could
    decide would wait for the reports' table."""
    gap = _gap(1)
    asked.reports = ConnectionError("no answer")
    asked.gaps = [gap]
    asked.passages = {gap.head: [_passage(ANSWERED)]}
    row = await asked.tick()
    assert _codes(row) == ["draftable"]
    assert asked.failures == [("reports", "no answer")]
    # No report was read, so the gaps keep every place.
    assert asked.gap_limits == [20]
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "ok")


# ---------------------------------------------------------------- the draft key


def test_the_draft_key_is_keyed_and_stable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A gap's id is a hash of its question: a key that held it, or an unkeyed hash of
    it, would let any reader of a key test a guessed question against it."""
    first, second = _gap(1).gap_id, _gap(2).gap_id
    key = curator_questions.draft_key(first)
    assert re.fullmatch(r"curator/gap/[0-9a-f]{12}", key)
    assert key == curator_questions.draft_key(first)
    assert key != curator_questions.draft_key(second)
    digits = key.removeprefix("curator/gap/")
    assert digits not in first and first[:12] != digits
    assert digits != hashlib.sha256(first.encode()).hexdigest()[:12]
    # The pass row's hash of the question is keyed under another label: it is no key.
    row_hash = curator_questions.question_hash(first)
    assert re.fullmatch(r"[0-9a-f]{12}", row_hash) and row_hash != digits
    assert row_hash not in first
    # A report's key and hash are keyed under labels of their own: a report and a gap
    # with one id share neither.
    report_key = curator_questions.report_draft_key(first)
    assert re.fullmatch(r"curator/report/[0-9a-f]{12}", report_key)
    assert report_key.removeprefix("curator/report/") not in (digits, row_hash)
    report_hash = curator_questions.report_question_hash(first)
    assert re.fullmatch(r"[0-9a-f]{12}", report_hash)
    assert report_hash not in (digits, row_hash, report_key.removeprefix("curator/report/"))
    # A gap's id never reads as a report's source id, and a report's reads back.
    assert codes.report_of(first) == "" and codes.report_of(codes.report_source("r-1")) == "r-1"
    # Both follow the deployment's secret.
    monkeypatch.setattr(settings, "jwt_secret", settings.jwt_secret + "-another")
    assert curator_questions.draft_key(first) != key
    assert curator_questions.question_hash(first) != row_hash
    assert curator_questions.report_draft_key(first) != report_key


# ---------------------------------------------------------------- the pass row


@pytest.mark.asyncio
async def test_no_question_text_reaches_the_pass_row(asked: _Questions) -> None:
    """Every viewer of the namespace reads the row, and it outlives the questions: a
    head, a sample, a passage, a gap's id or a draft key in it would show a question to
    people `knowledge.gaps.list` refuses, and keep it after its erasure."""
    asked.gaps = [_gap(n, f"SAMPLE-MARK-{n} shipping") for n in range(1, 31)]
    asked.passages = {g.head: [_passage(f"PASSAGE-MARK on {g.head}")] for g in asked.gaps}
    # The longest code, twenty times.
    longest = max(codes.QUESTION_TITLES, key=len)
    assert longest == "definition_draft_exists"
    asked.claims = {("knowledge_gap", g.gap_id) for g in asked.gaps}
    row = await asked.tick()
    stored = _questions(row)
    assert len(stored["by_hash"]) == codes.QUESTIONS_A_PASS == 20
    assert stored["counts"] == {"draftable": 0, longest: 20}
    assert set(stored) == {"counts", "by_hash"}
    assert list(stored["by_hash"]) == [
        curator_questions.question_hash(g.gap_id) for g in asked.gaps[:20]
    ]
    assert all(re.fullmatch(r"[0-9a-f]{12}", prefix) for prefix in stored["by_hash"])
    text = json.dumps(row["metadata"])
    assert "MARK" not in text and "curator/gap" not in text
    for gap in asked.gaps:
        assert gap.gap_id not in text
        assert curator_questions.draft_key(gap.gap_id).removeprefix("curator/gap/") not in text
    # Each code a question ends under adds a count, so the largest the walk stores is a
    # mix: one question under each of some codes, and the longest code for the rest.
    # A code alone adds a count of its length and shortens one entry of `by_hash` by
    # what it lacks of the longest, so the largest mix of each size takes the longest
    # codes. The draft step keeps a material hash beside each question it decided.
    alone = sorted(
        (c for c in codes.QUESTION_TITLES if c not in (longest, *_ENDS_THE_WALK)),
        key=len,
        reverse=True,
    )
    mixes = [
        curator_questions.Walk(
            decided=[
                (f"{n:012x}", code)
                for n, code in enumerate(
                    [*alone[:size], *[longest] * (codes.QUESTIONS_A_PASS - size)]
                )
            ],
            shown={f"{n:012x}": "f" * 12 for n in range(codes.QUESTIONS_A_PASS)},
        ).metadata()
        for size in range(min(len(alone), codes.QUESTIONS_A_PASS) + 1)
    ]
    mixed = max(mixes, key=lambda questions: len(run._dumps(questions)))
    assert len(mixed["questions"]["counts"]) > 2
    assert 2200 > len(run._dumps(mixed)) > len(run._dumps({"questions": stored}))
    # With the largest model step beside it, the row stays under its bound.
    opinion = {
        "memory_id": "00000000-0000-0000-0000-000000000001",
        "hash_prefix": "0" * 16,
        "verdict": max(prompts.VERDICT_TITLES, key=len),
        "reason": max(prompts.REASON_TITLES, key=len),
        "guide_revision": 2**31,
    }
    largest = {
        **row["metadata"],
        **mixed,
        "unavailable": dict.fromkeys(codes.SECTIONS, "no_usage_labels"),
        "opinions": [opinion] * codes.OPINIONS_A_PASS,
    }
    assert len(run._dumps(largest)) < codes.PASS_METADATA_MAX


@pytest.mark.asyncio
async def test_a_namespace_with_no_gap_counts_zero_and_a_findings_pass_does_not_walk(
    asked: _Questions,
) -> None:
    """`draftable: 0` says the pass looked and found none; a row without the key says
    it did not look. Read alike, a namespace nobody asks in would wait for a draft."""
    row = await asked.tick()
    assert _questions(row) == {"counts": {"draftable": 0}, "by_hash": {}}
    asked.gaps = [_gap(1)]
    asked.world.modes = {NS: "findings"}
    row = await asked.tick()
    assert set(row["metadata"]) == {
        "mode",
        "outcome",
        "counts",
        "unavailable",
        "duration_ms",
        "findings_stored",
    }
    assert asked.reads == []


@pytest.mark.asyncio
async def test_the_time_bound_and_a_changed_mode_end_the_walk(asked: _Questions) -> None:
    """A walk that went on past the pass's time bound would outlive its lease, and one
    that went on after the mode was turned off would read a namespace that withdrew."""
    asked.gaps = [_gap(n) for n in (1, 2, 3)]
    asked.passages = {g.head: [_passage("Deploys go out on Tuesdays.")] for g in asked.gaps}
    second = asked.gaps[1].gap_id
    asked.before = lambda gap: gap == second and asked.world.clock.advance(codes.PASS_SECONDS)
    row = await asked.tick()
    assert (_codes(row), row["metadata"]["outcome"]) == (["draftable"] * 2, "time_bound")
    assert row["status"] == "completed" and row["metadata"]["counts"] == COUNTS

    asked.before = lambda gap: gap == second and asked.world.modes.update({NS: "findings"})
    row = await asked.tick()
    assert (_codes(row), row["metadata"]["outcome"]) == (["draftable"] * 2, "mode_changed")


@pytest.mark.asyncio
async def test_a_walk_that_fails_keeps_the_pass_and_counts_no_question(
    asked: _Questions,
) -> None:
    """The counts and the opinions are done when the walk starts: a search that raised
    and failed the pass would lose them, and a question counted before the failure
    would read as the whole walk."""
    asked.gaps = [_gap(1), _gap(2)]
    asked.passages = {
        asked.gaps[0].head: [_passage("Deploys go out on Tuesdays.")],
        asked.gaps[1].head: RuntimeError("the embedder is down"),
    }
    row = await asked.tick()
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "ok")
    assert row["metadata"]["counts"] == COUNTS and "questions" not in row["metadata"]
    assert asked.failures == [("questions", "the embedder is down")]
    # The failed search's spend, if any, is still recorded.
    assert len(asked.cost_events) == 2


@pytest.mark.asyncio
async def test_an_erasure_during_the_pass_stores_no_question(asked: _Questions) -> None:
    """A question's hash kept after an erasure that reached the namespace during the
    pass would name a question the erasure deleted."""
    asked.gaps = [_gap(1)]
    asked.passages = {asked.gaps[0].head: [_passage("Deploys go out on Tuesdays.")]}
    asked.world.erasing = {NS}
    row = await asked.tick()
    assert row["metadata"]["outcome"] == "erasure" and "questions" not in row["metadata"]


# ---------------------------------------------------------------- what the status serves


def test_status_serves_the_counts_with_their_titles() -> None:
    """A surface prints the title it is sent: a count without one, or under a code the
    walk does not answer, would be printed as a bare word nobody can act on."""
    walked = curator_questions.Walk(
        decided=[("a" * 12, "no_evidence"), ("b" * 12, "draftable"), ("c" * 12, "no_evidence")]
    )
    row = {
        "run_id": "cur-1800000000",
        "started_at": run.UNIX_EPOCH,
        "status": "completed",
        "metadata": run._dumps({"mode": "assist", "outcome": "ok", **walked.metadata()}),
    }
    served = curator_status._last_pass(row).model_dump()["questions"]
    assert served == [
        {"code": "draftable", "title": "A shared document could answer it", "count": 1},
        {"code": "no_evidence", "title": "No shared document answers it", "count": 2},
    ]
    # A row without the walk, one from a build before it, and counts of another shape.
    for metadata in (
        {"mode": "findings"},
        {"questions": "none"},
        {"questions": {"counts": {"draftable": True, "later_code": 3, "erasure": "2"}}},
    ):
        row["metadata"] = run._dumps(metadata)
        assert curator_status._last_pass(row).questions == []
    # Every code the walk answers has its words, each its own.
    answered = {v for k, v in vars(codes).items() if k.startswith("QUESTION_") and type(v) is str}
    assert answered == set(codes.QUESTION_TITLES)
    assert len(set(codes.QUESTION_TITLES.values())) == len(codes.QUESTION_TITLES)
    assert (gap_drafts.INELIGIBLE, gap_drafts.ERASURE) == ("gap_ineligible", "erasure")
    assert gap_drafts.OLDER_MISSES == codes.QUESTION_OLDER_MISSES == "older_misses"
