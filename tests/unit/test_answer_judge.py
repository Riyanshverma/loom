"""The sampled online answer judge (server/assistant/app/answer_judge.py).

A finished, recorded answer is graded only while server-side LLM jobs run, with consent
`all` on every namespace whose text it read, a passing calibration for the fingerprint in
force, a model of another family whose key is set, called alone, spend left under the
judge's share of the home namespace's cap and its answer row still stored. Each criterion
is one blind call through `grade`, the path the calibration bench calls too, judged by
every namespace whose text it carries, and the one write is a judge row that copies the
stored answer row's `ts` and `retention_days`. CH-free: every store is patched.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections import Counter
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.assistant.app import agent, evidence, runtime
from server.assistant.app import answer_judge as aj
from server.assistant.app.feedback import Labeler
from server.assistant.app.tools import Receipt
from server.assistant.domain.answer_set import AnswerSet
from server.assistant.domain.feedback import answer_digest
from server.assistant.store import feedback as feedback_store
from server.core import instances
from server.core.errors import ProviderUnavailableError
from server.erasure.app import ledger_reads
from server.llm import client as llm_client
from server.llm import customer, endpoint_posture
from server.llm.fallback import FallbackLLMClient
from server.memory.domain.provenance import PIPELINE_ACTORS
from server.observability import budget, capture_consent, genai, metrics
from server.observability.judge_trust import SNAPSHOT_MAX_CHARS, parse_snapshot, snapshot_json
from server.observability.worker_queue import LoopBoundQueue
from server.settings import settings
from server.settings.budgets import llm_max_tokens
from server.settings.catalog import AssistantSettings
from tests.unit.posture_world import WireLLM
from tests.unit.posture_world import sent as sent  # the fixture

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT / "bench" / "fixtures" / "judge_trust" / "snapshot.json"
ORG, HOME, READ, CODE = "acme", "support", "policies", "code-acme"
ASKER = "ada@example.com"
ANSWERED = datetime(2026, 3, 1, 12, 0, 0, 125000)
STORED_TS = datetime(2026, 3, 1, 12, 0, 1, 500000)
STORED_RETENTION = 90  # the record's, below the live setting's default of 365
JUDGE_MODEL = "judge-model-1"
QUESTION = "Which port does the server listen on?"
ANSWER = "It listens on port 7777 [doc:kb://acme/guide.md § Ports]."
HASH = answer_digest(ANSWER)
YES = {"supported": "yes", "answers_question": "yes", "conclusion_first": "yes"}
JSON_REPLY = {"type": "json_object"}
# The family rule itself, before the fixture patches it.
REAL_FAMILY = aj._family


@dataclasses.dataclass
class _Reply:
    text: str


class FakeJudge:
    """A judge client answering each criterion's call with its verdict in `verdicts`,
    recording every call and the span identity it ran under; `raises` fails every call."""

    def __init__(self, order: list[str]) -> None:
        self.order = order
        self.verdicts = dict(YES)
        self.raises: Exception | None = None
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.identities: list[dict[str, str]] = []

    async def complete(self, system: str, user: str, **kw: Any) -> _Reply:
        self.order.append("call")
        self.calls.append((system, user, kw))
        self.identities.append(dict(genai._identity.get() or {}))
        if self.raises is not None:
            raise self.raises
        criterion = next(c for c in aj.CRITERIA if system == aj.judge_files().system_for(c))
        return _Reply(json.dumps({"reason": "", "verdict": self.verdicts[criterion]}))


@dataclasses.dataclass
class World:
    """What the patched stores answer and what they were asked."""

    order: list[str] = dataclasses.field(default_factory=list)
    judge: FakeJudge = dataclasses.field(init=False)
    models: list[str] = dataclasses.field(default_factory=list)
    consent: dict[str, str] = dataclasses.field(default_factory=dict)
    consent_raises: bool = False
    consent_asked: list[list[str]] = dataclasses.field(default_factory=list)
    fleet: bool = True
    over_cap: bool = False
    caps: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    # What each answer row read answers, in order; the item's row once they run out.
    answer_rows: list[dict[str, Any] | None] = dataclasses.field(default_factory=list)
    reads: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    rows: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    costs: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    judgments: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    feedback: list[tuple[str, str]] = dataclasses.field(default_factory=list)

    def __post_init__(self) -> None:
        self.judge = FakeJudge(self.order)


def calibration(**changes: Any) -> str:
    """The sample trust snapshot, passing, for the judge fingerprint in force."""
    sample = parse_snapshot(SAMPLE.read_text(encoding="utf-8"))
    changes.setdefault("fingerprint", aj.fingerprint_in_force())
    return snapshot_json(dataclasses.replace(sample, **changes))


def ready(monkeypatch: pytest.MonkeyPatch, **settings_values: Any) -> None:
    """Set judge settings, then the calibration for the fingerprint they make."""
    for name, value in settings_values.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(settings, "answer_judge_calibration", calibration())


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    """A ready judge at rate 1 on a model of another family (`_family` patched), the
    assistant on the offline provider, consent `all`, every replica migrated, spend left
    and the answer row stored."""
    w = World()
    monkeypatch.setattr(settings, "assistant_provider", "fake")
    monkeypatch.setattr(settings, "assistant_model", "")
    monkeypatch.setattr(settings, "llm_max_tokens_overrides", "")
    monkeypatch.setattr(settings, "answer_judge_sample_rate", 1.0)
    monkeypatch.setattr(settings, "answer_judge_cap_share", 0.05)
    monkeypatch.setattr(aj, "provider_key_missing", lambda provider: False)
    monkeypatch.setattr(aj, "_family", lambda model, provider: model)
    ready(monkeypatch, answer_judge_model=JUDGE_MODEL, answer_judge_max_input_tokens=32_000)
    monkeypatch.setattr(aj, "_skips", Counter())
    monkeypatch.setattr(aj, "_judged", 0)
    monkeypatch.setattr(aj, "_dropped_shutdown", 0)
    aj._snapshot.cache_clear()

    async def resolve_most_restrictive(org: str, namespaces: list[str]) -> str:
        w.consent_asked.append(list(namespaces))
        if w.consent_raises:
            raise RuntimeError("consent store unreachable")
        levels = [w.consent.get(ns, "all") for ns in namespaces]
        return min(levels, key=("off", "query", "all").index)

    async def flush_now() -> None:
        w.order.append("flush")

    async def namespace_over_cap(org: str, namespace: str, **kw: Any) -> bool:
        w.order.append("cap")
        w.caps.append({"org": org, "namespace": namespace, **kw})
        return w.over_cap

    async def answer_by_run(org: str, run_id: str, *, retention: int) -> dict[str, Any] | None:
        w.order.append("read")
        w.reads.append((org, run_id))
        if w.answer_rows:
            return w.answer_rows.pop(0)
        return {"answer_sha256": HASH, "ts": STORED_TS, "retention_days": STORED_RETENTION}

    async def insert_rows(rows: list[dict[str, Any]]) -> None:
        w.order.append("insert")
        w.rows.extend(rows)

    async def unfinished_since(org: str, since_s: int, margin_s: int) -> list[dict[str, Any]]:
        return []  # no erasure passed the answer, so its record is written

    def client_for(model: str) -> FakeJudge:
        w.models.append(model)
        return w.judge

    monkeypatch.setattr(capture_consent, "resolve_most_restrictive", resolve_most_restrictive)
    monkeypatch.setattr(instances, "every_live_replica_at", lambda migration: w.fleet)
    monkeypatch.setattr(aj, "get_emitter", lambda: SimpleNamespace(flush_now=flush_now))
    monkeypatch.setattr(budget, "namespace_over_cap", namespace_over_cap)
    monkeypatch.setattr(feedback_store, "answer_by_run", answer_by_run)
    monkeypatch.setattr(feedback_store, "insert_rows", insert_rows)
    monkeypatch.setattr(ledger_reads, "unfinished_since", unfinished_since)
    monkeypatch.setattr(aj, "get_llm_client_without_fallback", client_for)
    monkeypatch.setattr(aj, "emit_worker_cost_event_for", lambda **kw: w.costs.append(kw))
    monkeypatch.setattr(
        metrics,
        "record_answer_judgment",
        lambda *, outcome, reason: w.judgments.append((outcome, reason)),
    )
    monkeypatch.setattr(
        metrics,
        "record_answer_feedback",
        lambda *, label, labeler_kind: w.feedback.append((label, labeler_kind)),
    )
    return w


@pytest.fixture
async def stalled(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[LoopBoundQueue]:
    """The judge's queue with a worker that never finishes an item, so what is queued
    stays queued."""

    async def never(item: Any) -> None:
        await asyncio.Event().wait()

    q = LoopBoundQueue(name="answer-judge-test", maxsize=aj._MAX_QUEUE, handle=never, traced=True)
    monkeypatch.setattr(aj, "_q", q)
    yield q
    await q.stop_worker()


def _item(**kw: Any) -> aj.QueuedAnswer:
    base: dict[str, Any] = {
        "org": ORG,
        "namespace": HOME,
        "namespaces_read": (HOME, READ),
        "carried": frozenset({(ORG, READ)}),
        "run_id": "run-1",
        "answered_at": ANSWERED,
        "answer_sha256": HASH,
        "user_id": ASKER,
        "question": QUESTION,
        "answer": ANSWER,
        "evidence": ("The server listens on port 7777.",),
    }
    return aj.QueuedAnswer(**{**base, **kw})


def _sampled_id(sampled: bool = True) -> str:
    return next(r for r in (f"run-{i}" for i in range(1000)) if aj._sampled(r) is sampled)


def _systems() -> list[str]:
    return [aj.judge_files().system_for(c) for c in aj.CRITERIA]


# ----- Settings ---------------------------------------------------------------------


def test_the_judge_is_off_by_default_and_its_calibration_fits_a_snapshot() -> None:
    fields = AssistantSettings.model_fields
    assert fields["answer_judge_sample_rate"].default == 0.0
    assert fields["answer_judge_calibration"].default == ""
    assert fields["answer_judge_cap_share"].default == 0.05
    metadata = fields["answer_judge_calibration"].metadata
    assert [m.max_length for m in metadata if hasattr(m, "max_length")] == [SNAPSHOT_MAX_CHARS]


# ----- Sampling ---------------------------------------------------------------------


def test_sampling_is_deterministic_on_the_run_id(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [f"run-{i}" for i in range(10_000)]
    monkeypatch.setattr(settings, "answer_judge_sample_rate", 0.5)
    sampled = [aj._sampled(r) for r in ids]
    assert sampled == [aj._sampled(r) for r in ids]
    assert abs(sum(sampled) / len(ids) - 0.5) <= 0.03
    monkeypatch.setattr(settings, "answer_judge_sample_rate", 1.0)
    assert all(aj._sampled(r) for r in ids)
    monkeypatch.setattr(settings, "answer_judge_sample_rate", 0.0)
    assert not any(aj._sampled(r) for r in ids)


def test_an_off_judge_counts_nothing_and_a_sampled_out_run_counts_its_rate(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "answer_judge_sample_rate", 0.0)
    assert not aj.wants("run-1")
    assert (aj._skips, world.judgments) == (Counter(), [])
    monkeypatch.setattr(settings, "answer_judge_sample_rate", 0.5)
    assert not aj.wants(_sampled_id(False))
    assert aj.wants(_sampled_id())
    assert (aj._skips, world.judgments) == (Counter(rate=1), [("skipped", "rate")])


# ----- Readiness --------------------------------------------------------------------


def _same_family(mp: pytest.MonkeyPatch) -> None:
    mp.setattr(aj, "_family", REAL_FAMILY)
    mp.setattr(settings, "answer_judge_model", "fake-judge-1")  # the assistant is fake too


CASES: list[tuple[str, Callable[[pytest.MonkeyPatch], None]]] = [
    ("llm_disabled", lambda mp: mp.setattr(settings, "llm_provider", "none")),
    ("no_model", lambda mp: mp.setattr(settings, "answer_judge_model", "")),
    ("no_key", lambda mp: mp.setattr(aj, "provider_key_missing", lambda provider: True)),
    ("same_family", _same_family),
    ("no_calibration", lambda mp: mp.setattr(settings, "answer_judge_calibration", "")),
    ("no_calibration", lambda mp: mp.setattr(settings, "answer_judge_calibration", "{nope")),
    (
        "calibration_mismatch",
        lambda mp: mp.setattr(
            settings, "answer_judge_calibration", calibration(fingerprint="jf1:" + "0" * 32)
        ),
    ),
    (
        "calibration_failing",
        lambda mp: mp.setattr(
            settings, "answer_judge_calibration", calibration(agreement_lower=0.5)
        ),
    ),
]


@pytest.mark.parametrize(("reason", "change"), CASES)
def test_each_reason_the_judge_is_not_ready(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    change: Callable[[pytest.MonkeyPatch], None],
) -> None:
    assert aj.readiness() == (True, "")
    change(monkeypatch)
    assert aj.readiness() == (False, reason)
    assert reason in aj.UNREADY
    assert aj.status()["ready"] is False and aj.status()["reason"] == reason


def test_a_routed_model_name_is_read_by_its_bare_name() -> None:
    assert REAL_FAMILY("bedrock:us.anthropic.claude-sonnet-4", "bedrock") == "anthropic"
    assert REAL_FAMILY("global.anthropic.claude-opus-4", "bedrock") == "anthropic"
    assert REAL_FAMILY("claude-sonnet-4", "anthropic") == "anthropic"
    assert REAL_FAMILY("gpt-5.1", "openai") == "openai"
    assert REAL_FAMILY("vertex:gemini-3.5-flash", "vertex") == "vertex"
    assert REAL_FAMILY("llama-3.3-70b", "local") == "local"


def test_an_unready_judge_queues_nothing_and_calls_no_model(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "answer_judge_sample_rate", 0.5)
    monkeypatch.setattr(settings, "answer_judge_calibration", "")
    aj.offer(_item(run_id=_sampled_id()))
    assert (aj._q.qsize(), aj._skips, world.judge.calls) == (0, Counter(unready=1), [])


# ----- The answer hook --------------------------------------------------------------

LABELER = Labeler(key=ASKER, kind="person", user_id=ASKER, actor="human:ada")
DOC = "kb://acme/guide.md"
GET = Receipt(
    "knowledge.get",
    {"namespace": HOME, "source_uri": DOC},
    {
        "found": True,
        "source_uri": DOC,
        "content": "The server listens on port 7777.",
        "sections": [{"section": "Ports"}],
    },
    "model_tool",
    1,
)


def _ticket() -> runtime.Ticket:
    return runtime.Ticket(
        org=ORG,
        namespace=HOME,
        token="t",
        slot=1,
        asker="",
        answer_set=AnswerSet(HOME, (HOME, READ)),
        reader_digest="reader",
        asker_labeler=LABELER,
    )


def _answer() -> runtime.Answer:
    # A read after the text's last check, such as a correction turn's whose first text the
    # answer kept, gives the judge no evidence.
    checked = evidence.check(ANSWER, [GET], unknown_names=[], require_quotes=False)
    state = agent.State(
        receipts=[GET, _search("later", 1)], carried={(ORG, READ), (ORG, CODE)}, checked=checked
    )
    return runtime.Answer(
        AnswerSet(HOME, (HOME, READ)),
        run_id=state.run_id,
        question=QUESTION,
        text=[ANSWER],
        state=state,
    )


async def test_the_hook_does_no_judge_work_for_an_answer_the_judge_will_not_grade(
    world: World, monkeypatch: pytest.MonkeyPatch, stalled: LoopBoundQueue
) -> None:
    def evidence_for(*args: Any) -> tuple[str, ...]:
        raise AssertionError("the receipts were walked")

    monkeypatch.setattr(aj, "evidence_for", evidence_for)
    monkeypatch.setattr(settings, "answer_judge_sample_rate", 0.0)
    assert await runtime._record(_ticket(), _answer()) and aj._skips == Counter()
    monkeypatch.setattr(settings, "answer_judge_sample_rate", 1.0)
    monkeypatch.setattr(settings, "answer_judge_calibration", "")
    assert await runtime._record(_ticket(), _answer()) and aj._skips == Counter(unready=1)
    assert stalled.qsize() == 0


async def test_the_hook_queues_a_recorded_answer_as_its_row_holds_it(
    world: World, stalled: LoopBoundQueue
) -> None:
    answer = _answer()
    assert await runtime._record(_ticket(), answer)
    assert stalled.queue is not None and stalled.qsize() == 1
    item = stalled.queue.get_nowait()
    [row] = world.rows
    assert item == aj.QueuedAnswer(
        org=ORG,
        namespace=HOME,
        namespaces_read=(HOME, READ),
        carried=frozenset({(ORG, READ), (ORG, CODE)}),
        run_id=answer.run_id,
        answered_at=row["answered_at"],
        answer_sha256=row["answer_sha256"],
        user_id=ASKER,
        question=QUESTION,
        answer=ANSWER,
        evidence=("The server listens on port 7777.",),
    )
    assert QUESTION not in repr(item) and ANSWER not in repr(item)


# ----- The checks, in order ---------------------------------------------------------


async def test_the_judge_client_has_no_fallback_and_a_provider_error_writes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "llm_fallback_model", "fake-other-1")
    ready(monkeypatch, answer_judge_model="fake-judge-1")
    built: list[Any] = []

    def client_for(model: str) -> FakeJudge:
        built.append(llm_client.get_llm_client_without_fallback(model))
        return world.judge

    monkeypatch.setattr(aj, "get_llm_client_without_fallback", client_for)
    await aj._judge_one(_item())
    # The control: the stage client any other judge would take carries the fallback.
    assert isinstance(llm_client.get_llm_client_for_model("fake-judge-1"), FallbackLLMClient)
    assert len(built) == 1 and not isinstance(built[0], FallbackLLMClient)
    assert len(world.rows) == 1
    world.judge.raises = ProviderUnavailableError("the provider did not answer")
    await aj._judge_counted(_item(run_id="run-2"))
    assert aj._skips == Counter(error=1) and len(world.rows) == 1
    assert len(built) == 2 and len(world.judge.calls) == 4


@pytest.mark.parametrize("raises", [False, True])
async def test_without_consent_all_on_every_namespace_read_no_text_is_used(
    world: World, monkeypatch: pytest.MonkeyPatch, raises: bool
) -> None:
    def untouched(*args: Any, **kw: Any) -> Any:
        raise AssertionError("the answer's text was used")

    monkeypatch.setattr(aj, "grade", untouched)
    monkeypatch.setattr(aj, "user_prompt", untouched)
    world.consent[READ] = "query"
    world.consent_raises = raises
    await aj._judge_one(_item())
    assert world.consent_asked == [[HOME, READ]]
    assert (aj._skips, world.judge.calls, world.rows) == (Counter(no_consent=1), [], [])


@pytest.mark.parametrize(
    ("carried", "asked"),
    [
        ((ORG, CODE), [[HOME, READ, CODE]]),
        (("beta", "shared"), [[HOME, READ], ["shared"]]),
        ((ORG, endpoint_posture.UNNAMED), []),
    ],
    ids=["code", "another-org", "unnamed"],
)
async def test_a_scope_the_answers_turns_carried_needs_consent_all_too(
    world: World, carried: tuple[str, str], asked: list[list[str]]
) -> None:
    # Text of no single namespace, such as a mirror's documents, has no consent to read.
    world.consent.update({CODE: "query", "shared": "query"})
    await aj._judge_one(_item(carried=frozenset({(ORG, READ), carried})))
    assert world.consent_asked == asked
    assert (aj._skips, world.judge.calls, world.rows) == (Counter(no_consent=1), [], [])


async def test_a_carried_restricted_scope_sends_nothing_to_a_keyless_plain_http_judge(
    world: World, monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
) -> None:
    """The home namespace is open, but the answer's turns carried a restricted one: each
    judge call is judged by it too, as the answer's turns were, and none is sent."""
    judge = WireLLM(sent, json.dumps({"verdict": "yes"}))
    monkeypatch.setattr(aj, "get_llm_client_without_fallback", lambda model: judge)
    await aj._judge_one(_item(carried=frozenset({(ORG, READ), (ORG, "secret")})))
    assert (sent, aj._skips, world.rows) == ([], Counter(held=1), [])
    await aj._judge_one(_item(run_id="run-2"))
    assert len(sent) == len(aj.CRITERIA) and len(world.rows) == 1


