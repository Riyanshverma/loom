"""curator.status: the proposal queue in counts, the facts that need a second look, the
startup budget the guide and the pinned facts spend, and the facts to pin or unpin.

The handler is driven over a store that answers from lists, then its statements are run
on clickhouse-local against the real tables: a rule that lives in SQL (which rows count
as pending, filed or decided, which harm reports remain, which runs failed, which days
a fact was served on, which labels fall inside the window) is checked where it lives.
Every answer also says whether the scheduled pass runs in the namespace: the state, the
time the next pass is due and the newest pass, from the mode, the deployment's switch,
the fleet, the newest pass row and the clock the test sets. It lists what the curator
needs there, each read through the function the worker reads it by, and the `budget`
section gives the curator's share of the namespace's daily cost cap. The newest pass
also says how many repeated questions it gave each code.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import re
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args

import pytest
from pydantic import ValidationError

from server.auth.directory import ClassificationUnavailable
from server.core.errors import BackendUnavailableError
from server.core.hashing import served_content_sha256
from server.identity.api.models_namespace_guide import NamespaceGuideGetOutput
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.api.models_citations import CitationAnswer
from server.knowledge.app import gap_drafts, gaps
from server.knowledge.app.citation_passage import Passage
from server.knowledge.app.corrections import CorrectionLink
from server.knowledge.app.document_state import HeadState
from server.knowledge.app.report_counts import OpenReportCounts, ReportedTarget, ReportedTargets
from server.knowledge.domain.citations import EXCERPT_BREAK, joined_passages
from server.memory.api.models_curator import (
    CuratorFinding,
    CuratorStatusInput,
    CuratorStatusOutput,
)
from server.memory.api.models_stewardship import StewardshipListInput
from server.memory.app import (
    curator_citing,
    curator_draft_status,
    curator_drafts,
    curator_opinions,
    curator_questions,
    curator_status,
    finding_evidence,
    receipt_reads,
    stewardship,
)
from server.memory.app import curator_gates as gates
from server.memory.app.stewardship import Attention
from server.memory.domain import context_layout
from server.memory.domain import curator as codes
from server.memory.domain import reminders as reminder_rules
from server.memory.domain.definitions import CURATOR_DRAFT_KIND
from server.memory.store import curator as store
from server.memory.store import learnings, reads
from server.memory.store import receipt_reads as receipt_store
from server.memory.workers import curator as worker
from server.observability import budget, degradations
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.tasks.app import reminders as reminder_tasks
from server.tasks.app import run
from server.tasks.app.reminders import LastReminder
from server.tasks.domain.session_runs import (
    PASS_AGENT,
    PASS_VERSION_BASE,
    pass_run_id,
    request_run_id,
)
from server.workers import registry
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl, view
from tests.unit.clock_fake import ManualClock
from tests.unit.switch_state import switch_off, switch_stale
from tests.unit.test_stewardship_assign import NS as WORLD_NS
from tests.unit.test_stewardship_assign import ORG as WORLD_ORG
from tests.unit.test_stewardship_assign import _World
from tests.unit.test_stewardship_assign import world as world  # the stewardship table
from tests.unit.test_stewardship_attention import _three_items
from tests.unit.test_task_inbox import ORG as TASK_ORG
from tests.unit.test_task_inbox import fake as fake  # the task tables
from tests.unit.test_task_reminder_post import INBOX as DESK_INBOX
from tests.unit.test_task_reminder_post import NS as DESK_NS
from tests.unit.test_task_reminder_post import Desk
from tests.unit.test_task_reminder_post import desk as desk  # the reminder's post and cancel

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "o", "ns"
# The clock of the state tests, and the cadence they run under.
NOW = 1_800_000_000
DAY = 86_400
# What every answer holds besides its sections.
RUNNING = (
    "mode",
    "state",
    "next_due_at",
    "last_pass",
    "setup",
    "mirrored_source",
    "mirrored_source_note",
)
# A guide as the namespace's registry serves it.
GUIDE = NamespaceGuideGetOutput(found=True, revision=1, content="What the team keeps.")
# What `last_pass` says of the model work and the repeated questions of a pass that
# made no call, decided no question and took up no reported fact: every pass outside
# `assist` mode, and a row whose metadata does not say.
NO_MODEL_WORK = {
    "model": "not_called",
    "llm_calls": 0,
    "spend_usd": 0.0,
    "questions": [],
    "corrections": [],
}


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _sha(n: int) -> str:
    return f"{n:064x}"


def _row(n: int, key: str, status: str = "active", sha: str | None = None) -> dict[str, Any]:
    """A memory row: what the store's by-key and tag reads return of it, the status the
    status read answers and those reads filter on, and the hash its live revision is
    cited with."""
    return {
        "id": _id(n),
        "memory_key": key,
        "sha": _sha(n) if sha is None else sha,
        "status": status,
    }


def _revision(row: dict[str, Any]) -> dict[str, Any]:
    """The live revision of a row as `live_revisions` answers: its id, the identity that
    holds its key, and the hash a read serves for it."""
    return {
        "memory_id": row["id"],
        "memory_key": row["memory_key"],
        "agent": "writer",
        "user_id": row.get("user_id", "-"),
        "session_id": "-",
        "content_sha256": row["sha"],
    }


def _reported(
    key: str,
    reports: int = 1,
    ref: str = "r-1",
    *,
    user: str = "-",
    held: bool | None = None,
    mirrored: bool = False,
) -> ReportedTarget:
    """A reported target as the knowledge plane answers it: the memory row `user` holds
    at `key` under the agent `writer`; with `held` given, the namespace's own document
    at `key` and whether the namespace holds it; with `mirrored`, a mirrored copy,
    which is answered without its address."""
    if mirrored:
        return ReportedTarget("document", "", "", "", "", reports, ref, True)
    if held is not None:
        return ReportedTarget("document", key, "", "", "", reports, ref, False, held)
    return ReportedTarget("memory", key, "writer", user, "-", reports, ref, False)


def _snapshot(cap: float = 0.0, spent: float = 0.0, own: float = 0.0) -> budget.BudgetSnapshot:
    """The namespace's cap and its spend of the last 24 hours, `own` of it the curator's."""
    return budget.BudgetSnapshot(
        cap=cap,
        cap_source="namespace" if cap else "uncapped",
        user_cap=0.0,
        user_cap_source="uncapped",
        spent=spent,
        own=own,
    )


def _gates(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fleet: bool = True,
    restricted: bool | Exception = False,
    no_model: str = "",
    over_cap: bool = False,
    guide: NamespaceGuideGetOutput | None = None,
    spend: budget.BudgetSnapshot | Exception | None = None,
    gaps: bool = True,
    capture: str | Exception = "query",
    shared: bool | Exception = True,
    mirrored: bool | Exception = False,
    open_drafts: int | Exception = 0,
) -> list[dict[str, Any]]:
    """Answer the reads behind the prerequisites and the budget, so no test reaches a
    server: `fleet` as whether every replica has the mode's migration, `restricted` as
    the namespace's classification or what its read raises, `no_model` as why the
    deployment has no model provider, `over_cap` as whether the curator's share is
    spent, `guide` as the namespace's, `spend` as the budget read's answer or what it
    raises, `gaps` as the deployment's knowledge-gap switch, `capture` as the
    namespace's capture level, `shared` as whether it holds a shared document and
    `mirrored` as whether it mirrors a document source and `open_drafts` as the drafted
    answers that wait for review in it, each of the last four also as what its read
    raises. The org's model calls are on. Returns the arguments of each
    budget read."""
    asked: list[dict[str, Any]] = []

    def answering(answer: Any) -> Any:
        async def read(org: str, ns: str) -> Any:
            if isinstance(answer, Exception):
                raise answer
            return answer

        return read

    async def fleet_at(ch: Any, migration: int) -> bool:
        assert migration == codes.CURATOR_MODE_MIGRATION
        return fleet

    async def is_restricted(org: str, ns: str) -> bool:
        if isinstance(restricted, Exception):
            raise restricted
        return restricted

    async def namespace_over_cap(org: str, ns: str, **kw: Any) -> bool:
        assert kw == {
            "operation": "worker.curator",
            "share": float(settings.curator_cap_share),
            "fail_open": False,
        }
        return over_cap

    async def current_guide(org: str, ns: str) -> NamespaceGuideGetOutput:
        return guide or NamespaceGuideGetOutput(found=False)

    async def budget_snapshot(org: str, ns: str, **kw: Any) -> budget.BudgetSnapshot:
        asked.append({"org": org, "namespace": ns, **kw})
        if isinstance(spend, Exception):
            raise spend
        return spend or _snapshot()

    monkeypatch.setattr(gates, "get_client", lambda: None)
    monkeypatch.setattr(gates, "fleet_at", fleet_at)
    monkeypatch.setattr(gates.namespace_classification, "is_restricted", is_restricted)
    monkeypatch.setattr(gates, "no_model_error", lambda: no_model)
    monkeypatch.setattr(gates, "namespace_over_cap", namespace_over_cap)
    monkeypatch.setattr(gates, "current_guide", current_guide)
    monkeypatch.setattr(settings, "knowledge_gaps_enabled", gaps)
    monkeypatch.setattr(gates.capture_consent, "level_uncached", answering(capture))
    monkeypatch.setattr(gates.document_reads, "has_shared_document", answering(shared))
    monkeypatch.setattr(gates.source_access, "has_active_mirrored_sources", answering(mirrored))

    async def waiting_drafts(org: str, ns: str, kind: str, *, limit: int) -> int:
        # One more than the cap: the read stops where the answer is known.
        assert kind == CURATOR_DRAFT_KIND
        assert limit == codes.DRAFT_OPEN_MAX + 1 == 21
        if isinstance(open_drafts, Exception):
            raise open_drafts
        return min(open_drafts, limit)

    monkeypatch.setattr(gates.learnings, "open_drafts", waiting_drafts)
    monkeypatch.setattr(curator_status, "budget_snapshot", budget_snapshot)
    switch_off()
    return asked


def _stewardship_reads(
    monkeypatch: pytest.MonkeyPatch,
    *,
    attention: Attention | Exception | None = None,
    inbox: str | Exception = "",
    owned: bool | Exception = True,
    last: LastReminder | Exception | None = None,
) -> list[str]:
    """Answer the reads of the `stewardship` section: what the namespace's items derive
    to (none by default), the inbox its registry row names, whether it still owns that
    inbox and the newest reminder posted there. An exception is raised by its read.
    Returns the reads made, in order."""
    made: list[str] = []

    def answer(name: str, value: Any) -> Any:
        made.append(name)
        if isinstance(value, Exception):
            raise value
        return value

    async def derive(org: str, ns: str, now: datetime) -> Attention:
        assert (org, ns, now.tzinfo) == (ORG, NS, None)
        derived: Attention = answer("attention", attention or Attention())
        return derived

    async def reminder_inbox(org: str, ns: str) -> str:
        assert (org, ns) == (ORG, NS)
        return str(answer("inbox", inbox))

    async def inbox_owned_by(org: str, ns: str, name: str) -> bool:
        assert (org, ns, name) == (ORG, NS, inbox)
        return bool(answer("owned", owned))

    async def last_reminder(org: str, ns: str, name: str) -> LastReminder | None:
        assert (org, ns, name) == (ORG, NS, inbox)
        newest: LastReminder | None = answer("last", last)
        return newest

    monkeypatch.setattr(curator_status.stewardship, "attention", derive)
    monkeypatch.setattr(curator_status.reminder_store, "reminder_inbox", reminder_inbox)
    monkeypatch.setattr(curator_status, "inbox_owned_by", inbox_owned_by)
    monkeypatch.setattr(curator_status.reminder_tasks, "last_reminder", last_reminder)
    return made


# The read of the questions the gaps list still shows, which `_draft_reads` replaces.
_KEPT_QUESTIONS = gap_drafts.kept_questions


# A token of the quote check: a place, a length and a hash.
def _token(start: int, length: int) -> str:
    return f"{start}:{length}:{'c' * 64}"


def _draft(
    n: int, *, gap: str = "", tokens: tuple[str, ...] = (), value: str = "An answer."
) -> dict:
    """A drafted answer as the review queue stores it: candidate `n`, the answer to
    the question of `gap`, resting on the quotes `tokens` name in revision 3 of a
    document."""
    pointer = {
        "kind": "document",
        "key": f"kb://doc-{n}.md",
        "version": 3,
        "sha256": "d" * 64,
        "recheck": list(tokens),
        "run_id": pass_run_id(NOW - 60),
    }
    return {
        "candidate_id": _id(n),
        "memory_key": f"curator/gap/{n:012x}",
        "proposed_value": json.dumps(value),
        "source_resource_id": gap or f"gap-{n}",
        "evidence": json.dumps(pointer),
    }


def _found(
    passage: str, start: int, end: int, *, actor: str = "human:dana", revision: int = 3
) -> Passage:
    """A `found` answer of the quote check with the text around its quote, read from
    the row of `revision` that `actor` wrote."""
    answer = CitationAnswer(verdict="found", recheck=_token(0, end - start), text_sha256="d" * 64)
    answer._doc_revision = revision
    answer._doc_actor, answer._doc_source_class = actor, "human"
    answer._doc_ingested_at = datetime.fromtimestamp(NOW - DAY, UTC)
    return Passage(answer, passage, [[start, end]])


def _draft_reads(
    monkeypatch: pytest.MonkeyPatch,
    *,
    rows: list[dict[str, Any]] | None = None,
    waiting: int | None = None,
    questions: dict[str, str] | Exception | None = None,
    checks: dict[str, list[Passage]] | None = None,
    decided: tuple[int, int, int] | Exception = (0, 0, 0),
) -> list[str]:
    """Answer the reads of the `drafts` section: `rows` as the drafts that wait, newest
    first, `waiting` as how many the namespace holds when a test narrows the list,
    `questions` as the question of each gap the gaps list still shows, or what that
    read raises, `checks` as the quote check's answers for the tokens of the
    document at each address, and `decided` as the drafts accepted, rejected and
    rewritten in the last 30 days, or what that count raises. Returns the addresses
    checked, in order."""
    held = rows or []
    checked: list[str] = []

    async def curator_draft_decisions(org: str, ns: str) -> dict[str, int]:
        assert (org, ns) == (ORG, NS)
        if isinstance(decided, Exception):
            raise decided
        return dict(zip(("accepted_30d", "rejected_30d", "rewritten_30d"), decided, strict=True))

    monkeypatch.setattr(learnings, "curator_draft_decisions", curator_draft_decisions)

    async def pending_curator_drafts(
        org: str, ns: str, *, limit: int, candidate_ids: list[str] | None = None
    ) -> list[dict[str, Any]]:
        assert (org, ns, limit) == (ORG, NS, codes.DRAFT_OPEN_MAX)
        named = (
            held
            if candidate_ids is None
            else [r for r in held if r["candidate_id"] in candidate_ids]
        )
        return named[:limit]

    async def open_drafts(org: str, ns: str, kind: str, *, limit: int) -> int:
        # The prerequisite reads one past the cap, the section up to it.
        assert kind == CURATOR_DRAFT_KIND
        assert limit in (codes.DRAFT_OPEN_MAX, codes.DRAFT_OPEN_MAX + 1)
        return min(waiting or 0, limit)

    async def kept_questions(org: str, ns: str, gap_ids: list[str]) -> dict[str, str]:
        assert (org, ns) == (ORG, NS)
        if isinstance(questions, Exception):
            raise questions
        return {g: q for g, q in (questions or {}).items() if g in gap_ids}

    async def passages(org: str, ns: str, references: list[dict[str, Any]]) -> list[Passage]:
        assert (org, ns) == (ORG, NS)
        (reference,) = references
        # The reference the check takes: the row's namespace, and nothing of the pass.
        assert set(reference) == {
            "kind", "namespace", "key", "version", "sha256", "doc_sha256", "recheck", "missed"
        } and reference["namespace"] == NS  # fmt: skip
        checked.append(reference["key"])
        return (checks or {})[reference["key"]]

    monkeypatch.setattr(learnings, "pending_curator_drafts", pending_curator_drafts)
    if waiting is not None:
        monkeypatch.setattr(learnings, "open_drafts", open_drafts)
    monkeypatch.setattr(curator_draft_status.gap_drafts, "kept_questions", kept_questions)
    monkeypatch.setattr(curator_draft_status.citation_passage, "passages", passages)
    return checked


def _store(
    monkeypatch: pytest.MonkeyPatch,
    *,
    queue: tuple[int, int] = (0, 0),
    filed: int = 0,
    decided: tuple[int, int, int, int] = (0, 0, 0, 0),
    passes: list[dict[str, Any]] | None = None,
    requests: list[dict[str, Any]] | None = None,
    decisions: list[dict[str, Any]] | None = None,
    harmed: list[tuple[int, int]] | None = None,
    failed: list[tuple[str, int]] | None = None,
    rows: list[dict[str, Any]] | None = None,
    tagged: list[dict[str, Any]] | None = None,
    links: list[dict[str, Any]] | None = None,
    pinned: list[tuple[int, int]] | None = None,
    served: list[tuple[int, int]] | None = None,
    broad: list[tuple[str, int, int]] | Exception | None = None,
    used: dict[int, int] | None = None,
    labelled: bool = True,
    guide: NamespaceGuideGetOutput | None = None,
    unmeasured: tuple[int, ...] = (),
    mode: str = "off",
    switch: bool = True,
    fleet: bool = True,
    newest: dict[str, Any] | None = None,
    request: dict[str, Any] | None = None,
    citing: list[dict[str, Any]] | None = None,
    heads: dict[str, HeadState] | Exception | None = None,
    open_reports: tuple[int, int, int] | Exception = (0, 0, 0),
    open_removals: int = 0,
    oldest: datetime | None = None,
    targets: list[ReportedTarget] | Exception | None = None,
    kept: list[Any] | Exception | None = None,
) -> list[str]:
    """Answer the handler's reads from lists: `open_reports` as the namespace's open
    reports that are missing knowledge, incorrect and outdated, and `open_removals` as its
    open removal requests, filed since `oldest`, or the error the count read raises, and
    `targets` as the memory rows and documents the open incorrect and outdated reports
    are about, most reports first (`_reported`), or the error the target read raises.
    Returns the report reads made, in the order they
    started. `decided` as the proposals accepted and rejected in the last 7 days, then
    in the last 30; `passes` and `requests` as the pass rows and the request rows the
    lookback of the stored opinions reads, each newest first (`_opined`), and
    `decisions` as the decisions people made (`_decided`), which the fake narrows to
    the ids and the time the read names. `harmed` as (row number, reports), `failed`
    as (key, failed runs that relied on it), `rows` as the rows the namespace holds,
    `pinned` as (row number, characters the startup context prints of its value) in key
    order, `unmeasured` as the pinned row numbers whose listed version is gone when its
    value is read, `served` as (row number, days served on) with the most days first
    (the days the served-read log holds, whether or not they reach the day rule),
    `broad` as (key, readers, sessions) for each key the read record counts, the most
    readers first, or the error that read raises,
    `used` as the `used` labels of a row number inside the window, `labelled` as whether
    any fact has such a label at all. `mode` is the word the registry row holds,
    `switch` the deployment's, `fleet` whether every replica has the mode's migration
    and `newest` the namespace's newest pass row, `request` its newest request row; the
    clock reads NOW and the cadence is a day. Every other prerequisite is met but the
    guide, which is `guide`. `citing` holds the facts that cite a document or are a
    definition taken from one, newest write first (`_cites`, `_defined_from`), and
    `heads` the head of each shared document by address, or the error the head read
    raises."""
    live = rows or []
    pins = pinned or []

    async def pass_mode(org: str, ns: str, **_: Any) -> str:
        return mode

    async def pass_rows(org: str, namespaces: list[str], lower: int, limit: int) -> list[Any]:
        # The newest pass of any age, of this namespace alone, or the lookback's range.
        assert (org, namespaces, lower) == (ORG, [NS], 0)
        if limit == 1:
            return [newest] if newest else []
        assert limit == codes.OPINION_LOOKBACK_ROWS
        return (passes or [])[:limit]

    async def request_rows(org: str, namespaces: list[str], lower: int, each: int) -> list[Any]:
        # The newest request of any age, of this namespace alone, or the lookback's
        # range: one statement each.
        assert (org, namespaces, lower) == (ORG, [NS], 0)
        if each == 1:
            return [request] if request else []
        assert each == codes.REQUEST_LOOKBACK_ROWS
        return (requests or [])[:each]

    async def decisions_by_people(
        org: str, ns: str, ids: list[str], *, since_s: int, limit: int, **_: Any
    ) -> list[dict[str, Any]]:
        # As the statement answers: the decisions on the ids named, none before
        # `since_s` or older than 30 days, one row more than `limit` at most.
        assert (org, ns) == (ORG, NS) and ids == sorted(set(ids)) and ids
        floor_ms = max(since_s, NOW - 30 * DAY) * 1000
        found = [d for d in decisions or [] if d["id"] in ids and d["decided_ms"] >= floor_ms]
        return found[: limit + 1]

    async def opinion_rows(org: str, ns: str, *, limit: int, **_: Any) -> list[Any]:
        # No pending proposal a model may be sent: the opinions are read in `assist`
        # mode alone (tests/unit/test_curator_opinions.py).
        assert mode == "assist"
        return []

    monkeypatch.setattr(store, "opinion_rows", opinion_rows)
    monkeypatch.setattr(store, "pass_mode", pass_mode)
    monkeypatch.setattr(run, "pass_rows", pass_rows)
    monkeypatch.setattr(run, "request_rows", request_rows)
    # The fleet is read in every mode: the `setup` list says whether it is ready.
    _gates(monkeypatch, fleet=fleet, guide=guide)
    # Nothing under stewardship and no reminder inbox, until a test says otherwise.
    _stewardship_reads(monkeypatch)
    # No drafted answer waits, until a test says otherwise.
    _draft_reads(monkeypatch)
    monkeypatch.setattr(curator_status, "time", ManualClock(float(NOW)))
    monkeypatch.setattr(settings, "curator_enabled", switch)
    monkeypatch.setattr(settings, "curator_cadence_seconds", DAY)

    async def pinned_rows(
        org: str, ns: str, *, statuses: tuple[str, ...], limit: int, **_: Any
    ) -> list[dict[str, Any]]:
        assert statuses == ("active", "conflicted")
        return [{"id": _id(n), "version": 1} for n, _ in pins][:limit]

    async def shown_chars(org: str, ns: str, rows: list[dict[str, Any]], **_: Any) -> dict:
        # No value is measured for a list over the scan cap.
        assert len(rows) <= store.SCAN_CAP
        listed = {r["id"] for r in rows}
        return {_id(n): chars for n, chars in pins if _id(n) in listed and n not in unmeasured}

    async def unpinned_ids(
        org: str, ns: str, ids: list[str], *, statuses: tuple[str, ...], **_: Any
    ) -> set[str]:
        held = {_id(n) for n, _ in pins}
        return {
            r["id"]
            for r in live
            if r["id"] in ids and r["status"] in statuses and r["id"] not in held
        }

    async def served_days(
        org: str, ns: str, *, window_days: int, min_days: int, limit: int, **_: Any
    ) -> list[dict[str, Any]]:
        assert (window_days, min_days) == (7, 3)
        return [{"id": _id(n), "days": d} for n, d in (served or []) if d >= min_days][:limit]

    async def served_days_of(
        org: str, ns: str, ids: list[str], *, window_days: int, **_: Any
    ) -> dict[str, int]:
        assert window_days == 7 and len(ids) <= store.SCAN_CAP
        return {_id(n): d for n, d in (served or []) if _id(n) in ids and d > 0}

    async def broad_readers(
        org: str, ns: str, *, window_days: int, min_readers: int, min_days: int, limit: int
    ) -> list[dict[str, Any]]:
        assert (window_days, min_readers, min_days) == (7, 3, 3)
        if isinstance(broad, Exception):
            raise broad
        return [
            {"item_key": key, "readers": readers, "sessions": sessions}
            for key, readers, sessions in (broad or [])
        ][:limit]

    monkeypatch.setattr(curator_status, "broad_readers", broad_readers)

    async def usage_labelled(org: str, ns: str, **_: Any) -> bool:
        return labelled

    async def used_since(org: str, ns: str, ids: list[str], *, days: int, **_: Any) -> dict:
        assert days == 30
        return {_id(n): uses for n, uses in (used or {}).items() if _id(n) in ids and uses > 0}

    async def current_guide(org: str, ns: str) -> NamespaceGuideGetOutput:
        return guide or NamespaceGuideGetOutput(found=False)

    async def proposal_queue(org: str, ns: str, **_: Any) -> dict[str, int]:
        return {"pending": queue[0], "oldest_days": queue[1]}

    async def proposals_filed(org: str, ns: str, **_: Any) -> int:
        return filed

    async def proposal_decisions(org: str, ns: str, **_: Any) -> dict[str, int]:
        names = ("accepted_7d", "rejected_7d", "accepted_30d", "rejected_30d")
        return dict(zip(names, decided, strict=True))

    async def harmed_ids(org: str, ns: str, *, limit: int, **_: Any) -> list[dict[str, Any]]:
        return [{"id": _id(n), "harm": harm} for n, harm in (harmed or [])][:limit]

    async def failed_keys(org: str, ns: str, *, limit: int, **_: Any) -> list[dict[str, Any]]:
        return [{"memory_key": key, "fails": n} for key, n in (failed or [])][:limit]

    async def statuses_by_ids(
        org: str, ns: str, ids: list[str], *, scope: Any
    ) -> list[dict[str, str]]:
        """The status of each id the namespace holds, whatever it is, as the status
        read answers."""
        assert scope == WHOLE_NAMESPACE
        return [
            {"memory_id": r["id"], "status": r["status"], "superseded_by": ""}
            for r in live
            if r["id"] in ids
        ]

    async def rows_by_key(
        org: str, ns: str, keys: list[str], *, statuses: tuple[str, ...], limit: int, **_: Any
    ) -> list[dict[str, Any]]:
        return [r for r in live if r["memory_key"] in keys and r["status"] in statuses][:limit]

    report_reads: list[str] = []

    async def open_report_counts(org: str, ns: str) -> OpenReportCounts:
        assert (org, ns) == (ORG, NS)
        report_reads.append("counts")
        if isinstance(open_reports, Exception):
            raise open_reports
        return OpenReportCounts(*open_reports, open_removals, oldest)

    async def reported_targets(org: str, ns: str, cap: int) -> ReportedTargets:
        assert (org, ns, cap) == (ORG, NS, store.SCAN_CAP)
        report_reads.append("targets")
        if isinstance(targets, Exception):
            raise targets
        return ReportedTargets(tuple((targets or [])[:cap]), filled=len(targets or []) > cap)

    async def rows_by_identity(
        org: str,
        ns: str,
        identities: list[tuple[str, str, str, str]],
        *,
        statuses: tuple[str, ...],
        **_: Any,
    ) -> list[dict[str, Any]]:
        """The row at each identity, as the statement answers: every row of the fakes
        is the agent `writer`'s, in no session, and the namespace's unless it names a
        user."""
        assert (org, ns) == (ORG, NS) and len(identities) <= store.SCAN_CAP
        report_reads.append("rows")
        held = {("writer", r.get("user_id", "-"), "-", r["memory_key"]): r for r in live}
        return [
            {
                "id": held[i]["id"],
                "memory_key": i[3],
                "agent": i[0],
                "user_id": i[1],
                "session_id": i[2],
            }
            for i in identities
            if i in held and held[i]["status"] in statuses
        ]

    monkeypatch.setattr(curator_status, "open_report_counts", open_report_counts)
    monkeypatch.setattr(curator_status, "reported_targets", reported_targets)
    # No correction names a report, until a test says otherwise.
    _correction_reads(monkeypatch)

    async def rows_tagged(
        org: str, ns: str, tag: str, *, statuses: tuple[str, ...], limit: int, **_: Any
    ) -> list[dict[str, Any]]:
        assert tag == "source-changed"
        return [r for r in (tagged or []) if r["status"] in statuses][:limit]

    async def stale_links(org: str, ns: str, *, limit: int) -> list[dict[str, Any]]:
        return (links or [])[:limit]

    async def citing_rows(
        org: str, ns: str, *, statuses: tuple[str, ...], limit: int, **_: Any
    ) -> list[dict[str, Any]]:
        assert statuses == ("active", "conflicted")
        return [{k: v for k, v in r.items() if k != "refs"} for r in (citing or [])][:limit]

    async def cited_evidence(
        org: str, ns: str, rows: list[dict[str, Any]], **_: Any
    ) -> dict[str, list[tuple[str, str]]]:
        # The evidence of the `cited` rows alone, and of no more than the scan cap.
        assert all(r["grounding"] == "cited" for r in rows) and len(rows) <= store.SCAN_CAP
        asked = {(r["id"], r["version"]) for r in rows}
        return {r["id"]: r["refs"] for r in (citing or []) if (r["id"], r["version"]) in asked}

    async def head_states(org: str, ns: str, keys: set[str]) -> dict[str, HeadState]:
        assert keys, "no head is read for a namespace whose facts name no document"
        if isinstance(heads, Exception):
            raise heads
        return {key: head for key, head in (heads or {}).items() if key in keys}

    monkeypatch.setattr(curator_citing, "head_states", head_states)

    async def kept_edges(org: str, ns: str, limit: int, **_: Any) -> list[Any]:
        if isinstance(kept, Exception):
            raise kept
        return (kept or [])[:limit]

    monkeypatch.setattr(curator_citing.decision_sources, "kept_edges", kept_edges)

    async def revisions_for(
        org: str, ns: str, samples: list[dict[str, Any]], *, scope: Any
    ) -> dict[str, dict[str, Any]]:
        """The live revision of each row asked for by id, as `live_revisions` answers."""
        assert scope == WHOLE_NAMESPACE
        asked = {s["memory_id"] for s in samples}
        return {r["id"]: _revision(r) for r in live if r["id"] in asked}

    for name, fn in (
        ("proposal_queue", proposal_queue),
        ("proposals_filed", proposals_filed),
        ("proposal_decisions", proposal_decisions),
        ("decisions_by_people", decisions_by_people),
        ("harmed", harmed_ids),
        ("failed_keys", failed_keys),
        ("rows_by_key", rows_by_key),
        ("rows_by_identity", rows_by_identity),
        ("rows_tagged", rows_tagged),
        ("citing_rows", citing_rows),
        ("cited_evidence", cited_evidence),
        ("pinned_rows", pinned_rows),
        ("shown_chars", shown_chars),
        ("unpinned_ids", unpinned_ids),
        ("served_days", served_days),
        ("served_days_of", served_days_of),
        ("usage_labelled", usage_labelled),
        ("used_since", used_since),
    ):
        monkeypatch.setattr(store, name, fn)
    monkeypatch.setattr(curator_status, "current_guide", current_guide)
    monkeypatch.setattr(curator_status, "statuses_by_ids", statuses_by_ids)
    monkeypatch.setattr(curator_status, "stale_links", stale_links)
    monkeypatch.setattr(curator_status, "revisions_for", revisions_for)
    return report_reads


def _correction_reads(
    monkeypatch: pytest.MonkeyPatch,
    *,
    links: dict[str, CorrectionLink] | Exception | None = None,
) -> list[list[str]]:
    """Answer the read behind a reported fact's correction: `links` as the newest
    correction on each report by report id, or the error the read raises. Returns the
    report ids each read was asked for, in order."""
    made: list[list[str]] = []

    async def newest_for_reports(org: str, ns: str, ids: list[str]) -> dict[str, CorrectionLink]:
        assert (org, ns) == (ORG, NS)
        made.append(list(ids))
        if isinstance(links, Exception):
            raise links
        return {i: link for i, link in (links or {}).items() if i in ids}

    monkeypatch.setattr(curator_status, "newest_for_reports", newest_for_reports)
    return made


def _link(n: int, key: str, path: str, symbol: str = "") -> dict[str, Any]:
    return {"memory_id": _id(n), "memory_key": key, "path": path, "qualified_name": symbol}


def _cites(n: int, *refs: tuple[str, str], version: int = 1) -> dict[str, Any]:
    """A fact graded `cited` as the locate lists it, with what the evidence read
    returns of its stored references: (document address, cited document hash)."""
    return {
        "id": _id(n),
        "version": version,
        "grounding": "cited",
        "memory_type": "semantic",
        "source_resource_id": refs[0][0] if refs else "",
        "refs": list(refs),
    }


def _defined_from(n: int, source: str, version: int) -> dict[str, Any]:
    """A definition that names `source` and stores no reference, as the locate lists it."""
    return {
        "id": _id(n),
        "version": version,
        "grounding": "",
        "memory_type": "definition",
        "source_resource_id": source,
    }


async def _status(**body: Any) -> CuratorStatusOutput:
    return await curator_status.handle_curator_status(
        CuratorStatusInput(org=ORG, namespace=NS, **body)
    )


# ---------------------------------------------------------------- the sections asked for


async def test_an_unknown_section_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError) as refused:
        CuratorStatusInput(org=ORG, namespace=NS, sections=["proposal"])  # type: ignore[list-item]
    assert refused.value.errors()[0]["loc"] == ("sections", 0)
    _store(monkeypatch)
    everything = (await _status()).model_dump()
    assert set(everything) == {*RUNNING, *codes.STATUS_SECTIONS}
    assert None not in [everything[name] for name in codes.STATUS_SECTIONS]
    only = (await _status(sections=["stale"])).model_dump()
    assert {name for name in codes.STATUS_SECTIONS if only[name] is not None} == {"stale"}
    assert only["stale"]["unavailable"] == ""


async def test_a_section_not_asked_for_makes_no_read(monkeypatch: pytest.MonkeyPatch) -> None:
    _store(monkeypatch)

    async def unread(*_: Any, **__: Any) -> Any:
        raise AssertionError("a section that was not asked for was read")

    for name in ("harmed", "failed_keys", "rows_tagged", "pinned_rows", "served_days"):
        monkeypatch.setattr(store, name, unread)
    # The open reports are read for `flagged` alone.
    for name in ("stale_links", "current_guide", "open_report_counts", "reported_targets"):
        monkeypatch.setattr(curator_status, name, unread)
    monkeypatch.setattr(curator_status, "broad_readers", unread)
    out = (await _status(sections=["proposals"])).model_dump()
    assert {name for name in codes.STATUS_SECTIONS if out[name] is not None} == {"proposals"}


async def test_an_empty_namespace_answers_zeros_and_empty_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _store(monkeypatch)
    out = await _status()
    assert out.model_dump() == {
        # No mode was set, so no pass reads the namespace and none is due.
        "mode": "off",
        "state": "off",
        "next_due_at": None,
        "last_pass": None,
        # The namespace mirrors no document source, so the answer sends no note.
        "mirrored_source": False,
        "mirrored_source_note": "",
        "proposals": {
            "pending": 0,
            "oldest_days": 0,
            "filed_7d": 0,
            "decided_7d": 0,
            "over_scan_cap": False,
            "with_opinion": 0,
            "opinion_withheld": 0,
            "unavailable": "",
            # No decision in 30 days, and no stored opinion to decide against.
            "accepted_7d": 0,
            "rejected_7d": 0,
            "accepted_30d": 0,
            "rejected_30d": 0,
            "overridden_30d": 0,
            "overridden_since": None,
            "overridden_unavailable": "",
        },
        "flagged": {
            "items": [],
            "unavailable": "",
            "partial": None,
            "citing_unavailable": "",
            # No report is open: the counts were read, and each is zero.
            "reports": {
                "missing": 0,
                "incorrect": 0,
                "outdated": 0,
                "remove": 0,
                "oldest_at": None,
                "documents": [],
                "not_listed": 0,
                "unavailable": "",
            },
            # No reported fact is listed, so no correction was looked for.
            "corrections_unavailable": False,
        },
        "stale": {"items": [], "unavailable": "", "partial": None, "citing_unavailable": ""},
        "primer": {
            "guide_tokens": 0,
            "guide_budget_tokens": 200,
            "pinned": 0,
            "pinned_tokens": 0,
            "pinned_budget_tokens": 500,
            "over": False,
            "unavailable": "",
        },
        "pin": {"items": [], "unavailable": "", "partial": None, "citing_unavailable": ""},
        # No pin, so nothing to lift: the namespace's usage labels are not asked about.
        "unpin": {"items": [], "unavailable": "", "partial": None, "citing_unavailable": ""},
        # The mode is not `assist`: no pass stored an opinion, and none is read.
        "opinions": {"items": [], "withheld": [], "unavailable": "", "request": None},
        # No cap and nothing spent.
        "budget": {
            "cap_usd": 0.0,
            "spent_24h_usd": 0.0,
            "curator_cap_usd": 0.0,
            "curator_spent_24h_usd": 0.0,
            "unavailable": "",
        },
        # Nothing under stewardship and no inbox named.
        "stewardship": {
            "by_state": {},
            "nobody_to_act": 0,
            "reminder_inbox": "",
            "inbox_ok": False,
            "last_reminder": None,
            "unavailable": "",
        },
        # No drafted answer waits, and none was decided in 30 days.
        "drafts": {
            "open": 0,
            "cap": 20,
            "items": [],
            "unavailable": "",
            "accepted_30d": 0,
            "rejected_30d": 0,
            "rewritten_30d": 0,
        },
        # The fakes' deployment has a provider and its switch set; the namespace set no
        # mode and has no guide.
        "setup": [
            {**entry, "met": entry["code"] not in ("mode", "guide")} for entry in _SETUP_WORDS
        ],
    }


# ---------------------------------------------------------------- what the curator needs

# Every prerequisite as the answer lists it, in the order the worker reads them.
_SETUP_WORDS = [
    {
        "code": "deployment_on",
        "title": "The curator is turned on for this deployment",
        "needed_for": "pass",
        "changed_by": "operator",
    },
    {
        "code": "fleet_ready",
        "title": "Every replica of the deployment runs a build that has the curator",
        "needed_for": "pass",
        "changed_by": "operator",
    },
    {
        "code": "mode",
        "title": "The namespace's curator mode is on",
        "needed_for": "pass",
        "changed_by": "namespace_admin",
    },
    {
        "code": "restricted_serve",
        "title": "The deployment's workers may read a namespace of this classification",
        "needed_for": "pass",
        "changed_by": "operator",
    },
    {
        "code": "provider",
        "title": "The deployment has a model provider",
        "needed_for": "opinions",
        "changed_by": "operator",
    },
    {
        "code": "model_on",
        "title": "The org's model calls are switched on",
        "needed_for": "opinions",
        "changed_by": "org_admin",
    },
    {
        "code": "under_cap",
        "title": "The curator's share of the namespace's daily cost cap is unspent",
        "needed_for": "opinions",
        "changed_by": "namespace_admin",
    },
    {
        "code": "guide",
        "title": "The namespace has a guide",
        "needed_for": "opinions",
        "changed_by": "namespace_admin",
    },
    {
        "code": "gaps_on",
        "title": "Knowledge gaps are turned on for this deployment",
        "needed_for": "repeated_questions",
        "changed_by": "operator",
    },
    {
        "code": "capture_on",
        "title": "The namespace keeps the text of its queries",
        "needed_for": "repeated_questions",
        "changed_by": "namespace_admin",
    },
    {
        "code": "shared_documents",
        "title": "The namespace holds a document written for no one user",
        "needed_for": "drafts",
        "changed_by": "namespace_admin",
    },
    {
        "code": "under_draft_cap",
        "title": "Fewer than 20 drafted answers wait for review in the namespace",
        "needed_for": "drafts",
        "changed_by": "namespace_admin",
    },
]


def _gates_called(module: Any) -> set[str]:
    """The functions of `curator_gates` that `module` calls."""
    return {
        node.func.attr
        for node in ast.walk(ast.parse(inspect.getsource(module)))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "gates"
    }


async def test_every_prerequisite_is_listed_once_with_who_changes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The list is the one account of why the curator does not run. A read of the worker
    with no entry stops a pass for a reason no surface names, and an entry no read of
    the worker stands behind tells an admin to change what stops nothing."""
    for mode in _MODES:
        _store(monkeypatch, mode=mode, guide=GUIDE)
        out = await _status(sections=["proposals"])
        # Every entry, in every mode, each once: only the mode's own entry follows it.
        assert [s.model_dump() for s in out.setup] == [
            {**entry, "met": entry["code"] != "mode" or mode != "off"} for entry in _SETUP_WORDS
        ], mode
    assert _SETUP_WORDS == [
        {
            "code": p.code,
            "title": p.title,
            "needed_for": p.needed_for,
            "changed_by": p.changed_by,
        }
        for p in codes.SETUP
    ]
    assert len({entry["title"] for entry in _SETUP_WORDS}) == len(_SETUP_WORDS)
    # One read an entry, and each read is one the worker's tick and pass, the model
    # step, the question walk or the draft step calls. The deployment's switch is the exception: the
    # supervisor starts the worker by its registry row, and the entry is whether that
    # row is enabled.
    assert list(gates.GATES) == [p.code for p in codes.SETUP]
    reads = {read.__name__ for read in gates.GATES.values()}
    assert len(reads) == len(gates.GATES)
    called = (
        _gates_called(worker)
        | _gates_called(curator_opinions)
        | _gates_called(curator_questions)
        | _gates_called(curator_drafts)
    )
    # `counts_ready` stops no pass: without it a pass runs and stores no finding counts.
    # `mirrored_source` stops none either: it says which misses the question walk counts.
    assert called == (reads - {"deployment_on"}) | {"counts_ready", "mirrored_source"}
    assert "mirrored_source" not in gates.GATES and "no_mirrored_source" not in gates.GATES
    (row,) = [w for w in registry._WORKERS if w.name == worker.WORKER]
    assert row.module == worker.__name__
    for switch in (False, True):
        monkeypatch.setattr(settings, "curator_enabled", switch)
        assert await gates.deployment_on() is switch
    # A second flag on the row stops the worker, and the entry with it.
    monkeypatch.setattr(registry, "_WORKERS", (replace(row, also_requires="restricted_serve"),))
    for second in (True, False):
        monkeypatch.setattr(settings, "restricted_serve", second)
        assert await gates.deployment_on() is second
    # None holds a read of its own beside the one the list reports.
    for name in (
        "fleet_at",
        "namespace_classification",
        "no_model_error",
        "namespace_over_cap",
        "current_guide",
        "document_reads",
        "source_access",
    ):
        for module in (worker, curator_opinions, curator_questions, curator_drafts):
            assert not hasattr(module, name), (module.__name__, name)