async def test_a_spent_share_skips_after_flushing_this_processs_spend(world: World) -> None:
    world.over_cap = True
    await aj._judge_one(_item())
    assert world.caps == [
        {
            "org": ORG,
            "namespace": HOME,
            "operation": "worker.answer_judge",
            "share": 0.05,
            "fail_open": False,
        }
    ]
    assert world.order == ["flush", "cap"]
    assert (aj._skips, world.judge.calls, world.rows) == (Counter(cap=1), [], [])


async def test_a_rate_set_to_zero_skips_what_is_already_queued(
    world: World, monkeypatch: pytest.MonkeyPatch, stalled: LoopBoundQueue
) -> None:
    monkeypatch.setattr(settings, "answer_judge_sample_rate", 0.5)
    aj.offer(_item(run_id=_sampled_id()))
    assert stalled.queue is not None and stalled.qsize() == 1
    monkeypatch.setattr(settings, "answer_judge_sample_rate", 0.0)
    await aj._judge_one(stalled.queue.get_nowait())
    assert (aj._skips, world.judge.calls, world.order) == (Counter(rate=1), [], [])


async def test_a_replica_without_the_answer_table_migration_holds_every_judgment(
    world: World,
) -> None:
    world.fleet = False
    await aj._judge_one(_item())
    assert (aj._skips, world.judge.calls, world.caps, world.rows) == (
        Counter(gated=1),
        [],
        [],
        [],
    )


async def test_an_answer_over_the_input_budget_costs_no_call(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready(monkeypatch, answer_judge_max_input_tokens=1000)
    await aj._judge_one(_item(answer="x" * 20_000))
    assert (aj._skips, world.judge.calls, world.rows) == (Counter(too_large=1), [], [])


@pytest.mark.parametrize(
    "first", [None, {"answer_sha256": "b" * 64, "ts": STORED_TS}], ids=["erased", "another"]
)
async def test_an_answer_erased_while_it_waited_is_skipped_before_any_call(
    world: World, first: dict[str, Any] | None
) -> None:
    world.answer_rows = [first]
    await aj._judge_one(_item())
    assert (aj._skips, world.judge.calls, world.rows) == (Counter(gone=1), [], [])


async def test_an_answer_erased_during_the_calls_writes_no_row(world: World) -> None:
    world.answer_rows = [{"answer_sha256": HASH, "ts": STORED_TS}, None]
    await aj._judge_one(_item())
    assert len(world.judge.calls) == 3
    assert (aj._skips, world.rows) == (Counter(gone=1), [])
    assert world.reads == [(ORG, "run-1"), (ORG, "run-1")]
    assert world.order == ["flush", "cap", "read", "call", "call", "call", "read"]


async def test_a_held_org_writes_no_row_and_still_books_its_spend(world: World) -> None:
    world.judge.raises = customer.ModelCallsDisabled("model calls are off for acme")
    await aj._judge_one(_item())
    assert (aj._skips, world.rows, len(world.costs)) == (Counter(held=1), [], 1)


async def test_a_full_queue_counts_the_answer_it_drops(
    world: World, stalled: LoopBoundQueue
) -> None:
    for n in range(aj._MAX_QUEUE + 1):
        aj.offer(_item(run_id=f"run-{n}"))
    assert stalled.qsize() == aj._MAX_QUEUE
    assert aj._skips == Counter(queue_full=1)


async def test_shutdown_drops_the_backlog_and_counts_it(
    world: World, stalled: LoopBoundQueue
) -> None:
    for n in range(3):
        aj.offer(_item(run_id=f"run-{n}"))
    await aj.stop()
    assert aj.status()["dropped_shutdown"] == 3 and aj._q.qsize() == 0


# ----- The judgment -----------------------------------------------------------------


async def test_a_judged_answer_writes_one_judge_row_with_its_answer_rows_ts_and_retention(
    world: World,
) -> None:
    assert settings.answer_feedback_retention_days != STORED_RETENTION
    fp = aj.fingerprint_in_force()
    await aj._judge_one(_item())
    # The calls' spans name the asker, so the asker's erasure finds them.
    asker = {
        "org": ORG,
        "namespace": HOME,
        "user_id": ASKER,
        "operation": "worker.answer_judge",
        "capture_level": "all",
    }
    assert world.judge.identities == [asker] * len(aj.CRITERIA)
    assert world.models == [JUDGE_MODEL]
    assert [system for system, _, _ in world.judge.calls] == _systems()
    for _, _, kw in world.judge.calls:
        assert kw == {"max_tokens": llm_max_tokens("answer_judge"), "response_format": JSON_REPLY}
    assert world.rows == [
        {
            "answered_at": ANSWERED,
            "ts": STORED_TS,
            "org": ORG,
            "namespace": HOME,
            "run_id": "run-1",
            "kind": "judge",
            "labeler": "judge:" + fp,
            "labeler_kind": "judge",
            "label": "correct",
            "criteria": YES,
            "answer_sha256": HASH,
            "fingerprint": fp,
            "namespaces_read": [HOME, READ],
            "agent": "-",
            "user_id": ASKER,
            "session_id": "-",
            "actor": "process:answer-judge",
            "source_class": "derived",
            "retention_days": STORED_RETENTION,
        }
    ]
    assert aj.JUDGE_ACTOR in PIPELINE_ACTORS
    [cost] = world.costs
    assert {k: v for k, v in cost.items() if k != "started"} == {
        "org": ORG,
        "namespace": HOME,
        "operation": "worker.answer_judge",
        "user_id": ASKER,
    }
    assert world.judgments == [("judged", "")] and world.feedback == [("correct", "judge")]
    status = aj.status()
    assert {k: status[k] for k in ("enabled", "ready", "fingerprint", "judged")} == {
        "enabled": True,
        "ready": True,
        "fingerprint": fp,
        "judged": 1,
    }


@pytest.mark.parametrize(
    ("verdicts", "label"),
    [
        ({"conclusion_first": "no"}, "correct"),
        ({"answers_question": "no"}, "partly_correct"),
        ({"supported": "no"}, "wrong"),
        ({"supported": "unknown", "answers_question": "no"}, "unknown"),
    ],
)
async def test_the_row_carries_the_scoring_tables_label(
    world: World, verdicts: dict[str, str], label: str
) -> None:
    world.judge.verdicts.update(verdicts)
    await aj._judge_one(_item())
    # A judge row is the one write: a `wrong` opens no draft and credits nothing.
    assert world.order.count("insert") == 1
    [row] = world.rows
    assert row["label"] == label == aj.scoring_label(row["criteria"])
    assert row["criteria"] == {**YES, **verdicts}


async def test_the_bench_and_the_worker_send_the_same_calls(world: World) -> None:
    item = _item()
    calls: list[tuple[str, str]] = []

    async def complete(system: str, user: str) -> str:
        calls.append((system, user))
        return json.dumps({"verdict": "yes"})

    await aj.grade(complete, item.question, item.answer, item.evidence, max_input_tokens=32_000)
    await aj._judge_one(item)
    assert calls == [(system, user) for system, user, _ in world.judge.calls]


# ----- The blind message and the reply ----------------------------------------------


def test_the_user_message_is_blind_and_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    item = _item()
    prompt = aj.user_prompt(item.question, item.answer, item.evidence)
    for named in ("fake-echo-1", ASKER, "supported", "unsupported", "verified"):
        assert named not in prompt
    excerpts = [f"{n:02d}" + "x" * 898 for n in range(1, 13)]
    prompt = aj.user_prompt(QUESTION, ANSWER, excerpts)
    assert prompt.endswith(f"[10] {excerpts[9][:600]}")
    assert "[11]" not in prompt and excerpts[0][:601] not in prompt
    three = {**aj.user_template(), "excerpts": 3}
    monkeypatch.setattr(aj, "user_template", lambda: three)
    prompt = aj.user_prompt(QUESTION, ANSWER, excerpts)
    assert "[3] " in prompt and "[4] " not in prompt
    braces = "Show {evidence} and {question} as written"
    assert braces in aj.user_prompt(braces, braces, ["{answer}"])


@pytest.mark.parametrize(
    "reply",
    ['{"reason": "no verdict"}', '{"verdict": "maybe"}', "not json", '["yes"]'],
)
def test_a_reply_without_a_verdict_reads_as_the_tables_otherwise(reply: str) -> None:
    assert aj._verdict(reply) == aj.scoring_table()["reply"]["otherwise"] == "unknown"


def test_the_reply_rule_reads_the_tables_key(monkeypatch: pytest.MonkeyPatch) -> None:
    table = {**aj.scoring_table(), "reply": {"key": "v", "otherwise": "unknown"}}
    monkeypatch.setattr(aj, "scoring_table", lambda: table)
    assert aj._verdict('{"v": "no"}') == "no"
    assert aj._verdict('{"verdict": "no"}') == "unknown"


# ----- The evidence a live answer gives ---------------------------------------------


def _hits(prefix: str, n: int) -> dict[str, Any]:
    return {
        "results": [
            {"source_uri": f"kb://acme/{prefix}-{i}.md", "content_excerpt": f"{prefix} hit {i}"}
            for i in range(n)
        ]
    }


def _search(prefix: str, n: int) -> Receipt:
    return Receipt("knowledge.search", {"namespace": HOME}, _hits(prefix, n), "model_tool", 1)


def _checked(text: str, receipts: list[Receipt]) -> evidence.Checked:
    return evidence.check(text, receipts, unknown_names=[], require_quotes=False)


def test_the_cited_fetch_comes_first_after_any_number_of_search_hits() -> None:
    receipts = [_search("a", 10), _search("b", 10), _search("c", 10), GET]
    got = aj.evidence_for(_checked(ANSWER, receipts))
    assert got[0] == "The server listens on port 7777."
    assert got[1:] == tuple(f"a hit {i}" for i in range(9))


def test_containers_take_no_slot() -> None:
    receipts = [_search(p, n) for p, n in (("a", 3), ("b", 2), ("c", 2), ("d", 2), ("e", 2))]
    got = aj.evidence_for(_checked("No citation.", receipts))
    assert len(got) == 10 and all(got)


def test_a_cited_item_met_again_in_the_walk_appears_once() -> None:
    hit = {"source_uri": DOC, "section": "Ports", "content_excerpt": "Port 7777."}
    search = Receipt("knowledge.search", {}, {"results": [hit]}, "model_tool", 1)
    assert aj.evidence_for(_checked(ANSWER, [search, _search("a", 2)])) == (
        "Port 7777.",
        "a hit 0",
        "a hit 1",
    )


def test_a_cited_history_row_comes_first_and_a_statement_adds_no_excerpt() -> None:
    history = Receipt(
        "memory.history",
        {"memory_key": "prefs/editor"},
        {"rows": [{"version": v, "value": f"editor v{v}"} for v in (1, 2, 3)]},
        "model_tool",
        1,
    )
    query = Receipt(
        "insights.query",
        {"sql": "SELECT count() AS n FROM t"},
        {"rows": [{"n": 4}]},
        "model_tool",
        1,
    )
    text = "Use vim [memory:prefs/editor@v2].\n```sql\nSELECT count() AS n FROM t\n```"
    checked = _checked(text, [query, history])
    assert aj.evidence_for(checked) == ("editor v2", "editor v1", "editor v3")
    assert [node for _, _, node in checked.matched] == [history.result["rows"][1], query.result]


def test_a_read_after_the_last_check_gives_no_evidence() -> None:
    """A correction turn that read the document its first text cited, then could not
    finish: the kept first text's check never saw that read, so the judge reads none of
    it, cited or not."""
    receipts = [_search("a", 1)]
    checked = _checked(ANSWER, receipts)
    receipts.append(GET)
    assert aj.evidence_for(checked) == ("a hit 0",)
    assert aj.evidence_for(_checked(ANSWER, receipts)) == (
        "The server listens on port 7777.",
        "a hit 0",
    )