async def test_each_prerequisite_follows_its_own_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """An entry that followed another's read would send the admin to the wrong person."""
    closed: dict[str, dict[str, Any]] = {
        "deployment_on": {"switch": False},
        "fleet_ready": {"fleet": False},
        "mode": {"mode": "off"},
        "restricted_serve": {"restricted": True, "serve": False},
        "provider": {"no_model": "no key is set"},
        "model_on": {"off": True},
        "under_cap": {"over_cap": True},
        "guide": {"guide": None},
        "gaps_on": {"gaps": False},
        "capture_on": {"capture": "off"},
        "shared_documents": {"shared": False},
        "under_draft_cap": {"open_drafts": 20},
    }
    assert list(closed) == [p.code for p in codes.SETUP]
    for code, how in closed.items():
        _store(monkeypatch, mode=how.get("mode", "assist"), switch=how.get("switch", True))
        _gates(
            monkeypatch,
            fleet=how.get("fleet", True),
            restricted=how.get("restricted", False),
            no_model=how.get("no_model", ""),
            over_cap=how.get("over_cap", False),
            guide=how.get("guide", GUIDE),
            gaps=how.get("gaps", True),
            capture=how.get("capture", "query"),
            shared=how.get("shared", True),
            mirrored=how.get("mirrored", False),
            open_drafts=how.get("open_drafts", 19),
        )
        monkeypatch.setattr(settings, "restricted_serve", how.get("serve", True))
        if how.get("off"):
            switch_off(ORG)
        out = await _status(sections=["proposals"])
        assert [s.code for s in out.setup if not s.met] == [code]
    # A restricted namespace on a deployment that serves them is read.
    _store(monkeypatch, mode="assist")
    _gates(monkeypatch, restricted=True, guide=GUIDE)
    monkeypatch.setattr(settings, "restricted_serve", True)
    assert all(s.met for s in (await _status(sections=["proposals"])).setup)


async def test_an_unreadable_prerequisite_is_unmet(monkeypatch: pytest.MonkeyPatch) -> None:
    """A prerequisite that read as met when its read failed would tell an admin that
    nothing stands in the way of a pass that never comes."""
    from server.auth import machines

    class Unreadable:
        async def query_all(self, *_: Any, **__: Any) -> Any:
            raise ConnectionError("no answer")

    async def failing(*_: Any, **__: Any) -> Any:
        raise ConnectionError("no answer")

    def fleet() -> None:
        monkeypatch.setattr(gates, "fleet_at", machines.fleet_at)
        monkeypatch.setattr(gates, "get_client", Unreadable)

    def spend() -> None:
        # The real guard over a spend read that fails.
        monkeypatch.setattr(gates, "namespace_over_cap", budget.namespace_over_cap)
        monkeypatch.setattr(budget, "operation_over_share", failing)

    unread: dict[str, Any] = {
        "fleet_ready": fleet,
        "mode": lambda: monkeypatch.setattr(store, "pass_mode", failing),
        "restricted_serve": lambda: _gates(
            monkeypatch, restricted=ClassificationUnavailable("no snapshot"), guide=GUIDE
        ),
        # A switch too old to trust.
        "model_on": switch_stale,
        "under_cap": spend,
        "guide": lambda: monkeypatch.setattr(gates, "current_guide", failing),
        "capture_on": lambda: monkeypatch.setattr(gates.capture_consent, "level_uncached", failing),
        "shared_documents": lambda: monkeypatch.setattr(
            gates.document_reads, "has_shared_document", failing
        ),
        "under_draft_cap": lambda: monkeypatch.setattr(gates.learnings, "open_drafts", failing),
    }
    noted: dict[str, list[str]] = {}
    for code, fail in unread.items():
        _store(monkeypatch, mode="assist", guide=GUIDE)
        assert all(s.met for s in await gates.setup(ORG, NS))
        fail()
        degradations.begin()
        assert [s.code for s in await gates.setup(ORG, NS) if not s.met] == [code]
        noted[code] = degradations.current()
    # The three left read a setting of this process, which is always there.
    assert set(unread) == {p.code for p in codes.SETUP} - {
        "deployment_on",
        "provider",
        "gaps_on",
    }
    # A read that raised is noted for `degraded`, which tells it from a prerequisite
    # read as unmet; the others end in their own gate, as the worker's do.
    assert {code: notes for code, notes in noted.items() if notes} == {
        "mode": ["curator.status: prerequisite_unread (mode)"],
        "guide": ["curator.status: prerequisite_unread (guide)"],
        "capture_on": ["curator.status: prerequisite_unread (capture_on)"],
        "shared_documents": ["curator.status: prerequisite_unread (shared_documents)"],
        "under_draft_cap": ["curator.status: prerequisite_unread (under_draft_cap)"],
    }
    # The guide's note reaches the answer of a call whose sections do not read the guide
    # themselves. One that asks for the primer reads it again and fails, and so does any
    # call over a registry row that cannot be read: the state reads the row too.
    _store(monkeypatch, mode="assist", guide=GUIDE)
    monkeypatch.setattr(gates, "current_guide", failing)
    degradations.begin()
    out = await _status(sections=["flagged"])
    assert [s.code for s in out.setup if not s.met] == ["guide"]
    assert degradations.current() == ["curator.status: prerequisite_unread (guide)"]
    monkeypatch.setattr(curator_status, "current_guide", failing)
    with pytest.raises(ConnectionError):
        await _status(sections=["primer"])
    monkeypatch.setattr(store, "pass_mode", failing)
    with pytest.raises(ConnectionError):
        await _status(sections=["flagged"])


async def test_status_says_a_mirrored_source_and_sends_the_note(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An admin of a namespace with a mirrored source who is not told which searches
    count waits for drafts from questions that are never recorded; a note each surface
    worded for itself would say two things. The Curator tab prints the note as a
    sentence, where no operation is named."""
    note = (
        "Questions asked through the MCP search tool, a document search or the assistant "
        "read the mirrored source and are not counted. Drafts come from memory searches "
        "made over HTTP, an SDK or the CLI."
    )
    assert codes.MIRRORED_SOURCE_NOTE == note
    assert not re.search(r"[a-z_]+\.[a-z_]+", note)
    _store(monkeypatch, mode="assist", guide=GUIDE)
    out = await _status(sections=["proposals"])
    assert (out.mirrored_source, out.mirrored_source_note) == (False, "")
    _gates(monkeypatch, guide=GUIDE, mirrored=True)
    degradations.begin()
    out = await _status(sections=["proposals"])
    assert (out.mirrored_source, out.mirrored_source_note) == (True, note)
    # A mirrored source is no prerequisite: every entry is met and none names it.
    assert all(s.met for s in out.setup)
    assert not [s.code for s in out.setup if "mirrored" in s.code]
    assert degradations.current() == []
    # A registration that cannot be read counts as mirrored, as the walk counts it, and
    # the answer says the read failed.
    _gates(monkeypatch, guide=GUIDE, mirrored=ConnectionError("no answer"))
    degradations.begin()
    with caplog.at_level("WARNING", logger=curator_status.__name__):
        out = await _status(sections=["proposals"])
    assert (out.mirrored_source, out.mirrored_source_note) == (True, note)
    assert degradations.current() == ["curator.status: prerequisite_unread (mirrored_source)"]
    assert all(s.met for s in out.setup)
    # The log names the failure by its type, as an unread prerequisite's does: the
    # answer says a read failed, and only the log says with what.
    assert [r.getMessage() for r in caplog.records if r.name == curator_status.__name__] == [
        "curator: mirrored_source could not be read: ConnectionError"
    ]


async def test_a_pass_row_with_the_removed_code_reads_without_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass row written before the walk-level stop was removed counts its questions
    under a code this build has no title for: served, it would fail the answer or
    print a bare word."""
    older = {
        "mode": "assist",
        "outcome": "ok",
        "questions": {"counts": {"draftable": 0, "mirrored_source": 3}},
    }
    _store(monkeypatch, mode="assist", guide=GUIDE, newest=_pass(60, metadata=json.dumps(older)))
    out = await _status(sections=["proposals"])
    assert out.last_pass is not None
    assert [q.model_dump() for q in out.last_pass.questions] == [
        {"code": "draftable", "title": "A shared document could answer it", "count": 0}
    ]
    # The code that took its place is served with its title and its count.
    newer = {**older, "questions": {"counts": {"draftable": 1, "older_misses": 2}}}
    _store(monkeypatch, mode="assist", guide=GUIDE, newest=_pass(60, metadata=json.dumps(newer)))
    out = await _status(sections=["proposals"])
    assert out.last_pass is not None
    assert [q.model_dump() for q in out.last_pass.questions] == [
        {"code": "draftable", "title": "A shared document could answer it", "count": 1},
        {
            "code": "older_misses",
            "title": (
                "Asked by enough people only through searches recorded before the mirror rule"
            ),
            "count": 2,
        },
    ]


async def test_the_budget_is_the_share_of_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """A curator cap that is not the share of the namespace's cap shows an admin an
    amount the model step does not stop at."""
    _store(monkeypatch)
    for share, cap, curator_cap in ((0.25, 8.0, 2.0), (0.5, 8.0, 4.0), (0.25, 0.0, 0.0)):
        monkeypatch.setattr(settings, "curator_cap_share", share)
        asked = _gates(monkeypatch, spend=_snapshot(cap=cap, spent=3.0, own=0.5))
        out = await _status(sections=["budget"])
        assert out.budget is not None
        # A namespace with no cap still shows what was spent.
        assert out.budget.model_dump() == {
            "cap_usd": cap,
            "spent_24h_usd": 3.0,
            "curator_cap_usd": curator_cap,
            "curator_spent_24h_usd": 0.5,
            "unavailable": "",
        }
        # The curator's spend is that of the operation the cap gate reads.
        assert asked == [
            {"org": ORG, "namespace": NS, "operation": gates.OPERATION, "for_status": True}
        ]
    assert (gates.OPERATION, curator_opinions.OPERATION) == ("worker.curator", "worker.curator")
    # A budget that cannot be read says so: zeros would read as nothing spent.
    asked = _gates(monkeypatch, spend=ConnectionError("no answer"))
    degradations.begin()
    out = await _status(sections=["budget"])
    assert out.budget is not None
    assert out.budget.model_dump() == {
        "cap_usd": 0.0,
        "spent_24h_usd": 0.0,
        "curator_cap_usd": 0.0,
        "curator_spent_24h_usd": 0.0,
        "unavailable": "unreadable",
    }
    assert [note.split(" (")[0] for note in degradations.current()] == [
        "curator.status: budget_unread"
    ]
    # Not asked for, it is not read.
    asked = _gates(monkeypatch)
    assert (await _status(sections=["proposals"])).budget is None
    assert asked == []


# ---------------------------------------------------------------- the stewardship section

WAITS = Attention(by_state={"overdue": 3, "due": 1, "current": 5}, nobody_to_act=2)
POSTED = LastReminder(
    task_id="5f0c8a52-3d0e-4d0a-9a55-7f3c4d6f0b11",
    week="2026-W11",
    status="blocked",
    created_at=datetime(2026, 3, 9, 0, 5, 7, 123456),
)


async def test_the_stewardship_counts_equal_the_list(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the section and `stewardship.list` count differently: by another
    derivation, at another moment's rule, or with `nobody_to_act` left out."""
    await _three_items(world)

    async def no_inbox(org: str, ns: str) -> str:
        return ""

    monkeypatch.setattr(curator_status.reminder_store, "reminder_inbox", no_inbox)
    section = await curator_status._stewardship(WORLD_ORG, WORLD_NS)
    listed = await stewardship.handle_stewardship_list(
        StewardshipListInput(org=WORLD_ORG, namespace=WORLD_NS)
    )
    assert section.by_state == listed.counts.by_state == {"never_reviewed": 3}
    assert section.nobody_to_act == listed.counts.nobody_to_act == 2
    assert section.model_dump() == {
        "by_state": {"never_reviewed": 3},
        "nobody_to_act": 2,
        "reminder_inbox": "",
        "inbox_ok": False,
        "last_reminder": None,
        "unavailable": "",
    }


async def test_over_the_limit_the_section_is_too_large_and_the_others_are_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace with more items than one derivation reads is shown
    counts, loses its reminder fields, or fails the other sections."""
    _store(monkeypatch, queue=(2, 1))
    _stewardship_reads(
        monkeypatch, attention=Attention(too_large=True), inbox="ns-reviews", last=POSTED
    )
    out = await _status()
    assert out.stewardship is not None
    assert out.stewardship.model_dump() == {
        "by_state": {},
        "nobody_to_act": 0,
        "reminder_inbox": "ns-reviews",
        "inbox_ok": True,
        "last_reminder": {
            "task_id": POSTED.task_id,
            "week": "2026-W11",
            "status": "blocked",
            "created_at": "2026-03-09T00:05:07.123Z",
        },
        "unavailable": "too_large",
    }
    assert out.proposals is not None and (out.proposals.pending, out.proposals.unavailable) == (
        2,
        "",
    )


@pytest.mark.parametrize("unread", ["attention", "inbox", "owned", "last"])
async def test_an_unread_head_reads_unreadable_and_the_others_are_served(
    monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    """Fails when a read of the section that fails is served as zeros, fills a field
    from the reads that answered, is not named in `degraded`, or fails the op."""
    _store(monkeypatch, queue=(2, 1))
    reads: dict[str, Any] = {"attention": WAITS, "inbox": "ns-reviews", "last": POSTED}
    reads[unread] = BackendUnavailableError("the store did not answer")
    _stewardship_reads(monkeypatch, **reads)
    degradations.begin()
    out = await _status()
    assert out.stewardship is not None
    assert out.stewardship.model_dump() == {
        "by_state": {},
        "nobody_to_act": 0,
        "reminder_inbox": "",
        "inbox_ok": False,
        "last_reminder": None,
        "unavailable": "unreadable",
    }
    assert [note.split(" (")[0] for note in degradations.current()] == [
        "curator.status: stewardship_unread"
    ]
    assert out.proposals is not None and (out.proposals.pending, out.proposals.unavailable) == (
        2,
        "",
    )
    assert out.budget is not None and out.budget.unavailable == ""


async def test_an_inbox_the_namespace_no_longer_owns_reads_not_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an inbox the namespace named and no longer owns reads as one its
    reminders reach, or its name is dropped so the case reads as off."""
    _store(monkeypatch)
    _stewardship_reads(monkeypatch, attention=WAITS, inbox="ns-reviews", owned=False)
    out = await _status(sections=["stewardship"])
    assert out.stewardship is not None
    assert out.stewardship.model_dump() == {
        "by_state": {"overdue": 3, "due": 1, "current": 5},
        "nobody_to_act": 2,
        "reminder_inbox": "ns-reviews",
        "inbox_ok": False,
        "last_reminder": None,
        "unavailable": "",
    }
    _stewardship_reads(monkeypatch, attention=WAITS, inbox="ns-reviews", owned=True)
    owned = await _status(sections=["stewardship"])
    assert owned.stewardship is not None and owned.stewardship.inbox_ok is True


async def test_no_inbox_reads_off_and_reads_no_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a namespace that named no inbox reads a task or an inbox row, or
    reads as having an inbox: a reminder left where the admin cleared the setting is
    not shown."""
    _store(monkeypatch)
    made = _stewardship_reads(monkeypatch, attention=WAITS, last=POSTED)
    out = await _status(sections=["stewardship"])
    assert out.stewardship is not None
    assert (
        out.stewardship.reminder_inbox,
        out.stewardship.inbox_ok,
        out.stewardship.last_reminder,
    ) == ("", False, None)
    assert out.stewardship.by_state == WAITS.by_state
    assert made == ["inbox", "attention"]
    # Not asked for, the section reads nothing.
    made.clear()
    assert (await _status(sections=["proposals"])).stewardship is None
    assert made == []


async def test_the_last_reminder_is_the_newest(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the section shows the first reminder of the inbox, only an open one,
    or a task that is no reminder of the namespace."""

    async def inbox(org: str, ns: str) -> str:
        return DESK_INBOX

    async def none_waits(org: str, ns: str, now: datetime) -> Attention:
        return Attention()

    monkeypatch.setattr(curator_status.reminder_store, "reminder_inbox", inbox)
    monkeypatch.setattr(curator_status.stewardship, "attention", none_waits)
    empty = await curator_status._stewardship(TASK_ORG, DESK_NS)
    assert (empty.reminder_inbox, empty.inbox_ok, empty.last_reminder) == (DESK_INBOX, True, None)

    weeks = ("2026-W11", "2026-W12")
    for week in weeks:
        brief = reminder_rules.brief(
            DESK_NS,
            week,
            by_state={"overdue": 1},
            nobody_to_act=0,
            should_act={},
            waiting={},
            public_base_url="https://loom.example.com",
        )
        assert await reminder_tasks.post_weekly(
            TASK_ORG,
            DESK_NS,
            DESK_INBOX,
            key=reminder_rules.idempotency_key(DESK_NS, week),
            title=f"Weekly reminder for {DESK_NS}",
            brief=brief,
            read_at_s=1000,
        )
    first, second = sorted(desk.repo.tasks.values(), key=lambda t: t["created_at"])
    assert await reminder_tasks.cancel_reminder(first, "superseded")
    section = await curator_status._stewardship(TASK_ORG, DESK_NS)
    assert section.last_reminder is not None
    assert section.last_reminder.model_dump() == {
        "task_id": str(second["task_id"]),
        "week": "2026-W12",
        "status": "blocked",
        "created_at": curator_status._at(second["created_at"]),
    }
    # Whatever its status: once the newest is cancelled too, it is still the one shown.
    assert await reminder_tasks.cancel_reminder(desk.repo.tasks[second["task_id"]], "nothing waits")
    section = await curator_status._stewardship(TASK_ORG, DESK_NS)
    assert section.last_reminder is not None
    assert (section.last_reminder.week, section.last_reminder.status) == ("2026-W12", "cancelled")


async def test_the_section_is_in_the_default_set_and_gathered_with_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a call that names no section lacks it, or when the section is
    derived after the other sections: its first read starts while theirs still run."""
    assert codes.STEWARDSHIP in codes.STATUS_SECTIONS
    assert codes.STEWARDSHIP not in codes.SECTIONS
    assert all(codes.STEWARDSHIP not in step for step in codes.PASS_STEPS)
    _store(monkeypatch)
    _stewardship_reads(monkeypatch, attention=WAITS)
    started = asyncio.Event()
    inbox_read = curator_status.reminder_store.reminder_inbox

    async def reminder_inbox(org: str, ns: str) -> str:
        started.set()
        return await inbox_read(org, ns)

    async def proposal_queue(org: str, ns: str, **_: Any) -> dict[str, int]:
        # Ends only once the stewardship section has started its first read.
        await asyncio.wait_for(started.wait(), timeout=5)
        return {"pending": 0, "oldest_days": 0}

    monkeypatch.setattr(curator_status.reminder_store, "reminder_inbox", reminder_inbox)
    monkeypatch.setattr(store, "proposal_queue", proposal_queue)
    out = await _status()
    assert out.stewardship is not None and out.stewardship.by_state == WAITS.by_state
    assert out.proposals is not None


# ---------------------------------------------------------------- the calls of one process

# Every read of a section this file answers: a statement of the recording client below.
_READS = (
    (store, "pass_mode"),
    (run, "pass_rows"),
    (run, "request_rows"),
    (store, "proposal_queue"),
    (store, "proposals_filed"),
    (store, "proposal_decisions"),
    (store, "decisions_by_people"),
    (learnings, "curator_draft_decisions"),
    (store, "harmed"),
    (store, "failed_keys"),
    (store, "rows_by_key"),
    (store, "rows_by_identity"),
    (curator_status, "open_report_counts"),
    (curator_status, "reported_targets"),
    (store, "rows_tagged"),
    (store, "served_days"),
    (store, "served_days_of"),
    (curator_status, "broad_readers"),
    (store, "unpinned_ids"),
    (store, "pinned_rows"),
    (store, "shown_chars"),
    (store, "citing_rows"),
    (store, "cited_evidence"),
    (curator_citing, "head_states"),
    (curator_citing.decision_sources, "kept_edges"),
    (store, "usage_labelled"),
    (store, "used_since"),
    (curator_status, "statuses_by_ids"),
    (curator_status, "stale_links"),
    (curator_status, "current_guide"),
    (curator_status, "budget_snapshot"),
    (curator_status, "revisions_for"),
    (curator_status, "inbox_owned_by"),
    (curator_status.reminder_store, "reminder_inbox"),
    (curator_status.reminder_tasks, "last_reminder"),
    (curator_status.stewardship, "attention"),
)


class _InFlight:
    """The statements the handler's reads hold at once. Each read holds its statement
    for three turns of the loop, so the reads gathered with it have started theirs."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = self.peak = 0
        for module, name in _READS:
            monkeypatch.setattr(module, name, self._held(getattr(module, name)))

    def _held(self, read: Any) -> Any:
        async def statement(*args: Any, **kwargs: Any) -> Any:
            self.now += 1
            self.peak = max(self.peak, self.now)
            try:
                for _ in range(3):
                    await asyncio.sleep(0)
                return await read(*args, **kwargs)
            finally:
                self.now -= 1

        return statement


async def test_the_calls_of_a_process_hold_the_statements_of_two_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when eight calls at once hold more statements than `CALLS_AT_ONCE` of them:
    each call starts every section side by side, and the connections eight ask for are
    more than a process's pool holds, so the statements past it are refused. A call
    that waits its turn still answers every section."""
    _store(monkeypatch, pinned=[(1, 40)], rows=[_row(1, "team/sla")])
    _stewardship_reads(monkeypatch, attention=WAITS, inbox="desk")
    monkeypatch.setattr(
        curator_status, "_computing", asyncio.Semaphore(curator_status.CALLS_AT_ONCE)
    )
    held = _InFlight(monkeypatch)
    await _status()
    alone, held.peak = held.peak, 0
    assert alone >= 10, alone

    answers = await asyncio.gather(*(_status() for _ in range(8)))

    assert held.peak == alone * curator_status.CALLS_AT_ONCE, (held.peak, alone)
    assert held.now == 0
    for out in answers:
        assert out.stewardship is not None and out.stewardship.by_state == WAITS.by_state
        assert out.proposals is not None and out.primer is not None and out.primer.pinned == 1


async def test_a_call_that_fails_or_is_cancelled_gives_its_turn_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a call that raised, or one cancelled while it computed or while it
    waited its turn, keeps a turn: the calls after it would wait for ever."""
    _store(monkeypatch)
    monkeypatch.setattr(
        curator_status, "_computing", asyncio.Semaphore(curator_status.CALLS_AT_ONCE)
    )
    reading: list[str] = []
    every_turn_taken, leave = asyncio.Event(), asyncio.Event()
    answered = run.pass_rows

    async def pass_rows(org: str, namespaces: list[str], lower: int, limit: int) -> list[Any]:
        # Two reads a call: the newest pass row, counted here, and the lookback's range.
        if limit == 1:
            reading.append(org)
            if len(reading) == curator_status.CALLS_AT_ONCE:
                every_turn_taken.set()
        await leave.wait()
        raise BackendUnavailableError("the pass row could not be read")

    monkeypatch.setattr(run, "pass_rows", pass_rows)
    computing = [asyncio.create_task(_status()) for _ in range(curator_status.CALLS_AT_ONCE)]
    await asyncio.wait_for(every_turn_taken.wait(), timeout=5)
    assert curator_status._computing.locked()
    waiting = asyncio.create_task(_status())
    for _ in range(3):  # the call reaches the wait for its turn
        await asyncio.sleep(0)
    assert len(reading) == curator_status.CALLS_AT_ONCE
    waiting.cancel()
    computing[0].cancel()
    leave.set()
    results = await asyncio.gather(*computing, waiting, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert all(isinstance(r, BackendUnavailableError) for r in results[1:-1])
    assert isinstance(results[-1], asyncio.CancelledError)

    monkeypatch.setattr(run, "pass_rows", answered)
    answers = await asyncio.wait_for(asyncio.gather(*(_status() for _ in range(4))), timeout=5)
    assert all(out.proposals is not None for out in answers)


# ---------------------------------------------------------------- whether the pass runs


def _pass(age_s: int, status: str = "completed", metadata: Any = None) -> dict[str, Any]:
    """The row of a pass that started `age_s` seconds before NOW, as `pass_rows` reads
    it. `metadata` is the stored text; a pass that ended `ok` unless given."""
    started = NOW - age_s
    ended = {"mode": "findings", "outcome": "ok", "counts": {"flagged": 2}, "unavailable": {}}
    return {
        "org": ORG,
        "namespace": NS,
        "agent": PASS_AGENT,
        "run_id": pass_run_id(started),
        "status": status,
        "started_at": datetime.fromtimestamp(started, UTC).replace(tzinfo=None),
        "duration_ms": 0 if status == "active" else 1500,
        "metadata": json.dumps(ended) if metadata is None else metadata,
        "version": PASS_VERSION_BASE + 1,
    }


def _iso(epoch_s: int) -> str:
    """`epoch_s` as the run ledger serves a time."""
    return datetime.fromtimestamp(epoch_s, UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


# The newest pass of a namespace, by what the state reads of it: none, one inside its
# cadence (ended, failed, still running), one due exactly two ticks ago, and one due a
# second longer ago than that.
_PASSES: dict[str, dict[str, Any] | None] = {
    "none": None,
    "fresh": _pass(60),
    "fresh_failed": _pass(60, "failed"),
    "running": _pass(60, "active"),
    "two_ticks_late": _pass(DAY + 600),
    "overdue": _pass(DAY + 601),
    "overdue_failed": _pass(DAY + 601, "failed"),
    "overdue_running": _pass(DAY + 601, "active"),
}
# The state of a namespace that is on, on a deployment that is on, by its newest pass:
# no pass, then a late one, then a failed one. Late wins over how the late pass ended,
# and a pass that is running is the namespace's pass.
_ON = {
    "none": "waiting",
    "fresh": "ok",
    "fresh_failed": "failed",
    "running": "ok",
    "two_ticks_late": "ok",
    "overdue": "overdue",
    "overdue_failed": "overdue",
    "overdue_running": "overdue",
}
# `later` stands for a mode this build does not know, which runs as `findings`.
_MODES = ("off", "findings", "assist", "later")


def _cause(mode: str, switch: bool, fleet: bool, newest: str) -> str:
    """The one state of each combination: the mode first, then the deployment, then the
    newest pass."""
    if mode == "off":
        return "off"
    return _ON[newest] if switch and fleet else "deployment_off"


async def test_each_state_has_one_cause(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two rules tried in another order answer another state for the same namespace: an
    off namespace would read `failed` after its last pass, a deployment with the switch
    off would read `waiting` without end, and a worker that stopped would read `ok`."""
    said: set[str] = set()
    for mode in _MODES:
        for switch in (True, False):
            for fleet in (True, False):
                for name, newest in _PASSES.items():
                    _store(monkeypatch, mode=mode, switch=switch, fleet=fleet, newest=newest)
                    out = await _status(sections=["proposals"])
                    case = (mode, switch, fleet, name)
                    assert (out.mode, out.state) == (mode, _cause(*case)), case
                    said.add(str(out.state))
    # Every state the wire names has a cause.
    assert said == set(get_args(codes.State))
    # The rows the table is read against, spelled out: one for each rule, in order.
    assert _cause("off", False, False, "overdue_failed") == "off"
    assert _cause("findings", False, True, "fresh") == "deployment_off"
    assert _cause("findings", True, False, "none") == "deployment_off"
    assert _cause("assist", True, True, "none") == "waiting"
    assert _cause("findings", True, True, "overdue_failed") == "overdue"
    assert _cause("findings", True, True, "fresh_failed") == "failed"
    assert _cause("assist", True, True, "two_ticks_late") == "ok"


def test_overdue_is_two_ticks_of_the_worker() -> None:
    (tick,) = [w.cadence_seconds() for w in registry._WORKERS if w.name == "curator"]
    assert codes.OVERDUE_SECONDS == 2 * tick


async def test_next_due_is_null_when_nothing_will_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """A due time on a namespace no pass will read tells its admin to wait for a pass
    that never comes."""
    stopped = (("off", True, True), ("findings", False, True), ("findings", True, False))
    for mode, switch, fleet in stopped:
        for name in ("none", "fresh", "overdue"):
            _store(monkeypatch, mode=mode, switch=switch, fleet=fleet, newest=_PASSES[name])
            out = await _status(sections=["proposals"])
            assert out.state in ("off", "deployment_off") and out.next_due_at is None
    # Where a pass will run: now for the first, the newest pass's start plus the cadence
    # after it, also once that time is past.
    for name, due in (("none", NOW), ("fresh", NOW - 60 + DAY), ("overdue", NOW - 601)):
        _store(monkeypatch, mode="findings", newest=_PASSES[name])
        assert (await _status(sections=["proposals"])).next_due_at == _iso(due)


async def test_the_last_pass_is_the_rows_columns_and_its_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The newest pass is shown whatever the mode is now, from its row alone."""
    for mode in ("findings", "off"):
        _store(monkeypatch, mode=mode, newest=_PASSES["fresh_failed"])
        out = await _status(sections=["proposals"])
        assert out.last_pass is not None
        assert out.last_pass.model_dump() == {
            "run_id": pass_run_id(NOW - 60),
            "started_at": _iso(NOW - 60),
            "status": "failed",
            "outcome": "ok",
            "duration_ms": 1500,
            "mode": "findings",
            "counts": {"flagged": 2},
            **NO_MODEL_WORK,
        }
    _store(monkeypatch, mode="findings")
    assert (await _status(sections=["proposals"])).last_pass is None


@pytest.mark.parametrize(
    ("metadata", "counts"),
    [
        ("not json", {}),
        ("", {}),
        ("[1, 2]", {}),
        ('{"mode": null, "outcome": 3, "counts": [1]}', {}),
        (
            '{"mode": 1, "outcome": {}, "counts": {"flagged": "2", "stale": true, "pin": 4}}',
            {"pin": 4},
        ),
    ],
)
async def test_an_unparseable_pass_row_still_answers(
    monkeypatch: pytest.MonkeyPatch, metadata: str, counts: dict[str, int]
) -> None:
    """A pass row whose metadata is not what a pass wrote must not fail the report: the
    findings do not depend on it, and the row's own columns still say that a pass ran."""
    _store(monkeypatch, mode="findings", newest=_pass(60, metadata=metadata))
    out = await _status()
    assert out.state == "ok" and out.proposals is not None
    assert out.last_pass is not None
    assert out.last_pass.model_dump() == {
        "run_id": pass_run_id(NOW - 60),
        "started_at": _iso(NOW - 60),
        "status": "completed",
        "outcome": "",
        "duration_ms": 1500,
        "mode": "",
        "counts": counts,
        **NO_MODEL_WORK,
    }


async def test_a_fleet_that_cannot_be_read_reports_deployment_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unread fleet that read as ready would say `ok` on a deployment whose worker
    makes no pass."""
    from server.auth import machines

    class Unreadable:
        async def query_all(self, *_: Any, **__: Any) -> Any:
            raise ConnectionError("no answer")

    _store(monkeypatch, mode="findings", newest=_PASSES["fresh"])
    monkeypatch.setattr(gates, "fleet_at", machines.fleet_at)
    monkeypatch.setattr(gates, "get_client", Unreadable)
    out = await _status(sections=["proposals"])
    assert (out.state, out.next_due_at) == ("deployment_off", None)


async def test_the_state_reads_no_fact(monkeypatch: pytest.MonkeyPatch) -> None:
    """The state costs the registry row and the newest pass row: with the queue's counts
    as the one section asked for, no fact is read for it."""
    _store(monkeypatch, mode="findings", newest=_PASSES["fresh"])

    async def unread(*_: Any, **__: Any) -> Any:
        raise AssertionError("the state read a fact")

    for name in ("harmed", "failed_keys", "rows_tagged", "pinned_rows", "served_days"):
        monkeypatch.setattr(store, name, unread)
    assert (await _status(sections=["proposals"])).state == "ok"


# ---------------------------------------------------------------- the primer and the pins


def test_the_primer_budgets_are_the_startup_budgets() -> None:
    startup = context_layout._DEFAULT_SECTION_TOKENS["startup"]
    assert codes.GUIDE_BUDGET_TOKENS == startup["namespace_guide"]
    assert codes.PINNED_BUDGET_TOKENS == startup["memories"]


async def test_the_primer_reports_the_budgets_and_what_is_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Another budget than the one shipped: the answer follows the startup context's.
    monkeypatch.setattr(codes, "GUIDE_BUDGET_TOKENS", 30)
    monkeypatch.setattr(codes, "PINNED_BUDGET_TOKENS", 40)
    guide = NamespaceGuideGetOutput(
        found=True, revision=3, content="k" * 80, summary="Keys", updated_by="human:ann"
    )
    _store(monkeypatch, pinned=[(1, 80), (2, 81), (3, 3), (4, 0)], guide=guide)
    within = (await _status(sections=["primer"])).primer
    assert within is not None
    # 80 and 81 characters are 20 tokens each, a value under 4 is one token, none is 0.
    assert within.model_dump() == {
        "guide_tokens": 28,
        "guide_budget_tokens": 30,
        "pinned": 4,
        "pinned_tokens": 41,
        "pinned_budget_tokens": 40,
        "over": True,
        "unavailable": "",
    }
    _store(monkeypatch, pinned=[(1, 80), (2, 80)], guide=guide)
    fits = (await _status(sections=["primer"])).primer
    assert fits is not None and (fits.pinned_tokens, fits.over) == (40, False)
    guide.content = "k" * 120
    long_guide = (await _status(sections=["primer"])).primer
    assert long_guide is not None and (long_guide.guide_tokens, long_guide.over) == (38, True)


async def test_a_pin_whose_listed_version_is_gone_is_not_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pin is listed, then its value is measured at the version listed. A pin rewritten
    in between can have no row left there: it is in neither the count nor the lists."""
    live = [_row(1, "a"), _row(2, "b")]
    _store(monkeypatch, rows=live, pinned=[(1, 80), (2, 80)], unmeasured=(2,), used={})
    out = await _status(sections=["primer", "unpin"])
    assert out.primer is not None and out.unpin is not None
    assert (out.primer.pinned, out.primer.pinned_tokens) == (1, 20)
    assert [i.memory_key for i in out.unpin.items] == ["a"]


async def test_the_primer_measures_the_guide_as_the_startup_context_shows_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The budget is spent by the guide's item in the startup context, which both build
    with `guide_item`: its head line and its escaped text, not the stored text alone."""
    guide = NamespaceGuideGetOutput(
        found=True,
        revision=7,
        content="Keys are <team>/<topic>.\nTags name the product.",
        summary="How this namespace is laid out",
        updated_by="human:ann",
    )
    item = context_layout.guide_item(7, " by=human:ann", guide.summary, guide.content)
    assert item.split("\n") == [
        "- [guide/7 by=human:ann] How this namespace is laid out",
        "  Keys are <team>/<topic>.",
        "  Tags name the product.",
    ]
    _store(monkeypatch, guide=guide)
    primer = (await _status(sections=["primer"])).primer
    assert primer is not None
    shown = context_layout.escape_data(item)
    assert "&lt;team&gt;" in shown
    assert primer.guide_tokens == context_layout._tokens_estimate(shown)
    assert primer.guide_tokens > context_layout._tokens_estimate(guide.content)


async def test_a_fact_served_often_is_a_pin_candidate_while_served_and_not_pinned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = [
        _row(1, "a"),
        _row(2, "b", "conflicted"),
        _row(3, "c", "proposed"),
        _row(4, "d"),
        _row(5, "e", "rejected"),
        _row(6, "f"),
    ]
    _store(
        monkeypatch,
        rows=live,
        # Row 4 is pinned already, row 6 was served on two days, and the namespace no
        # longer holds row 9.
        served=[(2, 7), (9, 6), (3, 5), (4, 4), (5, 4), (1, 3), (6, 2)],
        pinned=[(4, 40)],
    )
    pin = (await _status(sections=["pin"])).pin
    assert pin is not None and pin.unavailable == ""
    assert [(i.code, i.memory_key, i.count) for i in pin.items] == [
        ("served_often", "b", 7),
        ("served_often", "a", 3),
    ]
    cut = (await _status(sections=["pin"], limit=1)).pin
    assert cut is not None and [i.memory_key for i in cut.items] == ["b"]


def _pinnable(pin: Any) -> list[tuple[str, int, int | None, int | None]]:
    """Each pin candidate's key with its days, readers and sessions, in the order listed."""
    return [(i.memory_key, i.count, i.readers, i.sessions) for i in pin.items]


async def test_breadth_unread_keeps_the_day_candidates_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read record that cannot be counted hides the facts read by many readers: the
    section lists the day candidates, says what is missing and the answer is degraded.
    An empty list, or a failed op, would read as no broad fact."""
    live = [_row(1, "a"), _row(2, "b")]
    _store(monkeypatch, rows=live, served=[(1, 5), (2, 3)], broad=RuntimeError("refused"))
    degradations.begin()
    pin = (await _status(sections=["pin"])).pin
    assert pin is not None and pin.unavailable == ""
    assert _pinnable(pin) == [("a", 5, None, None), ("b", 3, None, None)]
    assert pin.partial is not None
    assert (pin.partial.code, pin.partial.title) == (
        "breadth_unread",
        "Facts read by many readers are not listed: the read record could not be counted",
    )
    assert [note.split(" (")[0] for note in degradations.current()] == [
        "curator.status: breadth_unread"
    ]


async def test_receipts_off_gives_null_readers_and_breadth_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deployment that keeps no read record chose it: no statement is sent for one,
    and the answer is not degraded."""
    live = [_row(1, "a"), _row(2, "b")]
    # The breadth read raises if it is made at all.
    _store(monkeypatch, rows=live, served=[(1, 4)], broad=AssertionError("statement sent"))
    monkeypatch.setattr(settings, "read_receipts_enabled", False)
    degradations.begin()
    pin = (await _status(sections=["pin"])).pin
    assert pin is not None and _pinnable(pin) == [("a", 4, None, None)]
    assert pin.partial is not None and pin.partial.code == codes.BREADTH_UNREAD
    assert degradations.current() == []


async def test_a_day_candidate_with_no_receipt_has_null_readers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Null is "not counted": a fact the read record holds no counted read of was not
    read by 0 readers. The section is whole, so it carries no `partial`."""
    live = [_row(1, "a"), _row(2, "b")]
    _store(monkeypatch, rows=live, served=[(1, 4), (2, 3)], broad=[("b", 1, 0)])
    pin = (await _status(sections=["pin"])).pin
    assert pin is not None and pin.partial is None
    assert _pinnable(pin) == [("a", 4, None, None), ("b", 3, 1, 0)]


async def test_a_breadth_candidate_takes_its_days_from_the_served_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = [_row(n, key) for n, key in enumerate("abcdef", start=1)]
    live.append(_row(7, "c", "conflicted"))
    _store(
        monkeypatch,
        rows=live,
        # Rows 1 and 2 are below the day rule; the log holds nothing for row 4.
        served=[(1, 2), (2, 1)],
        # `c` is held by two live rows, `d` was read by evaluations alone, `e` has two
        # readers and `f` is pinned.
        broad=[("a", 5, 9), ("c", 4, 4), ("d", 3, 0), ("f", 3, 3), ("b", 2, 2), ("e", 2, 1)],
        pinned=[(6, 40)],
    )
    pin = (await _status(sections=["pin"])).pin
    assert pin is not None and pin.partial is None
    assert _pinnable(pin) == [("a", 2, 5, 9), ("d", 0, 3, 0)]
    assert {i.code for i in pin.items} == {"served_often"}
    assert all(i.apply is not None and i.apply.op == "memory.pin" for i in pin.items)


async def test_candidates_are_ordered_by_days_then_readers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = [_row(n, key) for n, key in enumerate("abcdef", start=1)]
    _store(
        monkeypatch,
        rows=live,
        served=[(3, 5), (1, 3), (2, 3), (4, 3), (5, 3), (6, 1)],
        # `a` has no counted read: its null readers sort as 0, after `e` and before
        # nothing of its days. `b` and `d` tie and are listed by memory id.
        broad=[("f", 9, 9), ("b", 4, 1), ("d", 4, 2), ("e", 1, 1)],
    )
    pin = (await _status(sections=["pin"])).pin
    assert pin is not None
    assert _pinnable(pin) == [
        ("c", 5, None, None),
        ("b", 3, 4, 1),
        ("d", 3, 4, 2),
        ("e", 3, 1, 1),
        ("a", 3, None, None),
        ("f", 1, 9, 9),
    ]
    cut = (await _status(sections=["pin"], limit=2)).pin
    assert cut is not None and [i.memory_key for i in cut.items] == ["c", "b"]


@pytest.mark.parametrize("over", ["keys", "rows"])
async def test_more_broad_keys_than_the_scan_cap_say_breadth_unread(
    monkeypatch: pytest.MonkeyPatch, over: str
) -> None:
    """Past the scan cap the broad facts are a cut list, which would read as complete:
    the day candidates are known and shown, and the section says what it leaves out."""
    monkeypatch.setattr(store, "SCAN_CAP", 2)
    live = [_row(1, "a"), _row(2, "b"), _row(3, "c")]
    if over == "keys":
        broad = [("a", 5, 5), ("b", 4, 4), ("c", 3, 3)]
    else:
        # Two keys, and three live rows under them.
        live.append(_row(4, "b"))
        broad = [("a", 5, 5), ("b", 4, 4)]
    _store(monkeypatch, rows=live, served=[(3, 3)], broad=broad)
    degradations.begin()
    pin = (await _status(sections=["pin"])).pin
    assert pin is not None and pin.unavailable == ""
    assert _pinnable(pin) == [("c", 3, None, None)]
    assert pin.partial is not None and pin.partial.code == "breadth_unread"
    # Nothing failed: the read answered, with more than the section lists.
    assert degradations.current() == []
    _store(monkeypatch, rows=live[:3], served=[(3, 3)], broad=broad[:2])
    at = (await _status(sections=["pin"])).pin
    assert at is not None and at.partial is None
    assert _pinnable(at) == [("c", 3, None, None), ("a", 0, 5, 5), ("b", 0, 4, 4)]


def test_the_title_is_built_from_the_three_constants() -> None:
    assert (codes.PIN_MIN_DAYS, codes.PIN_WINDOW_DAYS, codes.PIN_MIN_READERS) == (3, 7, 3)
    assert codes.FINDING_TITLES[codes.SERVED_OFTEN] == (
        f"Served on {codes.PIN_MIN_DAYS} or more of the last {codes.PIN_WINDOW_DAYS} days, "
        f"or to {codes.PIN_MIN_READERS} or more readers in them; a pin stamps the fact "
        "with the person who pins it"
    )
    assert codes.FINDING_TITLES[codes.SERVED_OFTEN].startswith(
        "Served on 3 or more of the last 7 days, or to 3 or more readers in them; "
    )


def test_both_surfaces_print_the_servers_pin_window() -> None:
    """The command and the dashboard print "of 7 days" from a constant of their own:
    one that drifts from the server's states a window the count was not made over."""
    from loom import cli_curator

    assert cli_curator.PIN_WINDOW_DAYS == codes.PIN_WINDOW_DAYS
    page = Path(__file__).parents[2] / "frontend/src/views/admin/Curator.tsx"
    assert f"const PIN_WINDOW_DAYS = {codes.PIN_WINDOW_DAYS};" in page.read_text()


async def test_unpin_without_usage_labels_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Where no fact has a `used` label, a pin without one says nothing about its use:
    listing every pin as unused would tell the admin to unpin all of them."""
    live = [_row(1, "a"), _row(2, "b")]
    _store(monkeypatch, rows=live, pinned=[(1, 40), (2, 40)], labelled=False)
    out = await _status()
    assert out.unpin is not None and out.primer is not None
    assert (out.unpin.unavailable, out.unpin.items) == ("no_usage_labels", [])
    # The primer needs no label, and still counts the pins.
    assert (out.primer.pinned, out.primer.unavailable) == (2, "")
    _store(monkeypatch, rows=live, pinned=[(1, 40), (2, 40)], used={2: 1})
    labelled = (await _status(sections=["unpin"])).unpin
    assert labelled is not None and labelled.unavailable == ""
    assert [(i.code, i.memory_key, i.count) for i in labelled.items] == [("unused_pin", "a", 0)]


async def test_over_budget_pins_come_least_used_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """Six pins of 150 tokens against a budget of 500. The unused one is listed first;
    750 tokens are left, so the two least used follow, which leaves 450. The order is
    neither the keys' (a, b, c, d, e) nor the ids'."""
    live = [_row(n, key) for n, key in enumerate("abcdef", start=1)]
    _store(
        monkeypatch,
        rows=live,
        pinned=[(n, 600) for n in range(1, 7)],
        used={1: 9, 2: 2, 3: 7, 4: 1, 5: 5},
    )
    unpin = (await _status(sections=["unpin"])).unpin
    assert unpin is not None and unpin.unavailable == ""
    assert [(i.code, i.memory_key, i.count) for i in unpin.items] == [
        ("unused_pin", "f", 0),
        ("over_budget_pin", "d", 1),
        ("over_budget_pin", "b", 2),
    ]
    # Within the budget no used pin is listed, whatever its use.
    _store(monkeypatch, rows=live, pinned=[(1, 600), (2, 600), (3, 600)], used={1: 9, 2: 1})
    fits = (await _status(sections=["unpin"])).unpin
    assert fits is not None
    assert [(i.code, i.memory_key) for i in fits.items] == [("unused_pin", "c")]


def test_pins_of_equal_use_are_lifted_in_the_order_given() -> None:
    pins = [("b", 300, 2), ("a", 300, 2), ("c", 300, 1)]
    assert codes.over_budget(pins) == ["c", "b"]
    assert codes.over_budget(pins[:1]) == []


class _Statements:
    """A ClickHouse client that keeps each statement it is sent and answers no row."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.sent.append((sql, params or {}))
        return []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.sent.append((sql, params or {}))
        return None


async def test_the_usage_probe_reads_the_totals_table() -> None:
    """`loom.memory_usage_events` holds every event of the namespace and has no TTL: the
    probe reads the totals, one row a memory, and the read of the events is bounded to
    the pins and the window."""
    ch = _Statements()
    assert await store.usage_labelled(ORG, NS, ch=ch) is False  # type: ignore[arg-type]
    assert await store.used_since(ORG, NS, [_id(1)], days=30, ch=ch) == {}  # type: ignore[arg-type]
    (probe, probe_params), (window, window_params) = ch.sent
    assert "loom.memory_usage_totals" in probe and "memory_usage_events" not in probe
    assert "used_count != 0" in probe and "LIMIT 1" in probe
    assert probe_params == {"org": ORG, "ns": NS}
    assert "FROM loom.memory_usage_events" in window
    assert "ts >= now() - toIntervalDay({days:UInt32})" in window
    assert "memory_id IN {ids:Array(UUID)}" in window and "LIMIT" in window
    assert window_params == {"org": ORG, "ns": NS, "ids": [_id(1)], "days": 30, "lim": 1}
    # No pin: no statement at all.
    assert await store.used_since(ORG, NS, [], days=30, ch=ch) == {}  # type: ignore[arg-type]
    assert len(ch.sent) == 2


# ---------------------------------------------------------------- the scan cap


@pytest.mark.parametrize(
    "over",
    [
        {"harmed": [(1, 3), (2, 2), (3, 1)]},
        {"failed": [("a", 2), ("b", 1), ("c", 1)]},
    ],
    ids=["harm reports", "failed keys"],
)
async def test_a_section_at_its_scan_cap_says_too_large_and_the_rest_answers(
    monkeypatch: pytest.MonkeyPatch, over: dict[str, Any]
) -> None:
    monkeypatch.setattr(store, "SCAN_CAP", 2)
    live = [_row(1, "a"), _row(2, "b"), _row(3, "c"), _row(4, "d", "conflicted")]
    _store(
        monkeypatch,
        queue=(3, 9),
        filed=2,
        rows=live,
        tagged=[live[3]],
        links=[_link(1, "a", "src/app.py")],
        **over,
    )
    out = await _status()
    assert out.flagged is not None and out.stale is not None and out.proposals is not None
    # A cut list is never served as the whole one.
    assert (out.flagged.unavailable, out.flagged.items) == ("too_large", [])
    assert (out.proposals.pending, out.proposals.oldest_days, out.proposals.filed_7d) == (3, 9, 2)
    assert out.stale.unavailable == ""
    assert [(i.code, i.memory_key) for i in out.stale.items] == [
        ("stale_link", "a"),
        ("source_changed", "d"),
    ]


async def test_a_section_under_its_scan_cap_lists_every_finding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store, "SCAN_CAP", 2)
    _store(
        monkeypatch,
        harmed=[(1, 3), (2, 2)],
        failed=[("b", 2), ("a", 1)],
        rows=[_row(1, "a"), _row(2, "b")],
    )
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None and flagged.unavailable == ""
    assert [(i.code, i.memory_key, i.count) for i in flagged.items] == [
        ("harm_reported", "a", 3),
        ("harm_reported", "b", 2),
        ("graded_fails", "b", 2),
        ("graded_fails", "a", 1),
    ]


async def test_a_failed_key_more_identities_hold_than_the_scan_cap_says_too_large(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run names a key, and each agent, user and session that wrote the key holds a
    fact under it: one key can stand for more facts than the section reads."""
    monkeypatch.setattr(store, "SCAN_CAP", 2)
    holders = [_row(3, "a"), _row(1, "a"), _row(2, "a")]
    _store(monkeypatch, failed=[("a", 1)], rows=holders)
    over = (await _status(sections=["flagged"])).flagged
    assert over is not None and (over.unavailable, over.items) == ("too_large", [])
    _store(monkeypatch, failed=[("a", 1)], rows=holders[:2])
    at = (await _status(sections=["flagged"])).flagged
    assert at is not None and at.unavailable == ""
    # Every holder is listed, in one order on every call.
    assert [(i.memory_id, i.memory_key, i.count) for i in at.items] == [
        (_id(1), "a", 1),
        (_id(3), "a", 1),
    ]


async def test_pending_over_the_listing_cap_is_said_and_still_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(curator_status.settings, "memory_proposals_scan_cap", 5)
    _store(monkeypatch, queue=(5, 1))
    at = (await _status(sections=["proposals"])).proposals
    _store(monkeypatch, queue=(6, 1))
    over = (await _status(sections=["proposals"])).proposals
    assert at is not None and over is not None
    assert (at.pending, at.over_scan_cap) == (5, False)
    assert (over.pending, over.over_scan_cap, over.unavailable) == (6, True, "")


# ---------------------------------------------------------------- the findings


async def test_only_accepted_facts_are_flagged_and_limit_cuts_each_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = [
        _row(1, "a"),
        _row(2, "b", "conflicted"),
        _row(3, "c", "proposed"),
        _row(4, "d"),
        _row(5, "e"),
        _row(6, "f", "deleted"),
    ]
    _store(
        monkeypatch,
        # Row 6 was deleted since its report, and the namespace does not hold row 9.
        harmed=[(6, 9), (9, 8), (2, 7), (3, 6), (1, 5), (4, 4)],
        failed=[("e", 2), ("b", 1), ("c", 1)],
        rows=live,
        tagged=[live[0], live[1], live[3]],
        links=[_link(5, "e", "src/app.py", "App.run")],
    )
    out = await _status()
    assert out.flagged is not None and out.stale is not None
    assert [(i.code, i.memory_key, i.count) for i in out.flagged.items] == [
        ("harm_reported", "a", 5),
        ("harm_reported", "d", 4),
        ("graded_fails", "e", 2),
    ]
    # A conflicted fact with a stale source is still stale: its conflict is another list.
    assert [(i.code, i.memory_key, i.ref) for i in out.stale.items] == [
        ("stale_link", "e", "src/app.py::App.run"),
        ("source_changed", "a", ""),
        ("source_changed", "b", ""),
        ("source_changed", "d", ""),
    ]
    cut = await _status(limit=2)
    assert cut.flagged is not None and cut.stale is not None
    assert [i.memory_key for i in cut.flagged.items] == ["a", "d"]
    assert [i.memory_key for i in cut.stale.items] == ["e", "a"]


# ---------------------------------------------------------------- the open reports

# What an answer says of the open reports of a namespace with none.
NO_REPORTS = {
    "missing": 0,
    "incorrect": 0,
    "outdated": 0,
    "remove": 0,
    "oldest_at": None,
    "documents": [],
    "not_listed": 0,
    "unavailable": "",
}
FILED = datetime(2026, 1, 5, 9, 30, 0, 123000)
# What a reporter wrote, in each field of a report that holds words.
WORDS = "the reporter says the refund window is thirty days"
HANDBOOK = "kb://handbook/returns.md"


async def test_a_memory_with_an_open_report_is_flagged_problem_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the code, the title, the newest report's id, the count of open
    reports or the guarded write is missing from the finding, or when the open reports,
    removal requests included, are not counted by kind with the time the oldest was
    filed."""
    _store(
        monkeypatch,
        rows=[_row(1, "refund-window")],
        open_reports=(0, 1, 1),
        open_removals=2,
        oldest=FILED,
        targets=[_reported("refund-window", 2, "r-9")],
    )
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None and flagged.unavailable == ""
    (item,) = flagged.items
    assert item.model_dump(exclude={"apply"}) == {
        "memory_id": _id(1),
        "memory_key": "refund-window",
        "code": "problem_reported",
        "title": "Reported incorrect or outdated",
        "count": 2,
        "readers": None,
        "sessions": None,
        "ref": "r-9",
        "correction": None,
    }
    assert item.apply is not None and item.apply.op == "memory.update_by_id"
    assert item.apply.args == {"org": ORG, "memory_id": _id(1), "if_match_sha256": _sha(1)}
    assert flagged.reports is not None
    assert flagged.reports.model_dump() == NO_REPORTS | {
        "incorrect": 1,
        "outdated": 1,
        "remove": 2,
        "oldest_at": "2026-01-05T09:30:00.123Z",
    }


def _prepared(correction_id: str, opened_by: str = "process:curator") -> CorrectionLink:
    """A closed correction whose plan awaits review, as the correction read answers it."""
    return CorrectionLink(correction_id, "closed", "awaiting_review", "awaiting_review", opened_by)


async def test_a_reported_fact_carries_the_newest_correction_on_its_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the reported fact lacks the correction on its newest report, when a
    correction another opener made reads as the curator's, when a reported fact no
    correction names or a fact of another code carries one, or when the corrections are
    read in more than one call."""
    _store(
        monkeypatch,
        rows=[_row(1, "refund-window"), _row(2, "tone"), _row(3, "limit"), _row(4, "harmful")],
        harmed=[(4, 1)],
        open_reports=(0, 3, 0),
        targets=[
            _reported("refund-window", 1, "r-1"),
            _reported("tone", 1, "r-2"),
            _reported("limit", 1, "r-3"),
        ],
    )
    made = _correction_reads(
        monkeypatch,
        # A correction that names the report of no listed fact is not asked for.
        links={
            "r-1": _prepared("c-1"),
            "r-2": _prepared("c-2", "sa:desk-bot"),
            "r-9": _prepared("c-9"),
        },
    )
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None and flagged.corrections_unavailable is False
    assert made == [["r-1", "r-2", "r-3"]]
    served = {
        i.memory_key: None if i.correction is None else i.correction.model_dump()
        for i in flagged.items
    }
    plan = {"state": "closed", "result": "awaiting_review", "plan_state": "awaiting_review"}
    assert served == {
        "refund-window": {"correction_id": "c-1", **plan, "by_curator": True},
        "tone": {"correction_id": "c-2", **plan, "by_curator": False},
        "limit": None,
        "harmful": None,
    }


async def test_a_fleet_that_cannot_be_read_hides_no_correction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the correction read waits on the live replicas' schema versions: a
    fleet that cannot be read answers as not ready, and a link dropped there would read
    as a fact nobody prepared a correction for."""
    from server.auth import machines

    async def unread(ch: Any, migration: int) -> bool:
        return False

    _store(
        monkeypatch,
        rows=[_row(1, "refund-window")],
        open_reports=(0, 1, 0),
        targets=[_reported("refund-window", 1, "r-1")],
    )
    made = _correction_reads(monkeypatch, links={"r-1": _prepared("c-1")})
    monkeypatch.setattr(machines, "fleet_at", unread)
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None and flagged.corrections_unavailable is False
    assert [i.correction and i.correction.correction_id for i in flagged.items] == ["c-1"]
    assert made == [["r-1"]]


async def test_the_correction_read_is_skipped_without_a_reported_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a status that lists no reported fact reads a correction, when a
    section that was not asked for reads one, or when the scheduled pass's count of the
    sections reads one."""
    # A harmed fact and no reported one: the read is not made.
    _store(monkeypatch, rows=[_row(1, "harmful")], harmed=[(1, 2)])
    made = _correction_reads(monkeypatch, links={"r-1": _prepared("c-1")})
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None and [i.code for i in flagged.items] == ["harm_reported"]
    assert flagged.items[0].correction is None and flagged.corrections_unavailable is False
    assert made == []

    # A reported fact: the other sections alone, and the pass's count of every section.
    _store(
        monkeypatch,
        rows=[_row(1, "refund-window")],
        open_reports=(0, 1, 0),
        targets=[_reported("refund-window", 1, "r-1")],
    )
    made = _correction_reads(monkeypatch, links={"r-1": _prepared("c-1")})
    assert (await _status(sections=["stale", "pin"])).flagged is None
    counted = await curator_status.count_sections(ORG, NS, ("flagged",), 20)
    assert counted == {"flagged": (1, "")}
    assert made == []


async def test_a_failed_correction_read_serves_no_link_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a correction read that raises fails the status, leaves the section
    saying its links were read, or is not named in `degraded`."""
    _store(
        monkeypatch,
        rows=[_row(1, "refund-window")],
        open_reports=(0, 1, 0),
        targets=[_reported("refund-window", 1, "r-1")],
    )
    _correction_reads(monkeypatch, links=BackendUnavailableError("down"))
    degradations.begin()
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None and flagged.corrections_unavailable is True
    assert [(i.code, i.correction) for i in flagged.items] == [("problem_reported", None)]
    assert [note.split(" (")[0] for note in degradations.current()] == [
        "curator.status: corrections_unread"
    ]


async def test_a_report_on_one_user_s_row_flags_no_other_row_at_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key is held once by each identity that wrote it, and a report names one of
    them. Fails when the namespace's row at the key is listed for a report on a user's."""
    _store(
        monkeypatch,
        rows=[_row(1, "tone"), {**_row(2, "tone"), "user_id": "dana"}],
        open_reports=(0, 1, 0),
        targets=[_reported("tone", user="dana")],
    )
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None and flagged.reports is not None
    assert [(i.memory_id, i.code) for i in flagged.items] == [(_id(2), "problem_reported")]
    assert flagged.reports.not_listed == 0


async def test_a_mirrored_copy_is_counted_and_not_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the address of a document the namespace does not hold is in the
    answer, when a mirrored copy gives a row, or when either is not counted."""
    _store(
        monkeypatch,
        open_reports=(0, 2, 1),
        targets=[
            _reported(HANDBOOK, 2, "r-2", held=True),
            _reported("", ref="r-3", mirrored=True),
            _reported("kb://gone.md", ref="r-4", held=False),
        ],
    )
    out = await _status(sections=["flagged"])
    assert out.flagged is not None and out.flagged.reports is not None
    assert out.flagged.reports.model_dump() == NO_REPORTS | {
        "incorrect": 2,
        "outdated": 1,
        "documents": [{"source_uri": HANDBOOK, "count": 2, "ref": "r-2"}],
        "not_listed": 2,
    }
    assert out.flagged.items == []
    served = out.model_dump_json()
    assert "kb://gone.md" not in served and "r-3" not in served and "r-4" not in served


async def test_a_conflicted_target_is_counted_and_not_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a reported fact that is in a conflict, is a proposal, was deleted or
    is gone is an item, or when `not_listed` does not count it."""
    _store(
        monkeypatch,
        rows=[
            _row(1, "a"),
            _row(2, "b", "conflicted"),
            _row(3, "c", "proposed"),
            _row(4, "d", "deleted"),
        ],
        open_reports=(0, 5, 0),
        targets=[_reported(key, ref=f"r-{key}") for key in "abcde"],
    )
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None and flagged.reports is not None
    assert [(i.memory_key, i.ref) for i in flagged.items] == [("a", "r-a")]
    assert flagged.reports.not_listed == 4


async def test_reported_facts_lead_the_flagged_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """A harm report and a failed run never age out. Fails when one precedes a reported
    fact, when the reported facts are not most reports first, or when `limit` cuts a
    reported fact before a harm report."""
    live = [_row(n, key) for n, key in enumerate("abcd", start=1)]

    def answered() -> None:
        _store(
            monkeypatch,
            rows=live,
            harmed=[(1, 9)],
            failed=[("b", 3)],
            open_reports=(0, 3, 0),
            targets=[_reported("c", 2, "r-2"), _reported("d", 1, "r-1")],
        )

    answered()
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None
    assert [(i.code, i.memory_key, i.count) for i in flagged.items] == [
        ("problem_reported", "c", 2),
        ("problem_reported", "d", 1),
        ("harm_reported", "a", 9),
        ("graded_fails", "b", 3),
    ]
    answered()
    cut = (await _status(sections=["flagged"], limit=3)).flagged
    assert cut is not None and [i.memory_key for i in cut.items] == ["c", "d", "a"]
    # The documents are cut at the limit too, and a cut one is not "not listed".
    _store(
        monkeypatch,
        open_reports=(0, 3, 0),
        targets=[_reported(f"kb://{n}.md", 3 - n, f"r-{n}", held=True) for n in range(3)],
    )
    two = (await _status(sections=["flagged"], limit=2)).flagged
    assert two is not None and two.reports is not None
    assert [d.source_uri for d in two.reports.documents] == ["kb://0.md", "kb://1.md"]
    assert two.reports.not_listed == 0


async def test_too_many_reported_targets_keep_the_other_findings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when one target over the cap lists a part of the reported facts, drops the
    counts by kind, reads a memory for them, or loses a harm or failed-run item."""
    monkeypatch.setattr(store, "SCAN_CAP", 2)
    reads = _store(
        monkeypatch,
        rows=[_row(n, key) for n, key in enumerate("abc", start=1)],
        harmed=[(1, 4)],
        failed=[("b", 1)],
        open_reports=(1, 2, 1),
        oldest=FILED,
        targets=[
            _reported("a"),
            _reported("c"),
            _reported(HANDBOOK, held=True),
        ],
    )
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None and flagged.reports is not None
    assert flagged.reports.model_dump() == NO_REPORTS | {
        "missing": 1,
        "incorrect": 2,
        "outdated": 1,
        "oldest_at": "2026-01-05T09:30:00.123Z",
        "unavailable": "too_large",
    }
    assert flagged.unavailable == ""
    assert [(i.code, i.memory_key) for i in flagged.items] == [
        ("harm_reported", "a"),
        ("graded_fails", "b"),
    ]
    assert sorted(reads) == ["counts", "targets"]


async def test_a_flagged_section_over_its_scan_cap_still_serves_the_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a section that lists nothing because its harm reports pass the scan
    cap loses the open reports' counts or the reported document, or lists a reported
    fact beside `too_large`: a list is whole or absent."""
    _store(
        monkeypatch,
        rows=[_row(1, "a")],
        harmed=[(n, 1) for n in range(1, store.SCAN_CAP + 2)],
        open_reports=(0, 4, 0),
        targets=[_reported(HANDBOOK, 3, "r-3", held=True), _reported("a", 1, "r-1")],
    )
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None and flagged.reports is not None
    assert (flagged.unavailable, flagged.items) == ("too_large", [])
    assert flagged.reports.model_dump() == NO_REPORTS | {
        "incorrect": 4,
        "documents": [{"source_uri": HANDBOOK, "count": 3, "ref": "r-3"}],
    }


@pytest.mark.parametrize("unread", ["open_reports", "targets"])
async def test_an_unreadable_report_table_keeps_the_other_findings(
    monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    """Fails when a report read that raises fails the status, loses the harm or
    failed-run items, fills a count from the read that answered, or is not named in
    `degraded`: zeros would read as no open report."""
    answers: dict[str, Any] = {"open_reports": (3, 2, 1), "targets": [_reported("a", 2)]}
    answers[unread] = BackendUnavailableError("the report table did not answer")
    _store(
        monkeypatch,
        rows=[_row(1, "a"), _row(2, "b")],
        harmed=[(1, 4)],
        failed=[("b", 1)],
        oldest=FILED,
        **answers,
    )
    degradations.begin()
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None and flagged.reports is not None
    assert flagged.reports.model_dump() == NO_REPORTS | {"unavailable": "unreadable"}
    assert flagged.unavailable == ""
    assert [(i.code, i.memory_key) for i in flagged.items] == [
        ("harm_reported", "a"),
        ("graded_fails", "b"),
    ]
    assert [note.split(" (")[0] for note in degradations.current()] == [
        "curator.status: reports_unread"
    ]


def _report(report_id: str, kind: str, state: str = "open", **kw: Any) -> str:
    """One version of a report on the memory row or the document at `target`, WORDS in
    each of its fields that hold a person's words."""
    cols = {
        "org": kw.get("org", ORG),
        "namespace": kw.get("ns", NS),
        "agent": kw.get("agent", "writer"),
        "user_id": kw.get("user", "-"),
        "session_id": kw.get("session", "-"),
        "report_id": report_id,
        "kind": kind,
        "state": state,
        "target_kind": kw.get("target_kind", "memory"),
        "target_key": kw.get("target", "refund-window"),
        "target_copy": kw.get("copy", ""),
        "problem": WORDS,
        "suggested_correction": WORDS,
        "reason": WORDS,
        "reporter": kw.get("reporter", "human:alice"),
    }
    values = ", ".join(f"'{v}'" for v in cols.values())
    return (
        f"INSERT INTO loom.knowledge_reports ({', '.join(cols)}, version, created_at) VALUES "
        f"({values}, {kw.get('version', 1)}, now64(3) - toIntervalMinute({kw.get('age_min', 0)}))"
    )


class _Reports:
    """The report table on clickhouse-local, with each statement sent to it."""

    def __init__(self, *setup: str) -> None:
        self.ch = LocalCH(ddl("knowledge_reports"), *setup)
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.sent.append((sql, dict(params or {})))
        rows = await self.ch.query_all(sql, params)
        # The server's client answers a time as a datetime; clickhouse-local as text.
        return [
            r | {"oldest_at": datetime.fromisoformat(r["oldest_at"])} if r.get("oldest_at") else r
            for r in rows
        ]


def _knowledge_reads(
    monkeypatch: pytest.MonkeyPatch, reports: _Reports, held: tuple[str, ...] = ()
) -> None:
    """Put the knowledge plane's two report reads back over `reports`, after `_store`:
    the statements run, and the namespace holds a document at each address of `held`."""
    from server.knowledge.app import report_counts
    from server.knowledge.store import reports as reports_store

    async def known_uris(org: str, ns: str, source_uris: list[str]) -> set[str]:
        assert (org, ns) == (ORG, NS)
        return set(source_uris) & set(held)

    monkeypatch.setattr(reports_store, "_default_client", lambda: reports)
    monkeypatch.setattr(report_counts.documents_store, "known_uris", known_uris)
    monkeypatch.setattr(curator_status, "open_report_counts", report_counts.open_report_counts)
    monkeypatch.setattr(curator_status, "reported_targets", report_counts.reported_targets)


@needs_clickhouse
async def test_a_resolved_or_dismissed_report_flags_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a report in a final state is counted or its fact is listed, or when a
    report that was taken or waits for evidence is not."""
    reports = _Reports(
        _report("r1", "incorrect", target="a", age_min=9),
        _report("r2", "outdated", "taken", target="a"),
        _report("r3", "incorrect", "needs_evidence", target="b"),
        # Each of these was open, and its newest version is final.
        _report("r4", "incorrect", target="c"),
        _report("r4", "incorrect", "resolved", target="c", version=2),
        _report("r5", "outdated", target="d"),
        _report("r5", "outdated", "dismissed", target="d", version=2),
        # Another namespace's and another org's report on the same key.
        _report("r6", "incorrect", target="a", ns="other"),
        _report("r7", "incorrect", target="a", org="other"),
    )
    _store(monkeypatch, rows=[_row(n, key) for n, key in enumerate("abcd", start=1)])
    _knowledge_reads(monkeypatch, reports)
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None and flagged.reports is not None
    assert [(i.memory_key, i.count, i.ref) for i in flagged.items] == [
        ("a", 2, "r2"),
        ("b", 1, "r3"),
    ]
    counted = flagged.reports.model_dump()
    # The oldest open report is r1, filed nine minutes before the others.
    filed = datetime.fromisoformat(str(counted["oldest_at"]))
    assert 8 * 60 < (datetime.now(UTC) - filed).total_seconds() < 15 * 60
    assert counted == NO_REPORTS | {
        "incorrect": 2,
        "outdated": 1,
        "oldest_at": counted["oldest_at"],
    }


@needs_clickhouse
async def test_a_missing_report_is_counted_and_flags_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a report of missing knowledge that names a fact lists the fact, or is
    left out of the count by kind."""
    reports = _Reports(
        _report("r1", "missing", target="a"),
        _report("r2", "missing", target_kind="", target=""),
    )
    _store(monkeypatch, rows=[_row(1, "a")])
    _knowledge_reads(monkeypatch, reports)
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None and flagged.reports is not None
    assert flagged.items == []
    assert (flagged.reports.missing, flagged.reports.not_listed) == (2, 0)
    assert (flagged.reports.incorrect, flagged.reports.outdated) == (0, 0)


@needs_clickhouse
async def test_a_reported_document_is_listed_once_with_no_apply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A report on a document stores its reporter's identity. Fails when three reporters
    in three sessions give the document more than one row, when its count is not their
    three reports, or when a finding, which carries a write, stands for the document."""
    reports = _Reports(
        *[
            _report(
                f"r{n}",
                "outdated",
                target_kind="document",
                target=HANDBOOK,
                agent=f"agent-{n}",
                user=f"user-{n}",
                session=f"session-{n}",
                age_min=9 - n,
            )
            for n in range(1, 4)
        ]
    )
    _store(monkeypatch)
    _knowledge_reads(monkeypatch, reports, held=(HANDBOOK,))
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None and flagged.reports is not None
    assert flagged.items == []
    assert [d.model_dump() for d in flagged.reports.documents] == [
        {"source_uri": HANDBOOK, "count": 3, "ref": "r3"}
    ]
    assert (flagged.reports.outdated, flagged.reports.not_listed) == (3, 0)


@needs_clickhouse
async def test_a_finding_carries_no_word_of_a_report(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when what a reporter wrote in `problem`, `suggested_correction` or `reason`
    is in the answer, in what a pass stores of the section or in the command's lines."""
    from loom import cli_curator

    reports = _Reports(
        _report("r1", "incorrect", target="a"),
        _report("r2", "outdated", target_kind="document", target=HANDBOOK),
    )
    _store(monkeypatch, rows=[_row(1, "a")])
    _knowledge_reads(monkeypatch, reports, held=(HANDBOOK,))
    out = await _status(sections=["flagged"])
    assert out.flagged is not None and out.flagged.reports is not None
    assert [i.ref for i in out.flagged.items] == ["r1"]
    assert [d.ref for d in out.flagged.reports.documents] == ["r2"]
    counted = await curator_status.count_sections(ORG, NS, ("flagged",), 20)
    stored = run._dumps(
        worker._metadata(codes.OUTCOME_OK, {k: n for k, (n, _) in counted.items()}, {}, 0.0)
    )
    printed = cli_curator.render(out.model_dump(), "loom curator status", NS)
    assert "Reported document (1)" in printed and "(report r1)" in printed
    for text in (out.model_dump_json(), stored, printed):
        assert WORDS not in text and "refund window is" not in text
    # The pass row holds numbers alone: no report id, key or address.
    assert not any(word in stored for word in ("r1", "r2", HANDBOOK))
    # Neither statement selects a column that holds a person's words.
    assert len(reports.sent) == 4 and all("*" not in sql for sql, _ in reports.sent)
    assert not any(
        column in sql
        for sql, _ in reports.sent
        for column in ("problem", "suggested_correction", "reason", "evidence")
    )


@needs_clickhouse
async def test_status_over_the_scan_cap_of_reported_targets_stays_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace with one reported fact over the scan cap sends a read of
    `loom.memory` for them, more than the count and one target statement, or a target
    statement with no `LIMIT`."""
    over = store.SCAN_CAP + 1
    reports = _Reports(
        "INSERT INTO loom.knowledge_reports (org, namespace, agent, report_id, version, kind,"
        " state, target_kind, target_key, problem, reporter, created_at)"
        f" SELECT '{ORG}', '{NS}', 'writer', concat('r', toString(number)), 1, 'incorrect',"
        " 'open', 'memory', concat('k', toString(number)), 'p', 'human:alice', now64(3)"
        f" FROM numbers({over})"
    )
    reads = _store(monkeypatch, rows=[_row(1, "k1")])
    _knowledge_reads(monkeypatch, reports)
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None and flagged.reports is not None
    assert (flagged.reports.incorrect, flagged.reports.unavailable) == (over, "too_large")
    assert (flagged.items, flagged.reports.documents) == ([], [])
    # No memory is read for the reported facts, and no document is looked up.
    assert reads == []
    count, target = sorted(reports.sent, key=lambda sent: "GROUP BY" in sent[0])
    assert len(reports.sent) == 2 and "GROUP BY" not in count[0]
    assert "LIMIT {n:UInt32}" in target[0] and target[1]["n"] == over


@needs_clickhouse
async def test_reported_rows_are_read_by_identity_inside_the_namespace_and_the_statuses() -> None:
    """Fails when the read returns another identity's row at a reported key, a row of
    another namespace, a conflicted, proposed or deleted row, or a value or a hash."""
    ch = LocalCH(
        ddl("memory"),
        _fact(1, "a"),
        _fact(2, "a", user="dana"),
        _fact(3, "a", agent="other-writer"),
        _fact(4, "b", "conflicted"),
        _fact(5, "c", "proposed"),
        _fact(6, "d"),
        _fact(6, "d", version=2, deleted=True),
        _fact(7, "a", ns="other", user="erin"),
        _fact(8, "e"),
    )
    wanted = [
        ("writer", "dana", "-", "a"),
        ("writer", "-", "-", "b"),
        ("writer", "-", "-", "c"),
        ("writer", "-", "-", "d"),
        ("writer", "erin", "-", "a"),
        ("writer", "-", "-", "e"),
        ("writer", "-", "-", "e"),
        ("writer", "-", "-", "nothing-here"),
    ]
    rows = await store.rows_by_identity(ORG, NS, wanted, statuses=("active",), ch=ch)
    assert sorted(rows, key=lambda r: r["id"]) == [
        {"id": _id(2), "memory_key": "a", "agent": "writer", "user_id": "dana", "session_id": "-"},
        {"id": _id(8), "memory_key": "e", "agent": "writer", "user_id": "-", "session_id": "-"},
    ]
    served = await store.rows_by_identity(ORG, NS, wanted, statuses=("active", "conflicted"), ch=ch)
    assert sorted(r["id"] for r in served) == [_id(2), _id(4), _id(8)]
    # No identity, no statement.
    assert await store.rows_by_identity(ORG, NS, [], statuses=("active",), ch=None) == []


# ---------------------------------------------------------------- a cited document


def test_a_changed_hash_is_source_changed_and_no_head_is_source_gone() -> None:
    """Fails when the rule answers another code, or lists a head whose hash equals the
    reference's."""
    assert codes.citation_state(_sha(1), _sha(1)) == ""
    assert codes.citation_state(_sha(1), _sha(2)) == "source_changed"
    # A head stored without a hash differs from every reference.
    assert codes.citation_state(_sha(1), "") == "source_changed"
    assert codes.citation_state(_sha(1), None) == "source_gone"
    # A reference without the document's hash is not judged, whatever the head.
    assert [codes.citation_state("", head) for head in (None, "", _sha(2))] == ["", "", ""]
    assert (codes.SOURCE_CHANGED, codes.SOURCE_GONE) == ("source_changed", "source_gone")
    assert codes.document_ref("handbook/returns") == "document:handbook/returns"


async def test_the_citing_facts_are_judged_against_the_heads_newest_write_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a fact whose document holds the cited hash is listed, a deleted or
    absent head is not `source_gone`, a fact is listed twice, or the finding names
    another reference than the first stale one in stored order."""
    kept, changed, deleted = "docs/kept", "docs/changed", "docs/deleted"
    _store(
        monkeypatch,
        citing=[
            _cites(1, (kept, _sha(1)), version=9),
            _cites(2, (changed, _sha(2)), version=8),
            _cites(3, (deleted, _sha(3)), version=7),
            _cites(4, ("docs/erased", _sha(4)), version=6),
            # The first stale reference in stored order names the finding, once.
            _cites(5, (kept, _sha(1)), (deleted, _sha(3)), (changed, _sha(2)), version=5),
            # A `cited` row whose stored references name no document to compare.
            _cites(6, version=4),
        ],
        heads={
            kept: HeadState(3, _sha(1), False),
            changed: HeadState(3, _sha(9), False),
            # A deleted head is no live head, though it stores the cited hash.
            deleted: HeadState(3, _sha(3), True),
        },
    )
    findings, cut = await curator_citing.stale_citing(ORG, NS, store.SCAN_CAP)
    assert cut is False
    assert [(f.memory_id, f.code, f.ref) for f in findings] == [
        (_id(2), "source_changed", "document:docs/changed"),
        (_id(3), "source_gone", "document:docs/deleted"),
        (_id(4), "source_gone", "document:docs/erased"),
        (_id(5), "source_gone", "document:docs/deleted"),
    ]


async def test_a_decision_kept_after_its_document_left_is_listed_source_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a decision whose lineage edge is kept is not listed `source_gone`
    under its document, named with its namespace when that is another, or when a fact
    already listed for its citation is listed twice."""
    _store(
        monkeypatch,
        citing=[_cites(3, ("docs/deleted", _sha(3)), version=7)],
        heads={"docs/deleted": HeadState(3, _sha(3), True)},
        kept=[
            _kept(_id(8), "meetings/standup.md"),
            _kept(_id(3), "docs/deleted"),
            _kept(_id(9), "design/cache.md", doc_namespace="design-docs"),
        ],
    )
    findings, cut = await curator_citing.stale_citing(ORG, NS, store.SCAN_CAP)
    assert cut is False
    assert [(f.memory_id, f.code, f.ref) for f in findings] == [
        (_id(3), "source_gone", "document:docs/deleted"),
        (_id(8), "source_gone", "document:meetings/standup.md"),
        (_id(9), "source_gone", "knowledge:design-docs/design/cache.md"),
    ]


def _kept(memory_id: str, source_uri: str, doc_namespace: str = NS) -> SimpleNamespace:
    """A kept lineage edge as `kept_edges` reads it, of the fields the citing check reads."""
    return SimpleNamespace(memory_id=memory_id, source_uri=source_uri, doc_namespace=doc_namespace)


async def test_kept_edges_past_the_cap_cut_the_citing_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when more kept edges than the cap answer a list read as whole."""
    _store(
        monkeypatch,
        kept=[_kept(_id(i), f"d{i}.md") for i in range(1, 4)],
    )
    findings, cut = await curator_citing.stale_citing(ORG, NS, 2)
    assert cut is True
    assert [f.memory_id for f in findings] == [_id(1), _id(2)]


async def test_an_unread_lineage_fails_the_citing_read(monkeypatch: pytest.MonkeyPatch) -> None:
    _store(monkeypatch, kept=ConnectionError("the store did not answer"))
    with pytest.raises(ConnectionError):
        await curator_citing.stale_citing(ORG, NS, store.SCAN_CAP)


async def test_a_definition_whose_source_value_names_no_document_is_not_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a definition whose source is a gap id or a query group is listed, a
    definition written after its document's head is listed, a deleted head included,
    or one whose document was written again or deleted since is not."""
    _store(
        monkeypatch,
        citing=[
            # Written after the document was deleted: the newer row, so not listed.
            _defined_from(5, "docs/deleted", 70),
            _defined_from(1, "gap-00000000", 50),
            _defined_from(2, "docs/glossary", 50),
            _defined_from(3, "docs/rewritten", 50),
            _defined_from(4, "docs/deleted", 50),
        ],
        heads={
            "docs/glossary": HeadState(40, _sha(1), False),
            "docs/rewritten": HeadState(60, _sha(2), False),
            "docs/deleted": HeadState(60, _sha(3), True),
        },
    )
    findings, cut = await curator_citing.stale_citing(ORG, NS, store.SCAN_CAP)
    assert cut is False
    assert [(f.memory_id, f.code, f.ref) for f in findings] == [
        (_id(3), "source_changed", "document:docs/rewritten"),
        (_id(4), "source_gone", "document:docs/deleted"),
    ]


async def test_a_namespace_with_no_citing_fact_reads_no_evidence_and_no_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the empty case issues more than the locate: the fake head read
    refuses a call without keys, and the fake evidence read is not reached."""
    _store(monkeypatch)

    async def unreached(*_: Any, **__: Any) -> Any:
        raise AssertionError("no head is read")

    monkeypatch.setattr(curator_citing, "head_states", unreached)
    assert await curator_citing.stale_citing(ORG, NS, store.SCAN_CAP) == ([], False)


async def test_a_fact_tagged_and_citing_is_listed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a fact the tag lists as `source_changed` is listed a second time for
    its cited document, or the citing facts are not after the two existing kinds."""
    live = [_row(1, "a"), _row(2, "b"), _row(3, "c"), _row(4, "d")]
    _store(
        monkeypatch,
        rows=live,
        links=[_link(1, "a", "src/app.py")],
        tagged=[live[1]],
        citing=[
            _cites(2, ("docs/changed", _sha(2)), version=9),
            _cites(3, ("docs/changed", _sha(2)), version=8),
            _cites(4, ("docs/gone", _sha(4)), version=7),
        ],
        heads={"docs/changed": HeadState(3, _sha(9), False)},
    )
    stale = (await _status(sections=["stale"])).stale
    assert stale is not None and stale.citing_unavailable == ""
    assert [(i.memory_key, i.code, i.title, i.ref) for i in stale.items] == [
        ("a", "stale_link", "Linked code changed", "src/app.py"),
        ("b", "source_changed", "Source document changed", ""),
        ("c", "source_changed", "Source document changed", "document:docs/changed"),
        ("d", "source_gone", "Source document gone", "document:docs/gone"),
    ]
    # The write a stale fact carries: the fact's id and the hash the report read.
    for n, item in zip((1, 2, 3, 4), stale.items, strict=True):
        assert item.apply is not None and item.apply.op == "memory.update_by_id"
        assert item.apply.args == {"org": ORG, "memory_id": _id(n), "if_match_sha256": _sha(n)}
    # The section is cut at `limit`, as before.
    cut = (await _status(sections=["stale"], limit=3)).stale
    assert cut is not None and [i.memory_key for i in cut.items] == ["a", "b", "c"]


async def test_a_failed_head_read_is_not_nothing_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails unless a head read that raises is served as `citing_unavailable:
    unavailable`, the two existing kinds keep their items and the failure is noted."""
    live = [_row(1, "a"), _row(2, "b"), _row(3, "c")]
    _store(
        monkeypatch,
        rows=live,
        links=[_link(1, "a", "src/app.py")],
        tagged=[live[1]],
        citing=[_cites(3, ("docs/changed", _sha(3)))],
        heads=BackendUnavailableError("the store did not answer"),
    )
    degradations.begin()
    out = await _status()
    assert out.stale is not None
    assert (out.stale.unavailable, out.stale.citing_unavailable) == ("", "unavailable")
    assert [(i.memory_key, i.code) for i in out.stale.items] == [
        ("a", "stale_link"),
        ("b", "source_changed"),
    ]
    assert [note.split(" (")[0] for note in degradations.current()] == [
        "curator.status: citing_unread"
    ]
    # No other section carries the code.
    for other in (out.flagged, out.pin, out.unpin):
        assert other is not None and other.citing_unavailable == ""
    # A scheduled pass counts what the section lists.
    counted = await curator_status.count_sections(ORG, NS, ["stale"], 20)
    assert counted == {"stale": (2, "")}


async def test_past_the_scan_cap_no_citing_fact_is_listed_and_the_section_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when more citing facts than the scan cap are served as a cut list, when the
    locate asks for more than one row over the cap, or when the two existing kinds lose
    their items."""
    monkeypatch.setattr(store, "SCAN_CAP", 2)
    live = [_row(n, key) for n, key in enumerate("abcde", start=1)]
    citing = [_cites(n, ("docs/gone", _sha(n)), version=9 - n) for n in (3, 4, 5)]
    _store(
        monkeypatch, rows=live, links=[_link(1, "a", "src/app.py")], tagged=[live[1]], citing=citing
    )
    findings, cut = await curator_citing.stale_citing(ORG, NS, store.SCAN_CAP)
    # The newest `cap` are judged, and the answer says they are not all.
    assert cut is True and [f.memory_id for f in findings] == [_id(3), _id(4)]
    stale = (await _status(sections=["stale"])).stale
    assert stale is not None
    assert (stale.unavailable, stale.citing_unavailable) == ("", "too_large")
    assert [(i.memory_key, i.code) for i in stale.items] == [
        ("a", "stale_link"),
        ("b", "source_changed"),
    ]
    # At the cap nothing is cut.
    _store(monkeypatch, rows=live, citing=citing[:2])
    whole = (await _status(sections=["stale"])).stale
    assert whole is not None and whole.citing_unavailable == ""
    assert [i.memory_key for i in whole.items] == ["c", "d"]


def _cited_fact(n: int, evidence: str, **kw: Any) -> str:
    """One version of a memory row with a grade and a stored `evidence`."""
    cols = {
        "org": f"'{ORG}'",
        "namespace": f"'{kw.get('ns', NS)}'",
        "agent": "'writer'",
        "user_id": f"'{kw.get('user_id', '-')}'",
        "session_id": f"'{kw.get('session_id', '-')}'",
        "memory_key": f"'k{n}'",
        "memory_type": f"'{kw.get('memory_type', 'semantic')}'",
        "value": f"'{VALUE}'",
        "version": str(kw.get("version", n)),
        "status": f"'{kw.get('status', 'active')}'",
        "memory_id": f"'{_id(n)}'",
        "grounding": f"'{kw.get('grounding', 'cited')}'",
        "evidence": "'" + evidence.replace("\\", "\\\\").replace("'", "\\'") + "'",
        "source_resource_id": f"'{kw.get('source', '')}'",
        "tombstoned_at": "now()" if kw.get("deleted") else "NULL",
    }
    return f"INSERT INTO loom.memory ({', '.join(cols)}) VALUES ({', '.join(cols.values())})"


def _document(uri: str, *, ns: str = NS, deleted: bool = False) -> str:
    """A document row of the org at the address `uri`."""
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, "
        f"superseded_at) VALUES ('{ORG}', '{ns}', '{uri}', 'text', 1, "
        f"{'now()' if deleted else 'NULL'})"
    )


def _reference(key: str, **over: Any) -> dict[str, Any]:
    """A stored reference to a document, with the document row's hash."""
    ref = {"kind": "document", "key": key, "version": 3, "sha256": _sha(7), "recheck": []}
    return {**ref, "doc_sha256": _sha(8), **over}


def _stored(*references: dict[str, Any]) -> str:
    return json.dumps({"citations": list(references)}, sort_keys=True, separators=(",", ":"))


@needs_clickhouse
async def test_a_reference_without_a_document_hash_is_not_judged() -> None:
    """Fails when the evidence read returns a reference that has no document hash, is
    of another kind or names another namespace, loses the stored order, or reads a
    value that is not the stored shape."""
    ch = LocalCH(
        *MEMORY,
        _cited_fact(
            1,
            _stored(
                _reference("docs/unhashed", doc_sha256=""),
                _reference("docs/second", namespace=NS),
                _reference("https://example.test/page", kind="web"),
                _reference("docs/elsewhere", namespace="other"),
                _reference("docs/first", doc_sha256=_sha(9)),
            ),
        ),
        # A pointer stored before a reference held the document's hash.
        _cited_fact(
            2, _stored({k: v for k, v in _reference("docs/old").items() if k != "doc_sha256"})
        ),
        # A transcript quote, another shape and a value over the bound hold no reference.
        _cited_fact(3, "the returns window is 30 days"),
        _cited_fact(4, json.dumps({"citations": "docs/first"})),
        _cited_fact(5, _stored(*[_reference(f"docs/{'x' * 400}{i}") for i in range(40)])),
        # Another namespace's row under an id the namespace asks for.
        _cited_fact(6, _stored(_reference("docs/first")), ns="other"),
    )
    rows = [{"id": _id(n), "version": n} for n in range(1, 7)]
    assert await store.cited_evidence(ORG, NS, rows, ch=ch) == {
        _id(1): [("docs/second", _sha(8)), ("docs/first", _sha(9))],
        _id(2): [],
        _id(3): [],
        _id(4): [],
        _id(5): [],
    }
    # A version the table does not hold is not read, and no row asks nothing.
    gone = [{"id": _id(1), "version": 70}]
    assert await store.cited_evidence(ORG, NS, gone, ch=ch) == {}
    assert await store.cited_evidence(ORG, NS, [], ch=ch) == {}


@needs_clickhouse
async def test_the_locate_lists_the_served_namespace_wide_citing_facts_newest_first() -> None:
    """Fails when the locate lists a fact of one user or session, a deleted, proposed
    or rejected one, a row of another grade that is no definition with a source, a
    definition whose source is no document's address in its namespace, or another
    namespace's row, or when it orders by anything but the newest write."""
    ch = LocalCH(
        *MEMORY,
        ddl("documents"),
        _document("docs/b"),
        # A deleted document is still an address: its head decides what is listed.
        _document("docs/deleted", deleted=True),
        _document("docs/elsewhere", ns="other"),
        _cited_fact(1, _stored(_reference("docs/a")), version=10),
        _cited_fact(2, "", grounding="", memory_type="definition", source="docs/b", version=30),
        _cited_fact(3, _stored(_reference("docs/a")), status="conflicted", version=20),
        # Not judged: a user's and a session's fact, a deleted one, a proposal.
        _cited_fact(4, _stored(_reference("docs/a")), user_id="u1"),
        _cited_fact(5, _stored(_reference("docs/a")), session_id="s1"),
        _cited_fact(6, _stored(_reference("docs/a")), deleted=True),
        _cited_fact(7, _stored(_reference("docs/a")), status="proposed"),
        # A quoted fact, a definition without a source, a fact that names a source.
        _cited_fact(8, "a quote", grounding="verbatim", source="docs/a"),
        _cited_fact(9, "", grounding="", memory_type="definition"),
        _cited_fact(11, _stored(_reference("docs/a")), ns="other"),
        # Revised since: the live version is no longer `cited`.
        _cited_fact(12, _stored(_reference("docs/a")), version=1),
        _cited_fact(12, "", grounding="", version=2),
        # Definitions whose source is a gap id, or an address only another namespace holds.
        _cited_fact(13, "", grounding="", memory_type="definition", source="gap-00000000"),
        _cited_fact(14, "", grounding="", memory_type="definition", source="docs/elsewhere"),
        _cited_fact(15, "", grounding="", memory_type="definition", source="docs/deleted"),
    )
    served = ("active", "conflicted")
    rows = await store.citing_rows(ORG, NS, statuses=served, limit=10, ch=ch)
    assert [(r["id"], int(r["version"]), r["grounding"], r["memory_type"]) for r in rows] == [
        (_id(2), 30, "", "definition"),
        (_id(3), 20, "cited", "semantic"),
        (_id(15), 15, "", "definition"),
        (_id(1), 10, "cited", "semantic"),
    ]
    assert [rows[0]["source_resource_id"], rows[2]["source_resource_id"]] == [
        "docs/b",
        "docs/deleted",
    ]
    assert len(await store.citing_rows(ORG, NS, statuses=served, limit=2, ch=ch)) == 2


async def _one_finding_per_code(monkeypatch: pytest.MonkeyPatch) -> list[CuratorFinding]:
    """The report's findings for a namespace that holds one fact for each code, in the
    order the report lists them: rows 9, 1, 2, 4, 3, 8, 5, 6 and 7. Row 5 is served
    often, row 6 is a pin nobody used, row 7 a used pin larger than the pinned budget,
    row 8 cites a document that is gone and row 9 has an open report."""
    live = [_row(n, key) for n, key in enumerate("abcdefghi", start=1)]
    _store(
        monkeypatch,
        open_reports=(0, 1, 0),
        targets=[_reported("i")],
        harmed=[(1, 1)],
        failed=[("b", 1)],
        rows=live,
        tagged=[live[2]],
        links=[_link(4, "d", "src/app.py")],
        served=[(5, 4)],
        pinned=[(6, 40), (7, 4000)],
        used={7: 3},
        citing=[_cites(8, ("handbook/returns", _sha(80)))],
    )
    out = await _status()
    lists = (out.flagged, out.stale, out.pin, out.unpin)
    return [item for section in lists if section is not None for item in section.items]


async def test_every_apply_names_a_registered_op_with_its_declared_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = await _one_finding_per_code(monkeypatch)
    assert sorted(i.code for i in items) == sorted(codes.FINDING_TITLES)
    row = {"namespace": NS, "agent": "writer", "user_id": "-", "session_id": "-"}
    for n, item in zip((9, 1, 2, 4, 3, 8, 5, 6, 7), items, strict=True):
        assert item.apply is not None
        op = OPERATIONS_BY_NAME[item.apply.op]
        fields = op.input_model.model_fields
        assert item.apply.required_role == op.required_role.name.lower()
        assert item.apply.via == "op" and set(item.apply.args) <= set(fields)
        missing = {name for name, f in fields.items() if f.is_required()} - set(item.apply.args)
        if item.code in ("unused_pin", "over_budget_pin"):
            # Lifting a pin is the privileged direction, and needs nothing from the person.
            assert (item.apply.op, item.apply.required_role) == ("memory.unpin", "admin")
            assert item.apply.args == {"org": ORG, **row, "memory_key": item.memory_key}
            assert item.apply.args_complete is True and missing == set()
            continue
        # The person supplies the value; every other argument is the op's own field.
        assert item.apply.required_role == "writer"
        assert item.apply.args_complete is False and "value" in fields
        assert "if_match_sha256" in item.apply.guard
        if item.code == "served_often":
            # A pin is addressed as memory.set is: by the key, under the identity holding it.
            assert item.apply.op == "memory.pin" and missing == {"value"}
            assert item.apply.args == {
                "org": ORG,
                **row,
                "memory_key": item.memory_key,
                "if_match_sha256": _sha(n),
            }
            assert "the person who pins" in item.title
            continue
        assert item.apply.op == "memory.update_by_id"
        assert item.apply.args == {"org": ORG, "memory_id": _id(n), "if_match_sha256": _sha(n)}


async def test_a_fact_whose_hash_is_not_cited_is_listed_without_a_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A report cites no hash for a high-sensitivity fact or a value over its hash bound.
    An empty `if_match_sha256` is no precondition: the write it names would overwrite a
    change made since the report."""
    _store(monkeypatch, harmed=[(1, 2)], rows=[_row(1, "a", sha="")])
    flagged = (await _status(sections=["flagged"])).flagged
    assert flagged is not None
    (item,) = flagged.items
    assert (item.memory_key, item.count, item.apply) == ("a", 2, None)
    # A pin is guarded by the hash too. An unpin compares none, so it is still named.
    rows = [_row(1, "a", sha=""), _row(2, "b", sha="")]
    _store(monkeypatch, rows=rows, served=[(1, 3)], pinned=[(2, 40)], used={})
    out = await _status(sections=["pin", "unpin"])
    assert out.pin is not None and out.unpin is not None
    assert [(i.memory_key, i.apply) for i in out.pin.items] == [("a", None)]
    (lift,) = out.unpin.items
    assert lift.apply is not None and lift.apply.op == "memory.unpin"


async def test_the_pin_sections_at_their_scan_cap_say_too_large(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store, "SCAN_CAP", 2)
    live = [_row(n, key) for n, key in enumerate("abcd", start=1)]
    _store(
        monkeypatch,
        rows=live,
        served=[(1, 5), (2, 4), (3, 3)],
        pinned=[(2, 40), (3, 40), (4, 40)],
        used={2: 1},
        guide=NamespaceGuideGetOutput(
            found=True, revision=3, content="k" * 80, summary="Keys", updated_by="human:ann"
        ),
    )
    out = await _status(sections=["primer", "pin", "unpin"])
    assert out.primer is not None and out.pin is not None and out.unpin is not None
    # Three served rows and three pins against a cap of two: a part of either list
    # would read as the whole, and the tokens of a part are not the primer's.
    assert (out.pin.unavailable, out.pin.items, out.pin.partial) == ("too_large", [], None)
    assert (out.unpin.unavailable, out.unpin.items) == ("too_large", [])
    # More pins than the section reads are over the pinned budget, counted or not, and
    # the guide is measured all the same.
    assert (out.primer.unavailable, out.primer.pinned, out.primer.pinned_tokens) == (
        "too_large",
        0,
        0,
    )
    assert (out.primer.guide_tokens, out.primer.over) == (28, True)
    _store(monkeypatch, rows=live, served=[(1, 5), (2, 4)], pinned=[(3, 40), (4, 40)], used={3: 1})
    at = await _status(sections=["primer", "pin", "unpin"])
    assert at.primer is not None and at.pin is not None and at.unpin is not None
    assert (at.primer.unavailable, at.primer.pinned) == ("", 2)
    assert [i.memory_key for i in at.pin.items] == ["a", "b"]
    assert [i.memory_key for i in at.unpin.items] == ["d"]


async def test_a_fact_that_is_no_longer_live_when_its_revision_is_read_is_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = [_row(1, "a"), _row(2, "b")]
    _store(monkeypatch, harmed=[(1, 3), (2, 2)], rows=live, tagged=live)

    async def one_left(*_: Any, **__: Any) -> dict[str, dict[str, Any]]:
        # Row 1 was deleted, or rewritten on the memory authority, after the sections read it.
        return {_id(2): {"memory_id": _id(2), "memory_key": "b", "content_sha256": _sha(2)}}

    monkeypatch.setattr(curator_status, "revisions_for", one_left)
    out = await _status()
    assert out.flagged is not None and out.stale is not None
    assert [(i.memory_key, i.count) for i in out.flagged.items] == [("b", 2)]
    assert [i.memory_key for i in out.stale.items] == ["b"]
    # The revisions of `limit` facts are read, so the list is short by the one that left.
    cut = await _status(sections=["flagged"], limit=1)
    assert cut.flagged is not None and cut.flagged.items == []


async def test_one_read_cites_every_fact_the_lists_show(monkeypatch: pytest.MonkeyPatch) -> None:
    live = [_row(1, "a"), _row(2, "b"), _row(3, "c")]
    _store(monkeypatch, harmed=[(1, 1)], rows=live, tagged=live[:2])
    cited = curator_status.revisions_for
    asked: list[list[str]] = []

    async def counted(
        org: str, ns: str, samples: list[dict[str, Any]], *, scope: Any
    ) -> dict[str, dict[str, Any]]:
        asked.append([s["memory_id"] for s in samples])
        return await cited(org, ns, samples, scope=scope)

    monkeypatch.setattr(curator_status, "revisions_for", counted)
    out = await _status()
    assert out.flagged is not None and out.stale is not None
    assert [i.memory_key for i in out.flagged.items] == ["a"]
    assert [i.memory_key for i in out.stale.items] == ["a", "b"]
    # Row 1 is on both lists and is asked for once; row 3 is on neither.
    assert asked == [[_id(1), _id(2)]]
    # A report of counts names no fact, and that read sends no statement for none.
    await _status(sections=["proposals"])
    assert asked[1:] == [[]]


async def test_every_code_has_a_title(monkeypatch: pytest.MonkeyPatch) -> None:
    """The codes the report lists facts under are the keys of the domain table, and each
    finding carries its code's words, which every surface prints."""
    items = await _one_finding_per_code(monkeypatch)
    assert {i.code for i in items} == set(codes.FINDING_TITLES)
    assert all(i.title.strip() for i in items)
    assert [i.title for i in items] == [codes.FINDING_TITLES[i.code] for i in items]


def test_the_op_is_for_a_namespace_admin_and_is_refused_to_a_narrowed_token() -> None:
    from server.identity.domain.read_scope import honours_read_scope
    from server.operations.base import Role

    op = OPERATIONS_BY_NAME["curator.status"]
    assert (op.required_role, op.idempotent, op.audit, op.writes) == (
        Role.ADMIN,
        True,
        False,
        False,
    )
    assert (op.maturity, op.row_scoped, op.skip_namespace_authz) == ("experimental", False, False)
    assert not honours_read_scope("curator.status")


# ---------------------------------------------------------------- the statements


VALUE = "the text of a fact, which no answer holds"
# A fact outside ASCII, and what `memory.set` stores of it: JSON, which writes each of its
# letters as six bytes.
CYRILLIC = "Поддержка отвечает с девяти до пяти."
STORED_CYRILLIC = json.dumps(CYRILLIC)
# An object is stored as JSON too, and the startup context prints it as stored.
STORED_OBJECT = json.dumps({"hours": "с девяти до пяти"})
# One character that JSON writes as two escapes of six bytes each.
ROCKET = "Deploys go out on Friday \U0001f680"


def _fact(n: int, key: str, status: str = "active", **kw: Any) -> str:
    """One version of a memory row; `age_days` is the age of the fact, not of the version.
    Its stored hash column is not the hash of its value, as for an object that holds a
    null field. `value` is the stored text, `VALUE` unless given."""
    stored = str(kw.get("value", VALUE)).replace("\\", "\\\\").replace("'", "\\'")
    cols = {
        "org": f"'{ORG}'",
        "namespace": f"'{kw.get('ns', NS)}'",
        "agent": f"'{kw.get('agent', 'writer')}'",
        "user_id": f"'{kw.get('user', '-')}'",
        "session_id": "'-'",
        "memory_key": f"'{key}'",
        "memory_type": "'semantic'",
        "value": f"'{stored}'",
        "sensitivity": f"'{kw.get('sensitivity', '')}'",
        "version": str(kw.get("version", 1)),
        "created_at": f"now() - toIntervalDay({kw.get('age_days', 0)})",
        "status": f"'{status}'",
        "memory_id": f"'{_id(n)}'",
        "tags": "[" + ", ".join(f"'{t}'" for t in kw.get("tags", ())) + "]",
        "content_sha256": f"'{_sha(n)}'",
        "tombstoned_at": "now()" if kw.get("deleted") else "NULL",
        "pinned": str(int(bool(kw.get("pinned")))),
    }
    return f"INSERT INTO loom.memory ({', '.join(cols)}) VALUES ({', '.join(cols.values())})"


def _served_on(n: int, days_ago: int, agent: str = "reader", ns: str = NS) -> str:
    """One agent label's reads of a memory on one day."""
    return (
        "INSERT INTO loom.memory_served_daily (org, namespace, memory_id, agent, day, served, "
        f"last_at) VALUES ('{ORG}', '{ns}', '{_id(n)}', '{agent}', today() - {days_ago}, 1, now())"
    )


def _event(n: int, kind: str, count: int, days_ago: int, ns: str = NS) -> str:
    return (
        "INSERT INTO loom.memory_usage_events (memory_id, org, namespace, event_type, "
        f"event_count, ts) VALUES ('{_id(n)}', '{ORG}', '{ns}', '{kind}', {count}, "
        f"now() - toIntervalDay({days_ago}))"
    )


def _decision(
    event: str,
    age_days: int,
    ns: str = NS,
    *,
    actor: str = "human:reviewer",
    n: int | None = None,
    content: int | None = None,
) -> str:
    """One audit row written `age_days` days ago by `actor`. With `n`, the decision on
    proposal `n` as `memory.proposal_decide` records it: its id and the hash of the
    content decided, `_sha(n)` unless `content` names another."""
    subject = (
        "{}"
        if n is None
        else json.dumps(
            {
                "memory_key": f"lesson-{n}",
                "memory_id": _id(n),
                "content_sha256": _sha(n if content is None else content),
            }
        )
    )
    return (
        "INSERT INTO loom.audit_log (ts, event_type, org, namespace, actor, subject, request_id) "
        f"VALUES (now64(3) - toIntervalDay({age_days}), '{event}', '{ORG}', '{ns}', "
        f"'{actor}', '{subject}', 'r')"
    )


def _usage(n: int, harm: int, ns: str = NS, used: int = 0) -> str:
    return (
        "INSERT INTO loom.memory_usage_totals (memory_id, org, namespace, evidence_count, "
        "recall_count, used_count, harm_count, last_recalled_at, bumped_at) "
        f"VALUES ('{_id(n)}', '{ORG}', '{ns}', 0, 0, {used}, {harm}, now(), now())"
    )


def _run(run_id: str, grade: str, keys: list[str], *, ns: str = NS, version: int = 1) -> str:
    used = "[" + ", ".join(f"'{k}'" for k in keys) + "]"
    return (
        "INSERT INTO loom.agent_runs (org, namespace, agent, run_id, goal, status, "
        f"memories_used, grade, version) VALUES ('{ORG}', '{ns}', 'a', '{run_id}', 'g', "
        f"'completed', {used}, '{grade}', {version})"
    )


MEMORY = (ddl("memory"), ddl("memory_versions"), view("memory_versions_mv"))


@needs_clickhouse
async def test_the_queue_counts_pending_filed_and_decided_from_the_rows() -> None:
    ch = LocalCH(
        *MEMORY,
        ddl("audit_log"),
        _fact(1, "waiting", "proposed", age_days=12),
        _fact(2, "fresh", "proposed", age_days=2),
        # Filed three days ago and rejected since: no longer pending, still filed.
        _fact(3, "refused", "proposed", age_days=3),
        _fact(3, "refused", "rejected", age_days=3, version=2),
        # Filed before the window and accepted inside it: decided, not filed.
        _fact(4, "taken", "proposed", age_days=20),
        _fact(4, "taken", "active", age_days=20, version=2),
        # Never a proposal: a fact, and a fact a writer rejected.
        _fact(5, "plain", age_days=1),
        _fact(6, "dropped", "rejected", age_days=1),
        # A proposal its writer deleted, and one of another namespace.
        _fact(7, "withdrawn", "proposed", age_days=30),
        _fact(7, "withdrawn", "proposed", age_days=30, version=2, deleted=True),
        _fact(8, "elsewhere", "proposed", ns="other"),
        _decision("memory.proposal_reject", 1),
        _decision("memory.proposal_accept", 2),
        _decision("memory.proposal_accept", 10),
        _decision("memory.proposal_accept", 1, ns="other"),
        _decision("memory.set", 1),
    )
    assert await store.proposal_queue(ORG, NS, ch=ch) == {"pending": 2, "oldest_days": 12}
    assert await store.proposals_filed(ORG, NS, ch=ch) == 2
    # One of each in the last 7 days, and the acceptance of ten days ago in the 30.
    assert await store.proposal_decisions(ORG, NS, ch=ch) == {
        "accepted_7d": 1,
        "rejected_7d": 1,
        "accepted_30d": 2,
        "rejected_30d": 1,
    }
    assert await store.proposal_queue(ORG, "empty", ch=ch) == {"pending": 0, "oldest_days": 0}
    assert await store.proposals_filed(ORG, "empty", ch=ch) == 0
    assert await store.proposal_decisions(ORG, "empty", ch=ch) == dict.fromkeys(
        ("accepted_7d", "rejected_7d", "accepted_30d", "rejected_30d"), 0
    )


@needs_clickhouse
async def test_harm_reports_are_read_most_first_and_a_retracted_one_is_not_read() -> None:
    ch = LocalCH(
        ddl("memory_usage_totals"),
        _usage(1, 1),
        _usage(1, 2),
        _usage(2, 5),
        # Reported and retracted: nothing is left to look at.
        _usage(3, 1),
        _usage(3, -1),
        _usage(4, 0, used=6),
        _usage(5, 9, ns="other"),
    )
    assert await store.harmed(ORG, NS, limit=10, ch=ch) == [
        {"id": _id(2), "harm": 5},
        {"id": _id(1), "harm": 3},
    ]
    assert await store.harmed(ORG, NS, limit=1, ch=ch) == [{"id": _id(2), "harm": 5}]


@needs_clickhouse
async def test_failed_keys_count_the_runs_whose_grade_is_fail_now() -> None:
    ch = LocalCH(
        ddl("agent_runs"),
        # A key a run names twice is relied on by one run.
        _run("r1", "fail", ["k1", "k2", "k1"]),
        _run("r2", "pass", ["k1"]),
        _run("r3", "fail", []),
        # Regraded: the run's last verdict is a pass.
        _run("r4", "fail", ["k1"]),
        _run("r4", "pass", ["k1"], version=2),
        _run("r5", "", ["k3"]),
        _run("r6", "fail", ["k9"], ns="other"),
        _run("r7", "fail", ["k2", ""]),
    )
    assert await store.failed_keys(ORG, NS, limit=10, ch=ch) == [
        {"memory_key": "k2", "fails": 2},
        {"memory_key": "k1", "fails": 1},
    ]
    assert await store.failed_keys(ORG, NS, limit=1, ch=ch) == [{"memory_key": "k2", "fails": 2}]


@needs_clickhouse
async def test_rows_are_read_by_key_and_tag_inside_the_namespace_and_the_statuses() -> None:
    ch = LocalCH(
        ddl("memory"),
        _fact(1, "a", tags=["source-changed"]),
        _fact(2, "a", agent="other-writer"),
        _fact(3, "b", "conflicted", tags=["source-changed", "x"], version=5),
        _fact(4, "c", "proposed", tags=["source-changed"]),
        _fact(5, "d", tags=["source-changed"]),
        _fact(5, "d", tags=["source-changed"], version=2, deleted=True),
        # The same id and key in another namespace (a restored namespace keeps its ids).
        _fact(1, "a", ns="other", tags=["source-changed"]),
        _fact(6, "e"),
    )
    accepted, served = ("active",), ("active", "conflicted")

    def keys(rows: list[dict[str, Any]]) -> list[tuple[str, str]]:
        return sorted((r["id"], r["memory_key"]) for r in rows)

    # Every identity holding the key is one row.
    wanted = ["a", "b", "c", "d"]
    by_key = await store.rows_by_key(ORG, NS, wanted, statuses=accepted, limit=10, ch=ch)
    assert keys(by_key) == [(_id(1), "a"), (_id(2), "a")]
    # A row is its id and key: the hash a finding cites is read with its live revision.
    assert all(set(r) == {"id", "memory_key"} for r in by_key)
    assert keys(await store.rows_by_key(ORG, NS, wanted, statuses=served, limit=10, ch=ch)) == [
        (_id(1), "a"),
        (_id(2), "a"),
        (_id(3), "b"),
    ]
    assert len(await store.rows_by_key(ORG, NS, wanted, statuses=accepted, limit=1, ch=ch)) == 1
    assert await store.rows_by_key(ORG, NS, [], statuses=accepted, limit=10, ch=ch) == []
    tagged = await store.rows_tagged(ORG, NS, "source-changed", statuses=served, limit=10, ch=ch)
    assert [(r["id"], r["memory_key"]) for r in tagged] == [(_id(3), "b"), (_id(1), "a")]
    newest = await store.rows_tagged(ORG, NS, "source-changed", statuses=served, limit=1, ch=ch)
    assert [r["memory_key"] for r in newest] == ["b"]


@needs_clickhouse
async def test_served_days_are_counted_over_days_and_not_over_agent_labels() -> None:
    ch = LocalCH(
        ddl("memory_served_daily"),
        # Three days of the window, one of them under two agent labels.
        _served_on(1, 0),
        _served_on(1, 0, agent="other-reader"),
        _served_on(1, 2),
        _served_on(1, 6),
        # Five agent labels on one day and one more day: two days.
        *[_served_on(2, 1, agent=f"reader-{i}") for i in range(5)],
        _served_on(2, 3),
        # Three days, one of them before the window.
        _served_on(3, 0),
        _served_on(3, 1),
        _served_on(3, 7),
        *[_served_on(4, day) for day in range(4)],
        *[_served_on(5, day, ns="other") for day in range(3)],
    )

    async def served(limit: int) -> list[tuple[str, int]]:
        rows = await store.served_days(ORG, NS, window_days=7, min_days=3, limit=limit, ch=ch)
        return [(r["id"], int(r["days"])) for r in rows]

    assert await served(10) == [(_id(4), 4), (_id(1), 3)]
    assert await served(1) == [(_id(4), 4)]


@needs_clickhouse
async def test_served_days_of_counts_the_days_of_the_named_ids() -> None:
    ch = LocalCH(
        ddl("memory_served_daily"),
        # Two days of the window, one of them under two agent labels, and one before it.
        _served_on(1, 0),
        _served_on(1, 0, agent="other-reader"),
        _served_on(1, 2),
        _served_on(1, 7),
        # Served, and not asked for.
        _served_on(2, 1),
        # Asked for, and served in another namespace alone.
        _served_on(3, 0, ns="other"),
    )
    days = await store.served_days_of(ORG, NS, [_id(1), _id(3), _id(4)], window_days=7, ch=ch)
    assert days == {_id(1): 2}
    assert await store.served_days_of(ORG, NS, [], window_days=7, ch=ch) == {}


def _receipt(key: str, actor: str, days_ago: int = 0, **kw: str) -> str:
    """One receipt of a read of `key` by the token subject `actor`; `user` and `session`
    are the ones the read named, `op` its operation and `consumer` the client's name."""
    cols = {
        "ts": f"now() - toIntervalDay({days_ago})",
        "org": f"'{ORG}'",
        "namespace": f"'{kw.get('ns', NS)}'",
        "kind": f"'{kw.get('kind', 'memory')}'",
        "item_key": f"'{key}'",
        "operation": f"'{kw.get('op', 'memory.search')}'",
        "actor": f"'{actor}'",
        "user_id": f"'{kw.get('user', '-')}'",
        "session_id": f"'{kw.get('session', '-')}'",
        "consumer": f"'{kw.get('consumer', '')}'",
    }
    return f"INSERT INTO loom.read_receipts ({', '.join(cols)}) VALUES ({', '.join(cols.values())})"


@needs_clickhouse
async def test_broad_readers_counts_readers_sessions_and_days_of_recall_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rule of the breadth read lives in its statement: who is one reader, which
    reads count, which sessions are distinct and which keys come back."""
    ch = LocalCH(
        ddl("read_receipts"),
        # One reader under a user id and under the same name as a token subject, in
        # either case; a second reader in the session id the first one named; a third
        # that named no session.
        _receipt("wide", "sa:desk", user="Ann", session="s1"),
        _receipt("wide", "ann", session="s1"),
        _receipt("wide", "bob", session="s1"),
        _receipt("wide", "cat", op="context.pack"),
        # Reads that count for nobody: a fetch by key, an inspecting client, a document
        # of the same name, a read before the window and one in another namespace.
        _receipt("wide", "dan", op="memory.get", session="s2"),
        _receipt("wide", "eve", consumer="loom-ui", session="s3"),
        _receipt("wide", "fay", kind="document", session="s4"),
        _receipt("wide", "gus", 7, session="s5"),
        _receipt("wide", "hal", ns="other", session="s6"),
        # Two readers on two days reach neither rule.
        _receipt("narrow", "ann", 0),
        _receipt("narrow", "bob", 1),
        # One reader on three days of the window, the first of them included.
        *[_receipt("daily", "ann", day) for day in (0, 1, 6)],
        # Three readers in another namespace.
        *[_receipt("elsewhere", who, ns="other") for who in ("ann", "bob", "cat")],
    )
    monkeypatch.setattr(receipt_store, "_default_client", lambda: ch)

    async def broad(limit: int) -> list[tuple[str, int, int, int]]:
        rows = await receipt_reads.broad_readers(
            ORG, NS, window_days=7, min_readers=3, min_days=3, limit=limit
        )
        return [
            (r["item_key"], int(r["readers"]), int(r["sessions"]), int(r["days"])) for r in rows
        ]

    assert await broad(10) == [("wide", 3, 2, 1), ("daily", 1, 0, 3)]
    assert await broad(1) == [("wide", 3, 2, 1)]


@needs_clickhouse
async def test_pins_and_pin_candidates_are_live_served_rows_of_the_namespace() -> None:
    ch = LocalCH(
        ddl("memory"),
        _fact(1, "b", pinned=True),
        _fact(2, "a", "conflicted", pinned=True),
        _fact(3, "c", "proposed", pinned=True),
        _fact(4, "d", pinned=True),
        _fact(4, "d", pinned=True, version=2, deleted=True),
        # Pinned once, and unpinned since.
        _fact(5, "e", pinned=True),
        _fact(5, "e", version=2),
        _fact(6, "f"),
        _fact(7, "g", "proposed"),
        _fact(8, "h", "rejected"),
        _fact(1, "b", ns="other", pinned=True, value="the same id, held by another namespace"),
        _fact(9, "i", ns="other"),
        # Rewritten outside ASCII: the live version is the one listed and measured.
        _fact(10, "j", pinned=True),
        _fact(10, "j", pinned=True, version=2, value=STORED_CYRILLIC),
        _fact(11, "k", pinned=True, value=STORED_OBJECT),
        _fact(12, "l", pinned=True, value=json.dumps(ROCKET)),
    )
    served = ("active", "conflicted")
    pins = await store.pinned_rows(ORG, NS, statuses=served, limit=10, ch=ch)
    # A pin is its id and its live version, in key order: no text of it is listed.
    assert [(r["id"], int(r["version"])) for r in pins] == [
        (_id(2), 1),
        (_id(1), 1),
        (_id(10), 2),
        (_id(11), 1),
        (_id(12), 1),
    ]
    assert all(set(r) == {"id", "version"} for r in pins)
    assert len(await store.pinned_rows(ORG, NS, statuses=served, limit=1, ch=ch)) == 1
    # The characters of the text the startup context prints: a JSON string decoded, a
    # character outside the basic plane as one, an object and raw text as stored.
    assert len(STORED_CYRILLIC) > 5 * len(CYRILLIC)
    assert await store.shown_chars(ORG, NS, pins, ch=ch) == {
        _id(2): len(VALUE),
        _id(1): len(VALUE),
        _id(10): len(CYRILLIC),
        _id(11): len(STORED_OBJECT),
        _id(12): len(ROCKET),
    }
    # A version the table does not hold is not measured, and no row asks nothing.
    gone = [{"id": _id(1), "version": 7}, {"id": _id(13), "version": 1}]
    assert await store.shown_chars(ORG, NS, gone, ch=ch) == {}
    assert await store.shown_chars(ORG, NS, [], ch=ch) == {}
    ids = [_id(n) for n in range(1, 10)]
    assert await store.unpinned_ids(ORG, NS, ids, statuses=served, ch=ch) == {_id(5), _id(6)}
    assert await store.unpinned_ids(ORG, NS, [], statuses=served, ch=ch) == set()


USAGE = (ddl("memory_usage_events"), ddl("memory_usage_totals"), view("memory_usage_totals_mv"))


@needs_clickhouse
async def test_used_labels_are_read_inside_the_window_and_the_probe_reads_any() -> None:
    ch = LocalCH(
        *USAGE,
        _event(1, "used", 2, 1),
        _event(1, "used", 1, 29),
        # Labelled before the window only.
        _event(2, "used", 4, 31),
        # Recalled, and never labelled as used.
        _event(3, "recall", 9, 1),
        # Labelled and retracted inside the window.
        _event(4, "used", 1, 2),
        _event(4, "used", -1, 1),
        _event(5, "used", 3, 1, ns="other"),
    )
    ids = [_id(n) for n in range(1, 6)]
    assert await store.used_since(ORG, NS, ids, days=30, ch=ch) == {_id(1): 3}
    assert await store.used_since(ORG, NS, ids[1:], days=30, ch=ch) == {}
    # Row 2's old label still says that somebody labels usage here.
    assert await store.usage_labelled(ORG, NS, ch=ch) is True
    quiet = LocalCH(*USAGE, _event(3, "recall", 9, 1), _event(5, "used", 3, 1, ns="other"))
    assert await store.usage_labelled(ORG, NS, ch=quiet) is False


@needs_clickhouse
async def test_the_report_runs_its_statements_and_cites_the_hash_a_read_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The handler over the real statements: a harmed fact and a fact a failed run relied
    on are flagged, a conflicted one is not, each write is guarded by the hash `memory.get`
    serves and not by the stored column, a high-sensitivity fact is listed without a
    write, a fact served on three days is a pin candidate, a pin with no label among
    labelled ones is an unpin candidate, and the answer holds no text of any value."""
    ch = LocalCH(
        *MEMORY,
        ddl("audit_log"),
        *USAGE,
        ddl("agent_runs"),
        ddl("memory_served_daily"),
        ddl("namespaces"),
        _fact(1, "harmed"),
        _fact(2, "disputed", "conflicted"),
        _fact(3, "failed"),
        _fact(4, "moved", tags=["source-changed"]),
        _fact(5, "trial", "proposed", age_days=4),
        _fact(6, "secret", sensitivity="high"),
        _fact(7, "idle-pin", pinned=True),
        _fact(8, "used-pin", pinned=True, value=STORED_CYRILLIC),
        _usage(1, 2),
        _usage(2, 4),
        _usage(6, 1),
        _event(8, "used", 1, 3),
        *[_served_on(3, day) for day in range(3)],
        # A proposal and a pin served as often are no candidates.
        *[_served_on(5, day) for day in range(3)],
        *[_served_on(8, day) for day in range(3)],
        _run("r1", "fail", ["failed", "disputed", "trial"]),
        _decision("memory.proposal_reject", 1),
    )
    monkeypatch.setattr(store, "_default_client", lambda: ch)
    # The state's two reads run too: no registry row and no pass, so the mode reads off.
    monkeypatch.setattr(run, "get_client", lambda: ch)

    async def current_guide(org: str, ns: str) -> NamespaceGuideGetOutput:
        return NamespaceGuideGetOutput(found=False)

    monkeypatch.setattr(curator_status, "current_guide", current_guide)
    # The prerequisites and the budget are read as well: the mode from the registry
    # table, the rest from the fakes.
    _gates(monkeypatch)

    async def stale_links(org: str, ns: str, *, limit: int) -> list[dict[str, Any]]:
        return [_link(3, "failed", "src/app.py", "run")]

    async def statuses_by_ids(
        org: str, ns: str, ids: list[str], *, scope: Any
    ) -> list[dict[str, Any]]:
        return await reads.statuses_by_ids(org, ns, ids, scope=scope, ch=ch)

    async def revisions_for(
        org: str, ns: str, samples: list[dict[str, Any]], *, scope: Any
    ) -> dict[Any, dict[str, Any]]:
        return await finding_evidence.revisions_for(org, ns, samples, scope=scope, ch=ch)

    monkeypatch.setattr(curator_status, "statuses_by_ids", statuses_by_ids)
    monkeypatch.setattr(curator_status, "stale_links", stale_links)
    monkeypatch.setattr(curator_status, "revisions_for", revisions_for)
    out = await _status()
    assert (out.mode, out.state, out.next_due_at, out.last_pass) == ("off", "off", None, None)
    assert out.proposals is not None and out.flagged is not None and out.stale is not None
    assert out.proposals.model_dump() == {
        "pending": 1,
        "oldest_days": 4,
        "filed_7d": 1,
        "decided_7d": 1,
        "over_scan_cap": False,
        "with_opinion": 0,
        "opinion_withheld": 0,
        "unavailable": "",
        "accepted_7d": 0,
        "rejected_7d": 1,
        "accepted_30d": 0,
        "rejected_30d": 1,
        # No pass row holds an opinion, so no decision row is read for the count.
        "overridden_30d": 0,
        "overridden_since": None,
        "overridden_unavailable": "",
    }
    assert [(i.code, i.memory_id, i.memory_key, i.count) for i in out.flagged.items] == [
        ("harm_reported", _id(1), "harmed", 2),
        ("harm_reported", _id(6), "secret", 1),
        ("graded_fails", _id(3), "failed", 1),
    ]
    assert [(i.code, i.memory_id, i.ref) for i in out.stale.items] == [
        ("stale_link", _id(3), "src/app.py::run"),
        ("source_changed", _id(4), ""),
    ]
    served = served_content_sha256(VALUE)
    assert served not in {_sha(n) for n in range(1, 9)}
    for item in (*out.flagged.items, *out.stale.items):
        assert item.title == codes.FINDING_TITLES[item.code]
        if item.memory_key == "secret":
            assert item.apply is None
            continue
        assert item.apply is not None
        assert item.apply.args == {
            "org": ORG,
            "memory_id": item.memory_id,
            "if_match_sha256": served,
        }
    assert out.primer is not None and out.pin is not None and out.unpin is not None
    # The pins count the characters a session reads, not the bytes stored for them.
    assert (out.primer.pinned, out.primer.pinned_tokens) == (
        2,
        len(VALUE) // 4 + len(CYRILLIC) // 4,
    )
    assert (out.primer.guide_tokens, out.primer.over) == (0, False)
    row = {"org": ORG, "namespace": NS, "agent": "writer", "user_id": "-", "session_id": "-"}
    (candidate,) = out.pin.items
    assert (candidate.code, candidate.memory_id, candidate.count) == ("served_often", _id(3), 3)
    assert candidate.apply is not None and candidate.apply.op == "memory.pin"
    assert candidate.apply.args == {**row, "memory_key": "failed", "if_match_sha256": served}
    (idle,) = out.unpin.items
    assert (idle.code, idle.memory_id, idle.count) == ("unused_pin", _id(7), 0)
    assert idle.apply is not None and idle.apply.op == "memory.unpin"
    assert idle.apply.args == {**row, "memory_key": "idle-pin"}
    assert VALUE not in out.model_dump_json()


@needs_clickhouse
async def test_the_state_is_read_from_the_registry_row_and_the_newest_pass(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The handler's state over the real statements. A caller's run under a pass-shaped
    id dated ahead of every pass, written on a build that did not reserve the shape, is
    below the version floor: read as the newest pass it would be the last pass every
    admin sees, with the counts its writer chose. Another namespace's pass and mode are
    not this one's."""
    ch = KeptCH(tmp_path, ddl("namespaces"), ddl("agent_runs"), *MEMORY, ddl("audit_log"))
    monkeypatch.setattr(store, "_default_client", lambda: ch)
    monkeypatch.setattr(run, "get_client", lambda: ch)
    monkeypatch.setattr(curator_status, "time", ManualClock(float(NOW)))
    monkeypatch.setattr(settings, "curator_enabled", True)
    monkeypatch.setattr(settings, "curator_cadence_seconds", DAY)

    # The mode's entry is read from the registry table, the others from the fakes.
    _gates(monkeypatch)

    def registered(ns: str, mode: str) -> dict[str, Any]:
        return {"org": ORG, "namespace": ns, "owner_email": "o@example.com", "curator_mode": mode}

    def stored(ns: str, started: int, version: int, counts: int) -> dict[str, Any]:
        return {
            "org": ORG,
            "namespace": ns,
            "agent": PASS_AGENT,
            "run_id": pass_run_id(started),
            "goal": "g",
            "status": "completed",
            "started_at": datetime.fromtimestamp(started, UTC).strftime("%Y-%m-%d %H:%M:%S"),
            "duration_ms": 900,
            "metadata": json.dumps(
                {"mode": "findings", "outcome": "ok", "counts": {"flagged": counts}}
            ),
            "version": version,
        }

    await ch.insert("loom.namespaces", [registered(NS, "findings"), registered("other", "off")])
    # No pass yet: the first is due now.
    waiting = await _status(sections=["proposals"])
    assert (waiting.mode, waiting.state, waiting.next_due_at) == ("findings", "waiting", _iso(NOW))
    assert waiting.last_pass is None

    request_path_version = NOW * 1_000_000_000
    assert request_path_version < PASS_VERSION_BASE
    await ch.insert(
        "loom.agent_runs",
        [
            stored(NS, NOW - 60, PASS_VERSION_BASE + 1, 2),
            stored(NS, NOW + 400 * DAY, request_path_version, 999),
            stored("other", NOW - 30, PASS_VERSION_BASE + 1, 7),
        ],
    )
    out = await _status(sections=["proposals"])
    assert (out.mode, out.state, out.next_due_at) == ("findings", "ok", _iso(NOW - 60 + DAY))
    assert out.last_pass is not None
    assert out.last_pass.model_dump() == {
        "run_id": pass_run_id(NOW - 60),
        "started_at": _iso(NOW - 60),
        "status": "completed",
        "outcome": "ok",
        "duration_ms": 900,
        "mode": "findings",
        "counts": {"flagged": 2},
        **NO_MODEL_WORK,
    }
    # The other namespace: off, with its own pass as the last one.
    other = await curator_status.handle_curator_status(
        CuratorStatusInput(org=ORG, namespace="other", sections=["proposals"])
    )
    assert (other.mode, other.state, other.next_due_at) == ("off", "off", None)
    assert other.last_pass is not None and other.last_pass.counts == {"flagged": 7}


# ---------------------------------------------------------------- the drafts section


def _queued(
    n: int,
    status: str = "pending",
    *,
    kind: str = CURATOR_DRAFT_KIND,
    value: str = '"an answer"',
    ns: str = NS,
    at: int = NOW,
    version: int = 1,
    reason: str = "",
    decided_days: int = 0,
) -> str:
    """A review candidate under the curator's key prefix, as the queue stores it. A
    decided one was decided `decided_days` days ago, with `reason`."""
    proposed = datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d %H:%M:%S")
    decided = "NULL" if status == "pending" else f"now() - toIntervalDay({decided_days})"
    return (
        "INSERT INTO loom.learnings_queue (candidate_id, org, namespace, memory_key, "
        "memory_type, proposed_value, source_kind, source_resource_id, evidence, status, "
        "proposed_at, decided_at, decision_reason, version) "
        f"VALUES ('{_id(n)}', '{ORG}', '{ns}', 'curator/gap/{n}', "
        f"'semantic', '{value}', '{kind}', 'gap-{n}', '{{}}', '{status}', '{proposed}', "
        f"{decided}, '{reason}', {version})"
    )


@needs_clickhouse
async def test_drafts_are_told_by_the_kind() -> None:
    """Fails when a candidate of another kind under the same key prefix, a decided
    draft, one an erasure blanked or another namespace's is listed or counted toward
    the cap: the list and the count are the store's statements, run over the table."""
    ch = LocalCH(
        ddl("learnings_queue"),
        _queued(1),
        _queued(2, kind="knowledge_gap"),
        _queued(3, "rejected"),
        _queued(4, "promoted"),
        _queued(5, value=""),
        _queued(6, ns="other"),
        # Rejected after it was pending: read at its newest version.
        _queued(7),
        _queued(7, "rejected", version=9),
        _queued(8, at=NOW + 60),
    )
    listed = await learnings.pending_curator_drafts(ORG, NS, limit=20, ch=ch)
    # Newest first, with what the section reads of each and nothing else.
    assert [str(row["candidate_id"]) for row in listed] == [_id(8), _id(1)]
    assert listed[1] == {
        "candidate_id": _id(1),
        "memory_key": "curator/gap/1",
        "proposed_value": '"an answer"',
        "source_resource_id": "gap-1",
        "evidence": "{}",
    }
    assert await learnings.open_drafts(ORG, NS, CURATOR_DRAFT_KIND, limit=20, ch=ch) == 2
    assert len(await learnings.pending_curator_drafts(ORG, NS, limit=1, ch=ch)) == 1

    async def named(*ids: int) -> list[str]:
        rows = await learnings.pending_curator_drafts(
            ORG, NS, limit=20, candidate_ids=[_id(n) for n in ids], ch=ch
        )
        return [str(row["candidate_id"]) for row in rows]

    # A named candidate is listed only when it is a draft that waits here.
    assert await named(1, 2, 3, 4, 5, 6, 7) == [_id(1)]
    assert await named(2, 3) == []
    # A call that names candidates and none of them is one lists none, not every draft.
    assert await named() == []


async def test_the_drafts_section_counts_the_namespace_and_lists_the_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `open` is the length of a narrowed list, when `candidate_ids` does
    not narrow it, when an id that is no UUID lists every draft, or when a section
    that was not asked for reads the queue."""
    _store(monkeypatch)
    rows = [_draft(n) for n in (1, 2, 3)]
    _draft_reads(monkeypatch, rows=rows)
    out = (await _status(sections=["drafts"])).drafts
    assert out is not None
    assert (out.open, out.cap, out.unavailable) == (3, 20, "")
    assert [item.candidate_id for item in out.items] == [_id(1), _id(2), _id(3)]
    assert out.items[0].model_dump() == {
        "candidate_id": _id(1),
        "memory_key": "curator/gap/000000000001",
        # The hash `learnings.list` serves for the draft's text.
        "content_sha256": served_content_sha256("An answer."),
        "question": None,
        "question_state": "expired",
        "report_id": "",
        "source_uri": "kb://doc-1.md",
        "revision": 3,
        "source_actor": "",
        "source_class": "",
        "source_ingested_at": None,
        "run_id": pass_run_id(NOW - 60),
        # No token to check: nothing the draft rests on can be shown.
        "evidence": {"verdict": "unchecked", "reason": "missing", "passage": "", "quote_spans": []},
    }

    _draft_reads(monkeypatch, rows=rows, waiting=3)
    named = (await _status(sections=["drafts"], candidate_ids=[_id(2).upper(), _id(9)])).drafts
    assert named is not None
    assert (named.open, [item.candidate_id for item in named.items]) == (3, [_id(2)])
    no_uuid = (await _status(sections=["drafts"], candidate_ids=["every"])).drafts
    assert no_uuid is not None and (no_uuid.open, no_uuid.items) == (3, [])
    with pytest.raises(ValidationError):
        CuratorStatusInput(org=ORG, namespace=NS, candidate_ids=[_id(1)] * 101)

    async def unread(*_: Any, **__: Any) -> Any:
        raise AssertionError("the drafts section was not asked for")

    monkeypatch.setattr(learnings, "pending_curator_drafts", unread)
    assert (await _status(sections=["proposals"])).drafts is None


async def test_a_report_s_draft_names_its_report_and_keeps_its_question_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a draft that answers a missing-knowledge report is served without its
    report's id, when it reads `expired` as a draft whose question left the gaps does,
    when the gaps are asked for a report's source id, or when a gap's draft names a
    report."""
    _store(monkeypatch)
    report = {**_draft(1, gap=codes.report_source("rep-7c1d")), "memory_key": "curator/report/0a1b"}
    kept, left = _draft(2, gap="gap-kept"), _draft(3, gap="gap-left")
    asked: list[list[str]] = []
    _draft_reads(monkeypatch, rows=[report, kept, left], questions={"gap-kept": "how do we ship"})
    answered = curator_draft_status.gap_drafts.kept_questions

    async def kept_questions(org: str, ns: str, gap_ids: list[str]) -> dict[str, str]:
        asked.append(list(gap_ids))
        return await answered(org, ns, gap_ids)

    monkeypatch.setattr(curator_draft_status.gap_drafts, "kept_questions", kept_questions)
    out = (await _status(sections=["drafts"])).drafts
    assert out is not None
    served = [(i.report_id, i.question, i.question_state) for i in out.items]
    assert served == [
        ("rep-7c1d", None, "current"),
        ("", "how do we ship", "current"),
        ("", None, "expired"),
    ]
    # The status reads no report, and asks the gaps about the gaps alone.
    assert asked == [["gap-kept", "gap-left"]]
    assert "rep-7c1d" not in json.dumps([i.model_dump() for i in out.items[1:]])


async def test_gap_recording_off_does_not_read_as_unable_to_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when gap recording or query capture is served as needed for `drafts`: a
    namespace with either off still drafts from its missing-knowledge reports, and an
    admin told otherwise would turn on what the reports do not need."""
    _store(monkeypatch, mode="assist", guide=GUIDE)
    monkeypatch.setattr(settings, "knowledge_gaps_enabled", False)
    out = await _status(sections=["proposals"])
    setup = {entry.code: entry for entry in out.setup}
    assert (setup["gaps_on"].met, setup["gaps_on"].needed_for) == (False, "repeated_questions")
    assert setup["capture_on"].needed_for == "repeated_questions"
    # What every draft needs, from either source, stays under `drafts`.
    assert {code for code, entry in setup.items() if entry.needed_for == "drafts"} == {
        "shared_documents",
        "under_draft_cap",
    }
    assert codes.NEEDED_REPEATED_QUESTIONS == "repeated_questions"
    # A request for opinions needs neither.
    needed = (codes.NEEDED_PASS, codes.NEEDED_OPINIONS)
    assert not {"gaps_on", "capture_on"} & {p.code for p in codes.SETUP if p.needed_for in needed}


async def test_an_unreadable_document_gives_no_passage(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `passage`, a span or the document's writer is filled for a verdict
    other than `found`: a reader who may not read the document, or whose check of one
    quote was not made, is shown no text of it. Fails also when the writer of another
    revision that holds the same text is served as the writer of the cited one."""
    _store(monkeypatch)
    text = "The refund window for annual plans is thirty days."
    unreadable = CitationAnswer(verdict="unchecked", reason="unreadable")
    superseded = CitationAnswer(verdict="unchecked", reason="superseded")
    gone = CitationAnswer(verdict="not_in_cited_revision")
    rows = [_draft(n, tokens=(_token(4, 13),)) for n in (1, 2, 3)]
    rows.append(_draft(4, tokens=(_token(4, 13), _token(38, 11))))
    rows.append(_draft(5))
    rows.append(_draft(6, tokens=(_token(4, 13),)))
    checked = _draft_reads(
        monkeypatch,
        rows=rows,
        checks={
            "kb://doc-1.md": [_found(text, 4, 17)],
            # A check that answers a text beside a verdict that is not `found`.
            "kb://doc-2.md": [Passage(unreadable, text, [[4, 17]])],
            "kb://doc-3.md": [Passage(gone, text, [[4, 17]])],
            # One quote stands and the other was not compared.
            "kb://doc-4.md": [_found(text, 4, 17), Passage(superseded, "", [])],
            # The same text, written again as revision 4 since the draft cited 3.
            "kb://doc-6.md": [_found(text, 4, 17, actor="human:erin", revision=4)],
        },
    )
    out = (await _status(sections=["drafts"])).drafts
    assert out is not None and out.unavailable == ""
    # A draft with no token is not checked at all.
    assert checked == [f"kb://doc-{n}.md" for n in (1, 2, 3, 4, 6)]
    found, *others, rewritten = out.items
    assert found.evidence.model_dump() == {
        "verdict": "found",
        "reason": "",
        "passage": text,
        "quote_spans": [[4, 17]],
    }
    assert text[4:17] == "refund window"
    assert (found.source_actor, found.source_class) == ("human:dana", "human")
    assert found.source_ingested_at == _iso(NOW - DAY)
    assert [(item.evidence.verdict, item.evidence.reason) for item in others] == [
        ("unchecked", "unreadable"),
        ("not_in_cited_revision", ""),
        ("unchecked", "superseded"),
        ("unchecked", "missing"),
    ]
    for item in others:
        assert (item.evidence.passage, item.evidence.quote_spans) == ("", []), item
    # The writer is shown beside a text the check compared, and beside no other.
    assert [item.source_actor for item in others] == ["", "", "human:dana", ""]
    for item in others:
        assert text not in item.model_dump_json()
    # The quotes stand in the text another revision holds: the passage is shown, and
    # that revision's writer and time are not served beside the cited revision.
    assert rewritten.evidence == found.evidence and rewritten.revision == 3
    assert (rewritten.source_actor, rewritten.source_class) == ("", "")
    assert rewritten.source_ingested_at is None


def test_quotes_of_one_document_are_marked_in_one_passage() -> None:
    """Fails when a span does not select its quote in the joined passage, when two
    excerpts that overlap repeat their text, when two that do not touch are not set
    apart, or when quotes that overlap are two spans."""
    from server.knowledge.domain.citations import compared_text, locate_each, passage

    filler = " ".join(f"word{n}" for n in range(200))
    text = compared_text(
        "Annual plans are refunded within thirty days of purchase. Monthly plans are "
        f"not refunded. {filler} Refunds are paid to the card that was charged."
    )
    quotes = [
        "paid to the card that was charged",
        "refunded within thirty days",
        "Monthly plans are not refunded",
        "thirty days of purchase",
    ]
    tokens = [token for token, _ in locate_each(text, quotes)]
    assert all(tokens)
    joined, spans = joined_passages((token, *passage(text, token)) for token in tokens)
    # The first three quotes stand in one excerpt, the last far from it in another.
    near, far = joined.split(EXCERPT_BREAK)
    assert near in text and far in text and near != far
    assert text.count(near) == 1 and EXCERPT_BREAK not in text
    marked = [joined[first:last] for first, last in spans]
    assert marked == [
        # Two quotes that overlap are one span.
        "refunded within thirty days of purchase",
        "Monthly plans are not refunded",
        "paid to the card that was charged",
    ]
    assert spans == sorted(spans) and all(
        a[1] < b[0] for a, b in zip(spans, spans[1:], strict=False)
    )
    # One quote is the passage `passage` gives, and no quote gives no passage.
    alone = passage(text, tokens[0])
    assert joined_passages([(tokens[0], *alone)]) == alone
    assert joined_passages([]) == ("", [])


async def test_an_expired_question_is_null_not_stale_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the question text is served after the gap is no longer kept: the
    question is read from the gaps the list shows now, never from the draft."""
    _store(monkeypatch)
    rows = [_draft(1, gap="kept"), _draft(2, gap="left")]
    _draft_reads(monkeypatch, rows=rows, questions={"kept": "what is the refund window"})
    out = (await _status(sections=["drafts"])).drafts
    assert out is not None
    assert [(item.question, item.question_state) for item in out.items] == [
        ("what is the refund window", "current"),
        (None, "expired"),
    ]

    # The read behind it: no question while the gaps list shows none, and no statement.
    asked: list[list[str]] = []

    async def gap_heads(org: str, ns: str, gap_ids: list[str]) -> dict[str, str]:
        asked.append(gap_ids)
        return {"kept": "what is the refund window"}

    monkeypatch.setattr(gap_drafts.repo, "gap_heads", gap_heads)
    monkeypatch.setattr(gaps, "listed", lambda: False)
    assert await _KEPT_QUESTIONS(ORG, NS, ["kept", "left"]) == {}
    assert asked == []
    monkeypatch.setattr(gaps, "listed", lambda: True)
    assert await _KEPT_QUESTIONS(ORG, NS, ["left", "kept", "", "kept"]) == {
        "kept": "what is the refund window"
    }
    assert asked == [["kept", "left"]]
    assert await _KEPT_QUESTIONS(ORG, NS, []) == {} and len(asked) == 1


@needs_clickhouse
async def test_a_gap_that_left_the_latest_build_has_no_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the question of a gap an earlier build held is read after a later
    build dropped it, or when another namespace's gap is read: the statement is run
    over the table."""
    from server.knowledge.store import gaps as gaps_store

    def gap(build: int, gap_id: str, head: str = "", ns: str = NS) -> str:
        return (
            "INSERT INTO loom.knowledge_gaps (org, namespace, build, gap_id, head, samples, "
            f"askers, asks, last_at) VALUES ('{ORG}', '{ns}', {build}, '{gap_id}', '{head}', "
            "[], 3, 3, now())"
        )

    ch = LocalCH(
        ddl("knowledge_gaps"),
        # Each build holds its marker row and its gaps.
        gap(1, ""),
        gap(1, "left", "an old question"),
        gap(1, "kept", "the question as build 1 held it"),
        gap(2, ""),
        gap(2, "kept", "what is the refund window"),
        gap(3, "", ns="other"),
        gap(3, "elsewhere", "another team asks", ns="other"),
    )
    monkeypatch.setattr(gaps_store, "_default_client", lambda: ch)
    assert await gaps_store.gap_heads(ORG, NS, ["kept", "left", "elsewhere"]) == {
        "kept": "what is the refund window"
    }
    assert await gaps_store.gap_heads(ORG, NS, []) == {}


async def test_an_unread_drafts_section_is_said(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a read of the section that raises fails the op, or reads as no
    draft waiting without a note in `degraded`."""
    _store(monkeypatch)
    _draft_reads(monkeypatch, rows=[_draft(1)], questions=ConnectionError("no answer"))
    degradations.begin()
    out = await _status(sections=["drafts", "proposals"])
    assert out.drafts is not None and out.proposals is not None
    assert out.drafts.model_dump() == {
        "open": 0,
        "cap": 20,
        "items": [],
        "unavailable": "unreadable",
        "accepted_30d": 0,
        "rejected_30d": 0,
        "rewritten_30d": 0,
    }
    assert [note.split(" (")[0] for note in degradations.current()] == [
        "curator.status: drafts_unread"
    ]


# ---------------------------------------------------------------- a request for opinions


def _request(
    age_s: int, status: str = "active", metadata: Any = None, **stored: Any
) -> dict[str, Any]:
    """The row of a request filed `age_s` seconds before NOW, as `request_rows` reads
    it. `metadata` is the stored text; else the open row of three proposals with
    `stored` over it."""
    filed = NOW - age_s
    chosen = [(_id(n), f"{n:016x}") for n in (1, 2, 3)]
    held = {**codes.request_open_metadata(chosen), **stored}
    return {
        "org": ORG,
        "namespace": NS,
        "agent": PASS_AGENT,
        "run_id": request_run_id(filed),
        "status": status,
        "started_at": datetime.fromtimestamp(filed, UTC).replace(tzinfo=None),
        "duration_ms": 0 if status == "active" else 1500,
        "metadata": json.dumps(held) if metadata is None else metadata,
        "version": PASS_VERSION_BASE + 1,
    }


def _closed(outcome: str, answered: int = 0, **stored: Any) -> dict[str, Any]:
    """What a closed request row's metadata holds: no id list, and `answered` opinions."""
    opinion = {"hash_prefix": "0" * 16, "verdict": "fits", "reason": "in_scope"}
    return {
        "asked": 3,
        "taken_s": NOW - 100,
        "outcome": outcome,
        "priced": True,
        "prompt_version": 1,
        "model": "ok",
        "llm_calls": answered,
        "spend_usd": 0.002 * answered,
        "opinions": [
            {**opinion, "memory_id": _id(n), "guide_revision": 3} for n in range(answered)
        ],
        "unanswered": [],
        **stored,
    }


async def _served_request(monkeypatch: pytest.MonkeyPatch, row: Any, **more: Any) -> Any:
    _store(monkeypatch, request=row, **more)
    out = await _status(sections=["opinions"])
    assert out.opinions is not None
    return out.opinions.request


async def test_the_status_reports_the_newest_request_and_its_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a state is read from the row's status alone, when a request no worker
    closed reads as open for good, when the spend of an unpriced model reads as 0, or
    when a stop code has no words."""
    # A namespace with no request answers null, not an empty object.
    assert await _served_request(monkeypatch, None, mode="assist") is None
    queued, taken = codes.REQUEST_QUEUED_SECONDS, codes.PASS_ABANDONED_SECONDS
    cases: list[tuple[str, dict[str, Any]]] = [
        ("queued", _request(queued)),
        ("expired", _request(queued + 1)),
        ("running", _request(5000, taken_s=NOW - taken)),
        ("abandoned", _request(5000, taken_s=NOW - taken - 1)),
        ("done", _request(900, "completed", json.dumps(_closed("done", 3)))),
        ("mode_changed", _request(900, "completed", json.dumps(_closed("mode_changed")))),
        ("expired", _request(5000, "failed", json.dumps(_closed("expired", taken_s=0)))),
        ("abandoned", _request(900, "failed", json.dumps(_closed("abandoned")))),
        # A closed row whose outcome is not one of the four reads by its status.
        ("abandoned", _request(900, "failed", json.dumps(_closed("error")))),
        ("done", _request(900, "completed", json.dumps(_closed("")))),
    ]
    for state, row in cases:
        said = await _served_request(monkeypatch, row, mode="assist")
        assert said.state == state, (state, row["metadata"])
        assert said.request_id == row["run_id"]
    # Every state the wire names has a case.
    assert {state for state, _ in cases} == {
        "queued",
        "running",
        "done",
        "mode_changed",
        "expired",
        "abandoned",
    }

    # The whole object of a request that answered two of three and then stopped.
    row = _request(900, "completed", json.dumps(_closed("done", 2, model="over_cap")))
    said = await _served_request(monkeypatch, row, mode="assist")
    assert said.model_dump() == {
        "request_id": request_run_id(NOW - 900),
        "state": "done",
        "filed_at": "2027-01-15T07:45:00.000Z",
        "asked": 3,
        "answered": 2,
        "calls": 2,
        "usd": 0.004,
        "model": "over_cap",
        "model_title": "The curator's share of the namespace's daily cost cap is spent",
    }
    # An open row answers its count and nothing of the model.
    said = await _served_request(monkeypatch, _request(10), mode="assist")
    assert (said.asked, said.answered, said.calls, said.usd) == (3, 0, 0, 0.0)
    assert (said.model, said.model_title) == ("", "")
    # A call of a model without a price: the spend is not known, and not 0.
    row = _request(900, "completed", json.dumps(_closed("done", 3, priced=False)))
    said = await _served_request(monkeypatch, row, mode="assist")
    assert (said.calls, said.usd) == (3, None)
    # Each code that ends the model work early has its words; `ok` and `not_called`
    # are no stop.
    for code, title in codes.REQUEST_MODEL_TITLES.items():
        row = _request(900, "completed", json.dumps(_closed("done", model=code)))
        said = await _served_request(monkeypatch, row, mode="assist")
        assert (said.model, said.model_title) == (code, title) and title
    assert set(codes.REQUEST_MODEL_TITLES) == {"no_provider", "off", "over_cap", "unavailable"}
    for code in ("ok", "not_called", "a-code-of-a-later-build"):
        row = _request(900, "completed", json.dumps(_closed("done", model=code)))
        said = await _served_request(monkeypatch, row, mode="assist")
        assert (said.model, said.model_title) == ("", "")
    # A row whose metadata cannot be read still answers, with zeros.
    for unread in ("not json", "[1, 2]", '{"asked": "3", "taken_s": true, "priced": 1}'):
        said = await _served_request(monkeypatch, _request(900, "completed", unread))
        assert (said.state, said.asked, said.answered, said.calls, said.usd) == (
            "done",
            0,
            0,
            0,
            0.0,
        )


async def test_the_last_pass_of_the_status_skips_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the scheduled state, the next due time or the last pass is read from
    a request's row: a request filed a minute ago would read as the namespace's newest
    pass and push its next pass a cadence out."""
    request = _request(60, "completed", json.dumps(_closed("done", 3)))
    _store(monkeypatch, mode="assist", newest=_pass(DAY - 600), request=request)
    out = await _status(sections=["opinions"])
    assert out.last_pass is not None and out.last_pass.run_id == pass_run_id(NOW - DAY + 600)
    assert (out.state, out.next_due_at) == ("ok", "2027-01-15T08:10:00.000Z")
    assert out.opinions is not None and out.opinions.request.request_id == request["run_id"]
    # With no pass the namespace waits for one, whatever its requests say.
    _store(monkeypatch, mode="assist", request=request)
    out = await _status(sections=["opinions"])
    assert (out.state, out.last_pass) == ("waiting", None)
    # The newest request is read only with the section that serves it: the queue's
    # section reads the request rows of the lookback, and no other.
    _store(monkeypatch, mode="assist", request=request)

    async def lookback_only(org: str, namespaces: list[str], lower: int, each: int) -> list[Any]:
        assert each == codes.REQUEST_LOOKBACK_ROWS, "the newest request was read"
        return []

    monkeypatch.setattr(run, "request_rows", lookback_only)
    out = await _status(sections=["proposals"])
    assert out.opinions is None and out.proposals is not None


async def test_the_request_is_reported_outside_assist_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the request is served only where the opinions are: a request closed
    because the namespace left `assist` could never be read as `mode_changed`, and one
    past the scan cap would vanish with the lists."""
    row = _request(900, "completed", json.dumps(_closed("mode_changed")))
    for mode in ("off", "findings"):
        said = await _served_request(monkeypatch, row, mode=mode)
        assert (said.state, said.asked) == ("mode_changed", 3), mode
    # A section that answers `too_large` still reports the request.
    _store(monkeypatch, mode="assist", request=row)

    async def too_many(org: str, ns: str, *, limit: int, **_: Any) -> list[Any]:
        return [
            {"id": _id(n), "memory_key": f"k{n}", "version": 1, "content_sha256": "0" * 64}
            for n in range(limit)
        ]

    monkeypatch.setattr(store, "opinion_rows", too_many)
    out = await _status(sections=["opinions"])
    assert out.opinions is not None and out.opinions.unavailable == "too_large"
    assert out.opinions.request is not None and out.opinions.request.state == "mode_changed"
    # A call that names proposals gets the request with its narrowed lists.
    out = await _status(sections=["opinions"], memory_ids=[_id(1)])
    assert out.opinions is not None and out.opinions.request is not None


def test_the_rolling_upgrades_page_states_the_request_rule() -> None:
    """Fails when the rule on a request for opinions leaves the page, or stops stating
    what a replica a release behind does with the row and what a rollback leaves."""
    page = (
        Path(__file__).resolve().parents[2] / "docs/architecture/rolling-upgrades.md"
    ).read_text()
    rule = re.search(
        r"^\d+\. \*\*A request for the curator's opinions\*\*(.*?)(?=^\d+\. \*\*|^## )",
        page,
        re.S | re.M,
    )
    assert rule is not None
    text = " ".join(rule.group(1).split())
    assert "no migration" in text
    assert "`curq-`" in text
    assert "never reads the range as a pass" in text
    assert "reads `expired`" in text
    assert "below the version floor" in text
    assert "A rollback needs no step" in text


# ---------------------------------------------------------------- the decisions counted


def _opined(
    age_s: int, *said: tuple[Any, ...], request: bool = False, now: int = NOW
) -> dict[str, Any]:
    """A closed pass row, or with `request` a closed request row, that started `age_s`
    seconds before `now` and stores one opinion for each `(proposal, verdict)` of
    `said`: on the content `_sha(proposal)`, or on `_sha` of a third member."""
    stored = [
        {
            "memory_id": _id(n),
            "hash_prefix": curator_opinions.hash_prefix(_sha(content[0] if content else n)),
            "verdict": verdict,
            "reason": {"fits": "in_scope", "does_not_fit": "outside_scope", "unclear": "unclear"}[
                verdict
            ],
            "guide_revision": 3,
        }
        for n, verdict, *content in said
    ]
    metadata = json.dumps({"prompt_version": 1, "opinions": stored})
    return (_request if request else _pass)(NOW - now + age_s, "completed", metadata)


def _decided(decision: str, age_s: int, n: int, content: int | None = None) -> dict[str, Any]:
    """A person's decision on proposal `n`, made `age_s` seconds before NOW on the
    content `_sha(n)`, or `_sha(content)`, as `decisions_by_people` answers it."""
    return {
        "event_type": f"memory.proposal_{decision}",
        "decided_ms": (NOW - age_s) * 1000,
        "id": _id(n),
        "content_sha256": _sha(n if content is None else content),
    }


async def _queue(monkeypatch: pytest.MonkeyPatch, **reads: Any) -> Any:
    """The `proposals` section over the fakes `reads` set."""
    _store(monkeypatch, **reads)
    out = await _status(sections=["proposals"])
    assert out.proposals is not None
    return out.proposals


def _against(queue: Any) -> tuple[int, str | None, str]:
    return queue.overridden_30d, queue.overridden_since, queue.overridden_unavailable


async def test_the_queue_serves_the_decisions_and_their_seven_day_sum(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `decided_7d` is not the two 7-day counts added up, or a 30-day
    count is served under a 7-day name."""
    queue = await _queue(monkeypatch, decided=(2, 3, 8, 30))
    assert (queue.accepted_7d, queue.rejected_7d, queue.decided_7d) == (2, 3, 5)
    assert (queue.accepted_30d, queue.rejected_30d) == (8, 30)


async def test_an_accept_of_does_not_fit_and_a_reject_of_fits_are_overridden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when either is not counted, or when an acceptance of `fits` or a
    rejection of `does_not_fit`, which agree with the model, is."""
    said = _opined(3 * DAY, (1, "does_not_fit"), (2, "fits"), (3, "fits"), (4, "does_not_fit"))
    queue = await _queue(
        monkeypatch,
        passes=[said],
        decisions=[
            _decided("accept", DAY, 1),
            _decided("reject", DAY, 2),
            _decided("accept", DAY, 3),
            _decided("reject", DAY, 4),
        ],
    )
    assert _against(queue) == (2, _iso(NOW - 3 * DAY), "")
    # A request's row holds opinions as a pass's does.
    asked = _opined(3 * DAY, (1, "does_not_fit"), request=True)
    queue = await _queue(monkeypatch, requests=[asked], decisions=[_decided("accept", DAY, 1)])
    assert _against(queue) == (1, _iso(NOW - 3 * DAY), "")


async def test_a_conflicting_opinion_does_not_count_against_the_reviewer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said = _opined(3 * DAY, (1, "fits"), (2, "fits"))
    metadata = json.loads(said["metadata"])
    metadata["opinions"][0]["reason"] = "sensitive"
    said["metadata"] = json.dumps(metadata)
    queue = await _queue(
        monkeypatch,
        passes=[said],
        decisions=[_decided("reject", DAY, 1), _decided("reject", DAY, 2)],
    )
    assert queue.overridden_30d == 1


async def test_a_rejection_of_fits_that_was_undone_is_not_overridden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a rejection a reopen followed counts against the model, or when the
    rejection made after that reopen, or an acceptance after one, does not."""
    said = _opined(3 * DAY, (1, "fits"), (2, "fits"), (3, "does_not_fit"))
    reopen = {**_decided("reject", 0, 0), "event_type": "memory.proposal_reopen"}
    queue = await _queue(
        monkeypatch,
        passes=[said],
        decisions=[
            _decided("reject", 2 * DAY, 1),
            {**reopen, "decided_ms": (NOW - DAY) * 1000, "id": _id(1)},
            _decided("reject", 2 * DAY, 2),
            {**reopen, "decided_ms": (NOW - DAY) * 1000, "id": _id(2)},
            _decided("reject", DAY // 2, 2),
            _decided("reject", 2 * DAY, 3),
            {**reopen, "decided_ms": (NOW - DAY) * 1000, "id": _id(3)},
            _decided("accept", DAY // 2, 3),
        ],
    )
    assert _against(queue) == (2, _iso(NOW - 3 * DAY), "")


async def test_unclear_and_an_opinion_on_other_content_are_never_overridden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a decision counts against an `unclear` verdict, against an opinion
    on text the proposal no longer held when it was decided, or on a proposal no row
    holds an opinion on."""
    said = _opined(3 * DAY, (1, "unclear"), (2, "fits", 20), (3, "does_not_fit"))
    queue = await _queue(
        monkeypatch,
        passes=[said],
        decisions=[
            _decided("accept", DAY, 1),
            _decided("reject", DAY, 1),
            # Proposal 2 was rewritten after the opinion: the decision is on other text.
            _decided("reject", DAY, 2),
            _decided("accept", DAY, 9),
        ],
    )
    assert _against(queue) == (0, _iso(NOW - 3 * DAY), "")
    # The same rows count one decision once it is on the content the opinion read.
    queue = await _queue(monkeypatch, passes=[said], decisions=[_decided("reject", DAY, 2, 20)])
    assert queue.overridden_30d == 1


async def test_an_opinion_stored_after_the_decision_is_not_compared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A proposal rejected, proposed again with the same text and given an opinion
    later: fails when the first rejection counts against the later `fits`, or when an
    older opinion is compared in place of the newest one stored before a decision."""
    later = _opined(DAY, (1, "fits"))
    queue = await _queue(monkeypatch, passes=[later], decisions=[_decided("reject", 2 * DAY, 1)])
    assert queue.overridden_30d == 0
    # Rejected again after the opinion: that decision is the override.
    queue = await _queue(
        monkeypatch,
        passes=[later],
        decisions=[_decided("reject", 2 * DAY, 1), _decided("reject", DAY - 60, 1)],
    )
    assert queue.overridden_30d == 1
    # Of two opinions before a decision the newest is compared: the model changed its
    # mind to `fits`, and the acceptance agrees with it.
    queue = await _queue(
        monkeypatch,
        passes=[_opined(DAY, (1, "fits")), _opined(3 * DAY, (1, "does_not_fit"))],
        decisions=[_decided("accept", 60, 1), _decided("accept", 2 * DAY, 1)],
    )
    # The acceptance of two days ago came after the `does_not_fit` alone.
    assert queue.overridden_30d == 1


async def test_a_newer_unclear_opinion_is_the_one_compared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a decision counts against an older `fits` or `does_not_fit` while a
    newer row stored `unclear` on the same content before the decision."""
    passes = [
        _opined(DAY, (1, "unclear"), (2, "unclear")),
        _opined(3 * DAY, (1, "fits"), (2, "does_not_fit")),
    ]
    decisions = [_decided("reject", 60, 1), _decided("accept", 60, 2)]
    queue = await _queue(monkeypatch, passes=passes, decisions=decisions)
    assert _against(queue) == (0, _iso(NOW - 3 * DAY), "")
    # A decision between the two rows came after the older verdict alone.
    queue = await _queue(monkeypatch, passes=passes, decisions=[_decided("reject", 2 * DAY, 1)])
    assert queue.overridden_30d == 1


async def test_overridden_since_is_the_oldest_row_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither range at its bound: fails when the time is not the start of the oldest
    row read, a pass's or a request's, or is null while a row holds an opinion."""
    passes = [_opined(DAY, (1, "fits")), _pass(9 * DAY)]
    queue = await _queue(monkeypatch, passes=passes)
    assert _against(queue) == (0, _iso(NOW - 9 * DAY), "")
    older = _opined(12 * DAY, (2, "unclear"), request=True)
    queue = await _queue(monkeypatch, passes=passes, requests=[older])
    assert queue.overridden_since == _iso(NOW - 12 * DAY)
    # Only `unclear` opinions: the time is served, and no decision row is read.
    queue = await _queue(monkeypatch, requests=[older], decisions=[_decided("accept", 60, 2)])
    assert _against(queue) == (0, _iso(NOW - 12 * DAY), "")


async def test_a_range_at_its_row_bound_sets_overridden_since_and_earlier_decisions_are_not_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a range that returned as many rows as its bound does not move the
    time to the start of its oldest row, when the later of two such starts is not the
    one served, or when a decision before the time is counted: the rows that would
    hold its opinion were not read."""
    bound = codes.OPINION_LOOKBACK_ROWS
    passes = [_opined(DAY + n * 60, (1, "fits")) for n in range(bound)]
    oldest_pass = DAY + (bound - 1) * 60
    early, late = _decided("reject", 2 * DAY, 1), _decided("reject", 60, 1)
    request = _opined(5 * DAY, (1, "fits"), request=True)
    queue = await _queue(monkeypatch, passes=passes, requests=[request], decisions=[early, late])
    # The request of five days ago is older than the oldest pass read: the passes
    # between the two were not read, so the count starts at the oldest pass.
    assert _against(queue) == (1, _iso(NOW - oldest_pass), "")
    # One row under the bound: every pass was read, and the earlier decision counts
    # against the request's opinion.
    queue = await _queue(
        monkeypatch, passes=passes[:-1], requests=[request], decisions=[early, late]
    )
    assert _against(queue) == (2, _iso(NOW - 5 * DAY), "")
    # Both ranges at their bound: the later of the two starts.
    requests = [
        _opined(600 + n, (1, "fits"), request=True) for n in range(codes.REQUEST_LOOKBACK_ROWS)
    ]
    queue = await _queue(monkeypatch, passes=passes, requests=requests, decisions=[early, late])
    assert _against(queue) == (1, _iso(NOW - 600 - codes.REQUEST_LOOKBACK_ROWS + 1), "")


async def test_a_namespace_with_no_stored_opinion_reads_no_decision_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `decisions_by_people` is called, or `overridden_since` is not null,
    for a namespace whose rows hold no opinion: one that never ran in `assist` mode."""
    _store(monkeypatch, mode="findings", passes=[_pass(DAY), _pass(2 * DAY)])

    async def unread(*_: Any, **__: Any) -> Any:
        raise AssertionError("a decision row was read with no stored opinion")

    monkeypatch.setattr(store, "decisions_by_people", unread)
    out = await _status(sections=["proposals"])
    assert out.proposals is not None and _against(out.proposals) == (0, None, "")
    # Nor does a call that asks for the opinions alone, whatever the rows hold: the
    # count belongs to the `proposals` section.
    _store(monkeypatch, mode="findings", passes=[_opined(3 * DAY, (1, "fits"))])
    monkeypatch.setattr(store, "decisions_by_people", unread)
    out = await _status(sections=["opinions"])
    assert out.proposals is None and out.opinions is not None


async def test_more_than_5_000_matching_decisions_serve_no_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read cut at its bound is counted, which would read as the whole
    count, or when it serves a time beside the code."""
    assert codes.OVERRIDE_DECISION_ROWS == 5000
    said = [_opined(3 * DAY, (1, "fits"))]
    many = [_decided("reject", 60 + n, 1) for n in range(5001)]
    queue = await _queue(monkeypatch, passes=said, decisions=many)
    assert _against(queue) == (0, None, "too_large")
    # At the bound the count is whole.
    queue = await _queue(monkeypatch, passes=said, decisions=many[:5000])
    assert _against(queue) == (5000, _iso(NOW - 3 * DAY), "")


class _Slices:
    """A client that answers each statement with as many rows as it asks for."""

    def __init__(self, each: int) -> None:
        self.each = each
        self.asked: list[tuple[int, int]] = []

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
        self.asked.append((len(params["ids"]), params["lim"]))
        row = {"event_type": "memory.proposal_reject", "decided_ms": 1, "content_sha256": ""}
        return [{**row, "id": params["ids"][0]}] * min(self.each, params["lim"])


async def test_the_decision_read_stops_once_it_is_over_its_bound() -> None:
    """Fails when a slice is read after the rows passed the bound, or when the slices
    together may return more than one row over it."""
    ids = [str(uuid.UUID(int=n)) for n in range(4000)]
    ch = _Slices(each=10_000)
    rows = await store.decisions_by_people(ORG, NS, ids, since_s=0, limit=5000, ch=ch)
    assert len(rows) == 5001 and len(ch.asked) == 1 and ch.asked[0][1] == 5001
    # Under the bound every slice is read, each for what is left of it.
    ch = _Slices(each=7)
    rows = await store.decisions_by_people(ORG, NS, ids, since_s=0, limit=5000, ch=ch)
    assert len(ch.asked) > 1 and sum(n for n, _ in ch.asked) == 4000
    assert [lim for _, lim in ch.asked] == [5001 - 7 * i for i in range(len(ch.asked))]
    assert len(rows) == 7 * len(ch.asked)
    assert await store.decisions_by_people(ORG, NS, [], since_s=0, limit=5000, ch=ch) == []


async def test_the_lookback_is_read_once_a_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the opinions and the count of overridden ones each read the stored
    opinions: a call would read both ranges of the ledger twice."""
    said = _opined(3 * DAY, (1, "fits"), (2, "does_not_fit"))
    _store(
        monkeypatch,
        mode="assist",
        guide=GUIDE.model_copy(update={"revision": 3}),
        passes=[said],
        decisions=[_decided("accept", DAY, 2)],
    )
    reads: list[str] = []
    pass_rows, request_rows = run.pass_rows, run.request_rows

    async def passes(org: str, namespaces: list[str], lower: int, limit: int) -> list[Any]:
        if limit == codes.OPINION_LOOKBACK_ROWS:
            reads.append("passes")
        return await pass_rows(org, namespaces, lower, limit)

    async def requests(org: str, namespaces: list[str], lower: int, each: int) -> list[Any]:
        if each == codes.REQUEST_LOOKBACK_ROWS:
            reads.append("requests")
        return await request_rows(org, namespaces, lower, each)

    async def opinion_rows(org: str, ns: str, *, limit: int, **_: Any) -> list[Any]:
        # Proposal 1 still waits, on the content the model read.
        return [{"id": _id(1), "memory_key": "k1", "version": 1, "content_sha256": _sha(1)}]

    monkeypatch.setattr(run, "pass_rows", passes)
    monkeypatch.setattr(run, "request_rows", requests)
    monkeypatch.setattr(store, "opinion_rows", opinion_rows)
    out = await _status(sections=["proposals", "opinions"])
    assert out.proposals is not None and out.opinions is not None
    # Both readers were served from the one read.
    assert [o.memory_id for o in out.opinions.items] == [_id(1)]
    assert (out.proposals.with_opinion, out.proposals.overridden_30d) == (1, 1)
    assert sorted(reads) == ["passes", "requests"]


async def test_the_scheduled_pass_counts_no_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the counts a scheduled pass stores read the stored opinions or a
    decision row: the pass stores how many proposals wait, and nothing of an opinion."""
    _store(monkeypatch, queue=(4, 2), passes=[_opined(DAY, (1, "fits"))])

    async def unread(*_: Any, **__: Any) -> Any:
        raise AssertionError("the scheduled pass read the stored opinions")

    monkeypatch.setattr(run, "pass_rows", unread)
    monkeypatch.setattr(run, "request_rows", unread)
    monkeypatch.setattr(store, "decisions_by_people", unread)
    assert await curator_status.count_sections(ORG, NS, ["proposals"], 20) == {"proposals": (4, "")}


@needs_clickhouse
async def test_a_policy_rejection_of_fits_is_not_an_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Over the statement: fails when a rejection by the review policy, by a service
    account or by an actor of neither kind counts against a `fits` opinion, when a
    decision in another namespace or on a proposal the read does not name is
    returned, or when a person's decision is left out."""
    ch = LocalCH(
        ddl("audit_log"),
        _decision("memory.proposal_reject", 1, actor="process:proposal_policy", n=1),
        _decision("memory.proposal_reject", 1, actor="process:deploy-bot", n=2),
        _decision("memory.proposal_reject", 1, actor="agent:writer", n=3),
        _decision("memory.proposal_reject", 1, actor="human:dana", n=4),
        _decision("memory.proposal_reject", 1, "other", actor="human:dana", n=4),
        _decision("memory.proposal_reject", 1, actor="human:dana", n=5),
        _decision("memory.set", 1, actor="human:dana", n=4),
    )
    real = store.decisions_by_people
    wall = int(datetime.now(UTC).timestamp())
    said = _opined(3 * DAY, *[(n, "fits") for n in (1, 2, 3, 4)], now=wall)
    _store(monkeypatch, passes=[said])

    async def over_the_table(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return await real(*args, **kwargs, ch=ch)

    monkeypatch.setattr(store, "decisions_by_people", over_the_table)
    rows = await over_the_table(ORG, NS, [_id(n) for n in (1, 2, 3, 4)], since_s=0, limit=50)
    assert [(r["event_type"], r["id"], r["content_sha256"]) for r in rows] == [
        ("memory.proposal_reject", _id(4), _sha(4))
    ]
    out = await _status(sections=["proposals"])
    assert out.proposals is not None and out.proposals.overridden_30d == 1


@needs_clickhouse
async def test_the_decision_rows_are_read_inside_the_window_and_from_the_time_named() -> None:
    """Over the statement: fails when a decision older than 30 days, or one before
    the time the read names, is returned."""
    ch = LocalCH(
        ddl("audit_log"),
        _decision("memory.proposal_accept", 1, n=1),
        _decision("memory.proposal_accept", 12, n=1),
        _decision("memory.proposal_accept", 31, n=1),
    )
    wall = int(datetime.now(UTC).timestamp())

    async def ages(since_s: int) -> list[int]:
        rows = await store.decisions_by_people(ORG, NS, [_id(1)], since_s=since_s, limit=50, ch=ch)
        return sorted(round((wall * 1000 - r["decided_ms"]) / (DAY * 1000)) for r in rows)

    assert await ages(0) == [1, 12]
    assert await ages(wall - 5 * DAY) == [1]


@needs_clickhouse
async def test_the_new_counts_follow_the_scope_rule_of_decided_7d(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Over the statement: fails when `decided_7d` differs from the two 7-day counts,
    when a rejection by the review policy is left out, when a decision 8 days old is
    in a 7-day count or one 31 days old in a 30-day count, or when a row of another
    namespace or another event is counted. Every decision of the namespace counts,
    whoever made it and whatever proposal it is on."""
    ch = LocalCH(
        ddl("audit_log"),
        _decision("memory.proposal_accept", 1, n=1),
        _decision("memory.proposal_accept", 2, actor="human:other", n=2),
        _decision("memory.proposal_reject", 3, actor="process:proposal_policy", n=3),
        _decision("memory.proposal_reject", 6, actor="process:deploy-bot", n=4),
        _decision("memory.proposal_reject", 6, n=4),
        _decision("memory.proposal_reject", 8, n=5),
        _decision("memory.proposal_accept", 29, n=6),
        _decision("memory.proposal_accept", 31, n=7),
        _decision("memory.proposal_accept", 1, "other", n=1),
        _decision("memory.proposal_file", 1, n=8),
        _decision("memory.set", 1, n=9),
    )
    counts = await store.proposal_decisions(ORG, NS, ch=ch)
    assert counts == {"accepted_7d": 2, "rejected_7d": 3, "accepted_30d": 3, "rejected_30d": 4}
    real = store.proposal_decisions
    _store(monkeypatch)

    async def over_the_table(org: str, ns: str) -> dict[str, int]:
        return await real(org, ns, ch=ch)

    monkeypatch.setattr(store, "proposal_decisions", over_the_table)
    out = await _status(sections=["proposals"])
    assert out.proposals is not None
    assert out.proposals.decided_7d == 5 == counts["accepted_7d"] + counts["rejected_7d"]


@needs_clickhouse
async def test_a_rejection_its_undo_reopened_is_no_decision() -> None:
    """Over the statement: fails when a rejection that a reopen (the rejection's Undo)
    followed on the same proposal is counted, or when a decision made after the reopen,
    or a rejection no reopen followed, is not. Proposal 4's rejection is older than the
    window: its reopen inside it is no decision either."""
    ch = LocalCH(
        ddl("audit_log"),
        # Rejected, then undone: waits again.
        _decision("memory.proposal_reject", 3, n=1),
        _decision("memory.proposal_reopen", 2, n=1),
        # Rejected, undone, then rejected again: one rejection stands.
        _decision("memory.proposal_reject", 5, n=2),
        _decision("memory.proposal_reopen", 4, n=2),
        _decision("memory.proposal_reject", 1, n=2),
        # Rejected, undone, then accepted: one acceptance stands.
        _decision("memory.proposal_reject", 6, n=3),
        _decision("memory.proposal_reopen", 5, n=3),
        _decision("memory.proposal_accept", 2, n=3),
        _decision("memory.proposal_reopen", 5, n=4),
        # Rejected 20 days ago and never undone, while another proposal's Undo came after.
        _decision("memory.proposal_reject", 20, n=5),
    )
    assert await store.proposal_decisions(ORG, NS, ch=ch) == {
        "accepted_7d": 1,
        "rejected_7d": 1,
        "accepted_30d": 1,
        "rejected_30d": 2,
    }


@needs_clickhouse
async def test_the_decision_rows_of_people_carry_every_reopen() -> None:
    """Over the statement: fails when a reopen is left out because its actor is not a
    person, or when an acceptance or a rejection by one that is not a person is read."""
    ch = LocalCH(
        ddl("audit_log"),
        _decision("memory.proposal_reject", 3, actor="human:dana", n=1),
        _decision("memory.proposal_reopen", 2, actor="process:sa:admin-bot", n=1),
        _decision("memory.proposal_reject", 1, actor="process:proposal_policy", n=1),
    )
    rows = await store.decisions_by_people(ORG, NS, [_id(1)], since_s=0, limit=50, ch=ch)
    assert sorted((r["event_type"], r["id"]) for r in rows) == [
        ("memory.proposal_reject", _id(1)),
        ("memory.proposal_reopen", _id(1)),
    ]


# ---------------------------------------------------------------- the drafts decided

# An id as the review writes it after the marker, and in the other spellings ClickHouse
# and the domain's rule both read as one.
_FACT = "0a1b2c3d-0000-4000-8000-00000000000f"
_REASONS = (
    f"rewritten:{_FACT}",
    f"rewritten:{_FACT.upper()}",
    f"rewritten:{_FACT.replace('-', '')}",
    "rewritten:",
    "rewritten:not-an-id",
    f"rewritten:{_FACT[:-1]}",
    f"rewritten: {_FACT}",
    f"rewritten:{_FACT} ",
    f"Rewritten:{_FACT}",
    f"was rewritten:{_FACT}",
    "rewritten by hand",
    "",
)


@needs_clickhouse
async def test_the_statements_marker_rule_is_the_domains() -> None:
    """Over the statement: fails when it and `rewritten_fact` disagree on a row, for
    each reason and status of the table. A draft a build without the rewrite stored
    as rejected with the marker and an id is such a row, and counts as rewritten."""
    cases = [(status, reason) for status in ("rejected", "promoted") for reason in _REASONS]
    ch = LocalCH(
        ddl("learnings_queue"),
        *[
            _queued(n, status, reason=reason, ns=f"case-{n}")
            for n, (status, reason) in enumerate(cases)
        ],
    )
    assert codes.rewritten_fact("rejected", _REASONS[0]) == _FACT
    for n, (status, reason) in enumerate(cases):
        rewritten = bool(codes.rewritten_fact(status, reason))
        assert await learnings.curator_draft_decisions(ORG, f"case-{n}", ch=ch) == {
            "accepted_30d": int(status == "promoted"),
            "rewritten_30d": int(rewritten),
            "rejected_30d": int(status == "rejected" and not rewritten),
        }, (status, reason)


@needs_clickhouse
async def test_draft_counts_read_the_kind_and_the_window() -> None:
    """Over the statement: fails when a candidate of another kind under a draft-shaped
    key, a draft decided 31 days ago, a pending draft, another namespace's draft or an
    older version of a decided one is counted."""
    marker = f"rewritten:{_FACT}"
    ch = LocalCH(
        ddl("learnings_queue"),
        _queued(1, "promoted"),
        _queued(2, "rejected", reason="not what the page says", decided_days=29),
        _queued(3, "rejected", reason=marker),
        _queued(4, "promoted", kind="knowledge_gap"),
        _queued(5, "rejected", kind="memory_supporters", reason=marker),
        _queued(6, "promoted", decided_days=31),
        _queued(7, "rejected", reason=marker, decided_days=31),
        _queued(8),
        _queued(9, "promoted", ns="other"),
        # Pending, then rejected: counted once, at its newest version.
        _queued(10),
        _queued(10, "rejected", version=9),
    )
    assert await learnings.curator_draft_decisions(ORG, NS, ch=ch) == {
        "accepted_30d": 1,
        "rejected_30d": 2,
        "rewritten_30d": 1,
    }
    assert await learnings.curator_draft_decisions(ORG, "empty", ch=ch) == {
        "accepted_30d": 0,
        "rejected_30d": 0,
        "rewritten_30d": 0,
    }


async def test_the_draft_decisions_are_served_when_the_open_drafts_are_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a failed read of the open drafts takes the three counts with it,
    when the counts are served as zeros after their own read failed, or when the
    section is asked for and they are not read."""
    _store(monkeypatch, mode="off")
    _draft_reads(monkeypatch, rows=[_draft(1)], decided=(1, 2, 3))
    out = (await _status(sections=["drafts"])).drafts
    assert out is not None and (out.open, out.unavailable) == (1, "")
    assert (out.accepted_30d, out.rejected_30d, out.rewritten_30d) == (1, 2, 3)

    async def unread(*_: Any, **__: Any) -> Any:
        raise BackendUnavailableError("the queue could not be read")

    monkeypatch.setattr(learnings, "pending_curator_drafts", unread)
    degradations.begin()
    out = (await _status(sections=["drafts"])).drafts
    assert out is not None and (out.open, out.items, out.unavailable) == (0, [], "unreadable")
    assert (out.accepted_30d, out.rejected_30d, out.rewritten_30d) == (1, 2, 3)

    _draft_reads(monkeypatch, rows=[_draft(1)], decided=BackendUnavailableError("no count"))
    out = (await _status(sections=["drafts"])).drafts
    assert out is not None and out.unavailable == "unreadable"
    assert (out.accepted_30d, out.rejected_30d, out.rewritten_30d) == (0, 0, 0)


@needs_clickhouse
async def test_a_marker_reason_an_older_build_stored_counts_as_rewritten() -> None:
    """Over the statement: a build without the rewrite stores a rejection whose reason a
    person typed as the marker and an id. Fails when that draft is not counted under
    `rewritten_30d`, or is counted under `rejected_30d` as well: the rule the
    rolling-upgrades page states for the counts."""
    typed = f"{codes.REWRITTEN_PREFIX}{_id(77)}"
    ch = LocalCH(
        ddl("learnings_queue"),
        _queued(1, "rejected", reason=typed),
        _queued(2, "rejected", reason="rewritten by hand"),
    )
    assert await learnings.curator_draft_decisions(ORG, NS, ch=ch) == {
        "accepted_30d": 0,
        "rejected_30d": 1,
        "rewritten_30d": 1,
    }


def test_the_rolling_upgrades_page_states_the_rewritten_draft_rule() -> None:
    """Fails when the rule on a rewritten draft leaves the page, or stops stating what
    a build without the rewrite does with the decision, the stored row and a typed
    reason, how the counts read such a row, and what a rollback leaves."""
    page = (
        Path(__file__).resolve().parents[2] / "docs/architecture/rolling-upgrades.md"
    ).read_text()
    rule = re.search(
        r"^\d+\. \*\*A rewritten draft and the count of them\*\*(.*?)(?=^\d+\. \*\*|^## )",
        page,
        re.S | re.M,
    )
    assert rule is not None
    text = " ".join(rule.group(1).split())
    assert "no migration" in text
    assert f"`{codes.REWRITTEN_PREFIX}`" in text
    assert "refuses the decision `rewrite` at validation" in text
    assert "reads a rewritten draft as rejected, which is how it is stored" in text
    assert "as any other reason" in text
    assert "counts it under `rewritten_30d` and not under `rejected_30d`" in text
    assert "under the caller's own token" in text
    assert "After a rollback" in text
