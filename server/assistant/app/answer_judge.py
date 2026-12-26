"""The online answer judge: its inputs and fingerprint, the one grading path, readiness,
and the in-process queue and worker that grade sampled answers.

The judge grades a finished assistant answer one criterion at a time, blind to who
asked and to which model answered. Every text, bound and rule a judge call uses is
package data beside this module, so the fingerprint over those files, the judge's model
and its two budgets names the judge exactly:

- `answer_judge_prompt.md`: the system prompt, sent verbatim, then a blank line;
- `answer_judge_rubric.md`: one `## <criterion>` section per criterion, sent after the
  prompt in that criterion's call;
- `answer_judge_user.json`: the user message's template, the excerpt format and the
  bounds on the question and the excerpts;
- `answer_judge_scoring.json`: the rule that reads a verdict from a reply, and the
  ordered rules that map the scored criteria's verdicts to a label.

The files are read once per process: they are constants of the build. The model and the
budgets are read at each call, so a settings change takes effect at the next refresh.
The Markdown is digested as bytes, which is what the model reads; the JSON as canonical
JSON, so a formatter never changes the fingerprint.

The judge runs in the web process, off by default: a sample of finished, recorded answers
(`answer_judge_sample_rate`) waits on a bounded in-memory queue after delivery, and one
worker grades each through `grade`, the one grading path, which
`bench/judge_calibration.py --mode online-judge` also calls, so a calibration measures
the judge that runs. It grades nothing under `LOOM_LLM_PROVIDER=none`, and nothing
without capture consent `all` on every namespace whose text the answer read, a passing
calibration for the fingerprint in force (`answer_judge_calibration`), a model of another
family than the assistant's whose key is set, called alone, spend left under its share of
the home namespace's daily cap, and the answer's row still stored. Its one write is a
`judge` row of `loom.answer_feedback` (docs/architecture/assistant.md, "Online answer
judge").
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import itertools
import json
import logging
import re
import string
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Literal, get_args

from server.assistant.app import evidence, service
from server.assistant.store import feedback as feedback_store
from server.core import instances
from server.core.ch import set_query_tag
from server.core.llm_provider import provider_for_model
from server.llm import customer, endpoint_posture
from server.llm.client import get_llm_client_without_fallback, provider_key_missing
from server.memory.app.provenance import writer_actor
from server.memory.domain.provenance import pipeline_actor
from server.observability import (
    budget,
    capture_consent,
    cost_accumulator,
    judge_trust,
    metrics,
    retrieval_judge,
    token_estimate,
)
from server.observability.events import get_emitter
from server.observability.genai import llm_stage, set_identity
from server.observability.judge_trust import (
    JudgeConfig,
    TrustSnapshot,
    file_digest,
    fingerprint,
    json_digest,
    text_digest,
)
from server.observability.worker_queue import LoopBoundQueue
from server.settings import settings
from server.settings.budgets import llm_max_tokens
from server.workers.cost_event import emit_worker_cost_event_for

log = logging.getLogger(__name__)

PROMPT_PATH = Path(__file__).with_name("answer_judge_prompt.md")
RUBRIC_PATH = Path(__file__).with_name("answer_judge_rubric.md")
USER_PATH = Path(__file__).with_name("answer_judge_user.json")
SCORING_PATH = Path(__file__).with_name("answer_judge_scoring.json")

CRITERIA: Final = ("supported", "answers_question", "conclusion_first")  # one call each
VERDICTS: Final = ("yes", "no", "unknown")
LABELS: Final = ("correct", "partly_correct", "wrong", "unknown")

_VERSION = 1
_HEADING = re.compile(r"^## (\S+)[ \t]*$", re.MULTILINE)
# What stands between the prompt and a rubric section: one blank line.
_SECTION_BREAK = "\n\n"
# The user file's keys, and the fields each of its two templates fills.
_USER_KEYS = frozenset(
    {"version", "template", "excerpt", "separator", "question_chars", "excerpts", "excerpt_chars"}
)
_TEMPLATE_FIELDS = {"template": {"question", "answer", "evidence"}, "excerpt": {"n", "text"}}
_BOUNDS = ("question_chars", "excerpts", "excerpt_chars")
_SCORING_KEYS = frozenset({"version", "scored", "reported", "reply", "rules"})


@dataclass(frozen=True, slots=True)
class JudgeFiles:
    prompt: str  # answer_judge_prompt.md, without its trailing newline
    rubrics: Mapping[str, str]  # criterion -> its section of the rubric, heading included

    def system_for(self, criterion: str) -> str:
        """The system text of one criterion's call: the prompt, a blank line, that
        criterion's rubric section. KeyError for a name outside CRITERIA."""
        return self.prompt + _SECTION_BREAK + self.rubrics[criterion]


@functools.cache
def judge_files() -> JudgeFiles:
    """The prompt and the rubric split into its sections. ValueError unless the rubric
    holds exactly one section per criterion of CRITERIA."""
    rubric = RUBRIC_PATH.read_text(encoding="utf-8")
    heads = list(_HEADING.finditer(rubric))
    names = [m.group(1) for m in heads]
    if sorted(names) != sorted(CRITERIA):
        raise ValueError(
            f"{RUBRIC_PATH.name}: sections {names}, expected one per criterion of {CRITERIA}"
        )
    ends = [m.start() for m in heads[1:]] + [len(rubric)]
    rubrics = {
        m.group(1): rubric[m.start() : end].strip() for m, end in zip(heads, ends, strict=True)
    }
    return JudgeFiles(PROMPT_PATH.read_text(encoding="utf-8").rstrip(), rubrics)


def _load(path: Path, keys: frozenset[str]) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or set(value) != keys:
        got = sorted(value) if isinstance(value, dict) else type(value).__name__
        raise ValueError(f"{path.name}: keys {got}, expected {sorted(keys)}")
    if type(value["version"]) is not int or value["version"] != _VERSION:  # a bool is not 1
        raise ValueError(f"{path.name}: version {value['version']!r}, expected {_VERSION}")
    return value


def _fields(template: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(template) if name is not None}


@functools.cache
def user_template() -> Mapping[str, Any]:
    """The user message of every judge call and its bounds: `template` fills question,
    answer and evidence; the evidence is at most `excerpts` excerpts, each cut to
    `excerpt_chars`, formatted by `excerpt` (n, text) and joined by `separator`; the
    question is cut to `question_chars`. ValueError on a missing or unknown key, a
    template whose fields differ, or a bound that is not an int of at least 1."""
    value = _load(USER_PATH, _USER_KEYS)
    for key, fields in _TEMPLATE_FIELDS.items():
        if not isinstance(value[key], str) or _fields(value[key]) != fields:
            raise ValueError(f"{USER_PATH.name}: {key} must fill exactly {sorted(fields)}")
    if not isinstance(value["separator"], str):
        raise ValueError(f"{USER_PATH.name}: separator must be a string")
    for key in _BOUNDS:
        if type(value[key]) is not int or value[key] < 1:
            raise ValueError(f"{USER_PATH.name}: {key} must be an int of at least 1")
    return value


def _first_label(rules: list[dict[str, Any]], criteria: Mapping[str, str]) -> str | None:
    for rule in rules:
        if all(criteria.get(name) == verdict for name, verdict in rule["when"].items()):
            return str(rule["label"])
    return None


@functools.cache
def scoring_table() -> Mapping[str, Any]:
    """The reply rule and the label rules. A reply's verdict is the reply object's value
    at `reply.key` when it is one of VERDICTS, else `reply.otherwise`. ValueError when
    `scored` and `reported` do not split CRITERIA, a rule names a criterion that is not
    scored or a verdict outside VERDICTS, a label is outside LABELS, a combination of the
    scored criteria's verdicts has no label, or `reply` is not {key: a non-empty string,
    otherwise: one of VERDICTS}."""
    table = _load(SCORING_PATH, _SCORING_KEYS)
    scored, reported, reply, rules = (table[k] for k in ("scored", "reported", "reply", "rules"))
    if not isinstance(scored, list) or not isinstance(reported, list):
        raise ValueError(f"{SCORING_PATH.name}: scored and reported must be lists")
    if sorted([*scored, *reported], key=str) != sorted(CRITERIA):
        raise ValueError(f"{SCORING_PATH.name}: scored and reported must split {CRITERIA}")
    if not (
        isinstance(reply, dict)
        and set(reply) == {"key", "otherwise"}
        and isinstance(reply["key"], str)
        and reply["key"]
        and reply["otherwise"] in VERDICTS
    ):
        raise ValueError(f"{SCORING_PATH.name}: reply must be {{key, otherwise}}, {VERDICTS}")
    if not isinstance(rules, list):
        raise ValueError(f"{SCORING_PATH.name}: rules must be a list")
    for rule in rules:
        if (
            not isinstance(rule, dict)
            or set(rule) != {"when", "label"}
            or not isinstance(when := rule["when"], dict)
            or not set(when) <= set(scored)
            or not all(isinstance(v, str) and v in VERDICTS for v in when.values())
            or rule["label"] not in LABELS
        ):
            raise ValueError(f"{SCORING_PATH.name}: rule {rule!r} is not {{when, label}}")
    for combination in itertools.product(VERDICTS, repeat=len(scored)):
        if _first_label(rules, dict(zip(scored, combination, strict=True))) is None:
            raise ValueError(f"{SCORING_PATH.name}: no rule labels {combination}")
    return table


def scoring_label(criteria: Mapping[str, str], table: Mapping[str, Any] | None = None) -> str:
    """The label of the first rule whose `when` matches `criteria`. A criterion the table
    reports and does not score never changes it: no rule names one."""
    rules = (scoring_table() if table is None else table)["rules"]
    label = _first_label(rules, criteria)
    if label is None:
        raise ValueError(f"no scoring rule labels {dict(criteria)}")
    return label


@functools.cache
def _digests() -> tuple[str, str, str]:
    """(prompt, rubric, scoring) digests of the package data, checked first. The break
    before the rubric section and the user template are folded into the prompt's: they
    are the rest of the text each call sends."""
    judge_files()
    return (
        text_digest(file_digest(PROMPT_PATH), _SECTION_BREAK, json_digest(user_template())),
        file_digest(RUBRIC_PATH),
        json_digest(scoring_table()),
    )


def config_for(model: str, max_input_tokens: int, max_output_tokens: int) -> JudgeConfig:
    """The judge's configuration with this model and these budgets."""
    prompt, rubric, scoring = _digests()
    return JudgeConfig(
        models=(model,),
        prompt_sha256=prompt,
        rubric_sha256=rubric,
        budgets=(("max_input_tokens", max_input_tokens), ("max_output_tokens", max_output_tokens)),
        scoring_sha256=scoring,
    )


def judge_config() -> JudgeConfig | None:
    """The configuration in force, None when no model is set. Read at each call: the
    model, the input budget and the `answer_judge` output budget, the max_tokens of a
    judge call, all change while Loom runs."""
    model = settings.answer_judge_model.strip()
    if not model:
        return None
    return config_for(model, settings.answer_judge_max_input_tokens, llm_max_tokens("answer_judge"))


def fingerprint_in_force() -> str:
    """The fingerprint of the judge in force, '' when none is configured."""
    config = judge_config()
    return "" if config is None else fingerprint(config)


# ----- The one grading path ---------------------------------------------------------

# (system, user) -> the reply's text: one call, with the caller's client and budget.
Complete = Callable[[str, str], Awaitable[str]]


def user_prompt(question: str, answer: str, excerpts: Sequence[str]) -> str:
    """The blind user message, from user_template() alone: the question cut to
    `question_chars`, the answer, and the first `excerpts` excerpts, each cut to
    `excerpt_chars`, formatted by `excerpt` and joined by `separator`. It never names the
    asker, the answering model or what the answer's checks found. Only the template is
    formatted, so braces in the texts are inert."""
    t = user_template()
    shown = [
        t["excerpt"].format(n=n, text=text[: t["excerpt_chars"]])
        for n, text in enumerate(excerpts[: t["excerpts"]], 1)
    ]
    template: str = t["template"]
    return template.format(
        question=question[: t["question_chars"]], answer=answer, evidence=t["separator"].join(shown)
    )


def evidence_for(checked: evidence.Checked) -> tuple[str, ...]:
    """A live answer's evidence, read from the last check of its text: the excerpt of each
    item a verified citation matched (`Checked.matched`, in citation order), then of every
    other item the receipts that check saw hold, in receipt order
    (`evidence.result_nodes`), so a read the answer ran after it, such as a correction
    turn's whose first text the answer kept, gives none. An item without text, such as a
    result's container, takes no slot, so a search's earlier hits never push a cited
    excerpt out. At most `excerpts`, each cut to `excerpt_chars` (user_template())."""
    t = user_template()
    seen: set[int] = set()  # the receipts' own dicts, so identity dedupes
    out: list[str] = []
    nodes = itertools.chain(
        (node for _, _, node in checked.matched),
        (node for r in checked.receipts for node in evidence.result_nodes(r.result)),
    )
    for node in nodes:
        if id(node) in seen:
            continue
        seen.add(id(node))
        if text := retrieval_judge.excerpt_text(node):
            out.append(text[: t["excerpt_chars"]])
            if len(out) == t["excerpts"]:
                break
    return tuple(out)


async def grade(
    complete: Complete,
    question: str,
    answer: str,
    excerpts: Sequence[str],
    *,
    max_input_tokens: int,
) -> dict[str, str] | None:
    """The verdict on each criterion, one blind call each in CRITERIA order with that
    criterion's system text; None, with no call, when any call's input is estimated
    above `max_input_tokens`."""
    files = judge_files()
    user = user_prompt(question, answer, excerpts)
    largest = max(
        token_estimate.estimate_text(files.system_for(c) + user, "prose") for c in CRITERIA
    )
    if largest > max_input_tokens:
        return None
    return {c: _verdict(await complete(files.system_for(c), user)) for c in CRITERIA}


def _verdict(text: str) -> str:
    """The reply's verdict under the scoring table's reply rule: the reply object's value
    at `key` when it is one of VERDICTS, else `otherwise`, never a guess. The reason is
    neither stored nor logged."""
    reply = scoring_table()["reply"]
    try:
        value = json.loads(text).get(reply["key"])
    except (ValueError, AttributeError):
        return str(reply["otherwise"])
    return value if value in VERDICTS else str(reply["otherwise"])


# ----- Readiness --------------------------------------------------------------------

# Why the judge grades nothing, `readiness()`'s second value; Health names each in words.
Unready = Literal[
    "llm_disabled",
    "no_model",
    "no_key",
    "same_family",
    "no_calibration",
    "calibration_mismatch",
    "calibration_failing",
]
UNREADY: Final[tuple[str, ...]] = get_args(Unready)
# What a routed model name carries before its bare name: `bedrock:` or `vertex:`, then
# dot-ended prefixes such as a region and a vendor (`us.anthropic.`).
_ROUTE = re.compile(r"^(?:bedrock:|vertex:)?(?:[a-z-]+\.)*")


def _family(model: str, provider: str) -> str:
    """The model's family (`provider_for_model` on its bare name): `anthropic` for a name
    starting with `claude`, `openai` for one starting with `gpt`, `o1`, `o3`, `o4` or
    `chatgpt`, else `provider`. Two families served under one provider read apart only
    when one of the bare names starts so."""
    return provider_for_model(_ROUTE.sub("", (model or "").lower()), provider)


@functools.lru_cache(maxsize=4)
def _snapshot(text: str) -> TrustSnapshot | None:
    """The calibration snapshot `text` holds; None for one that does not parse. Keyed by
    its text, so a changed setting is a new entry."""
    try:
        return judge_trust.parse_snapshot(text)
    except ValueError:
        return None


def _ready_config() -> JudgeConfig | Unready:
    """The configuration in force when the judge may grade, else why not. Read from
    memory: the settings, the assistant's definition and the cached snapshot."""
    # LOOM_LLM_PROVIDER=none runs no server-side LLM job, while the assistant answers on
    # its own provider and its answers still reach the judge.
    if settings.llm_disabled():
        return "llm_disabled"
    config = judge_config()
    if config is None:
        return "no_model"
    model = config.models[0]
    provider = settings.provider_of(model)
    # Without the key the client is the fake stand-in, whose verdicts would carry the
    # judge's fingerprint.
    if provider_key_missing(provider):
        return "no_key"
    answering = service.current_definition()
    if _family(model, provider) == _family(answering.model, answering.provider):
        return "same_family"
    text = settings.answer_judge_calibration.strip()
    snapshot = _snapshot(text) if text else None
    if snapshot is None:
        return "no_calibration"
    if snapshot.fingerprint != fingerprint(config):
        return "calibration_mismatch"
    if not judge_trust.passes(snapshot)[0]:
        return "calibration_failing"
    return config


def readiness() -> tuple[bool, str]:
    """(True, "") when the judge may grade, else (False, an UNREADY reason)."""
    got = _ready_config()
    return (True, "") if isinstance(got, JudgeConfig) else (False, got)


# ----- Sampling and the queue -------------------------------------------------------

OPERATION: Final = "worker.answer_judge"
JUDGE_ACTOR: Final = "process:answer-judge"  # in PIPELINE_ACTORS
_MAX_QUEUE: Final = 200  # not a setting: bounds the answers held in memory
# Why an answer was left ungraded: the closed `reason` of loom.answer_judge.judgments.
SkipReason = Literal[
    "rate",
    "unready",
    "no_consent",
    "gated",
    "cap",
    "gone",
    "too_large",
    "held",
    "queue_full",
    "error",
]

_judged = 0
_skips: Counter[str] = Counter()
_dropped_shutdown = 0


@dataclass(frozen=True, slots=True)
class QueuedAnswer:
    """A finished, recorded answer waiting to be graded, held in process memory only: its
    texts reach no log or stored row, and a model-call span records them only under
    capture consent `all`, as for any content stage."""

    org: str
    namespace: str  # the home namespace
    namespaces_read: tuple[str, ...]  # home first, as on the answer row
    # The (org, namespace) pairs beyond the home namespace whose text the answer's turns
    # carried (`agent.State.carried`): the judge's calls carry it too.
    carried: frozenset[tuple[str, str]]
    run_id: str
    answered_at: datetime  # the answer row's, so the judge row shares its partition
    answer_sha256: str
    user_id: str  # the asker's, as on the answer row; agent and session are '-'
    question: str = field(repr=False)
    answer: str = field(repr=False)
    evidence: tuple[str, ...] = field(repr=False)


def _rate() -> float:
    return min(max(float(settings.answer_judge_sample_rate), 0.0), 1.0)


def _sampled(run_id: str) -> bool:
    """Deterministic on the run id: the first 8 bytes of its SHA-256, as a share of
    2**64, below the sample rate."""
    rate = _rate()
    if rate <= 0.0:
        return False
    if rate >= 1.0:
        return True
    return int.from_bytes(hashlib.sha256(run_id.encode()).digest()[:8], "big") < int(
        rate * (1 << 64)
    )


def _skipped(reason: SkipReason) -> None:
    _skips[reason] += 1
    metrics.record_answer_judgment(outcome="skipped", reason=reason)


def wants(run_id: str) -> bool:
    """Whether the answer hook builds a QueuedAnswer for this run: sampled and ready, both
    read from memory, so an answer the judge will not grade costs no text join and no
    receipt walk. Counts each skip except an unsampled run at rate 0: an off judge emits
    no series. Synchronous; never raises."""
    try:
        if not _sampled(run_id):
            if _rate() > 0.0:
                _skipped("rate")
            return False
        if not readiness()[0]:
            _skipped("unready")
            return False
        return True
    except Exception as e:  # noqa: BLE001 — judging must not fail an answer
        _skipped("error")
        log.warning("answer judge: offer failed: %s", type(e).__name__)
        return False


def offer(answer: QueuedAnswer) -> None:
    """Queue a finished, recorded answer for grading. Checks `wants` again, so a live
    settings change since the hook's call is counted once, here. Synchronous, never blocks
    and never raises."""
    try:
        if not wants(answer.run_id):
            return
        q = _q.ensure()
        if q is not None:
            q.put_nowait(answer)
    except asyncio.QueueFull:
        _skipped("queue_full")
        dropped = _skips["queue_full"]
        if dropped in (1, 10, 100) or dropped % 500 == 0:
            log.warning("answer judge queue full; dropped %d answers", dropped)
    except Exception as e:  # noqa: BLE001 — judging must not fail an answer
        _skipped("error")
        log.warning("answer judge: offer failed: %s", type(e).__name__)


# ----- The worker -------------------------------------------------------------------


async def _stored_answer(item: QueuedAnswer) -> dict[str, Any] | None:
    """The stored answer row while it still holds this answer; None once an erasure or the
    retention bound removed it, or for a row of another text."""
    row = await feedback_store.answer_by_run(
        item.org, item.run_id, retention=int(settings.answer_feedback_retention_days)
    )
    if row is None or row["answer_sha256"] != item.answer_sha256:
        return None
    return row


async def _consent(item: QueuedAnswer) -> str:
    """The most restrictive capture level over every scope whose text the judge's calls
    carry: each namespace the answer read and each pair its turns carried, a code
    namespace's, a quoted record's or another org's. Text of no single namespace
    (`endpoint_posture.UNNAMED`, such as a mirror's documents) has no consent to read,
    so it reads `off`."""
    scopes: dict[str, list[str]] = {item.org: list(item.namespaces_read or (item.namespace,))}
    for org, ns in sorted(item.carried):
        if ns == endpoint_posture.UNNAMED:
            return "off"
        names = scopes.setdefault(org or item.org, [])
        if ns not in names:
            names.append(ns)
    levels = await asyncio.gather(
        *(capture_consent.resolve_most_restrictive(org, names) for org, names in scopes.items())
    )
    return min(levels, key=capture_consent.LEVELS.index)


async def _admit(item: QueuedAnswer) -> JudgeConfig | SkipReason:
    """The configuration to grade `item` with, else why it is not graded now. In this
    order, and no text of `item` is used before consent passes: the rate, read again;
    consent `all` on every scope whose text it carries (`_consent`), an unreadable one
    reading `off`; readiness; every live replica holding the answer table's migration,
    whose erasure deletes the judge row; spend left under the judge's share of the home
    namespace's cap, read after this process's own spend is flushed, a failed read
    reading as over; the answer row still stored."""
    if _rate() <= 0.0:
        return "rate"
    try:
        level = await _consent(item)
    except Exception:  # noqa: BLE001 — consent that cannot be read judges nothing
        level = "off"
    if level != "all":
        return "no_consent"
    config = _ready_config()
    if not isinstance(config, JudgeConfig):
        return "unready"
    if not instances.every_live_replica_at(feedback_store.ANSWER_FEEDBACK_MIGRATION):
        return "gated"
    await get_emitter().flush_now()
    if await budget.namespace_over_cap(
        item.org,
        item.namespace,
        operation=OPERATION,
        share=float(settings.answer_judge_cap_share),
        fail_open=False,
    ):
        return "cap"
    if await _stored_answer(item) is None:
        return "gone"
    return config


async def _judge_one(item: QueuedAnswer) -> None:
    """Grade one queued answer and write its judge row, or count why not. The calls,
    their budgets and the row's fingerprint all come from one configuration, read once
    the checks pass. The answer row is read again after the calls: an answer erased while
    they ran is skipped, and the judge row copies the stored row's `ts`, so the erasure
    census counts it exactly when it counts the answer row, and its `retention_days`, so
    it expires with the run."""
    global _judged
    set_query_tag(OPERATION)
    config = await _admit(item)
    if not isinstance(config, JudgeConfig):
        _skipped(config)
        return
    budgets = dict(config.budgets)
    set_identity(
        org=item.org,
        namespace=item.namespace,
        user_id=item.user_id,
        operation=OPERATION,
        capture_level="all",
    )
    # The calibrated model alone: a fallback model's verdict would carry this fingerprint.
    client = get_llm_client_without_fallback(config.models[0])

    async def complete(system: str, user: str) -> str:
        out = await client.complete(
            system,
            user,
            max_tokens=budgets["max_output_tokens"],
            response_format={"type": "json_object"},
        )
        return getattr(out, "text", "") or ""

    started = time.monotonic()
    cost_accumulator.begin_op()
    try:
        # The call is for the org and its asker, not for the worker's principal, and is
        # judged by every namespace whose text it carries, as the answer's turns were.
        with (
            llm_stage("answer_judge"),
            customer.for_org(item.org, namespace=item.namespace, user_id=item.user_id),
            endpoint_posture.carrying(item.carried),
            pipeline_actor(JUDGE_ACTOR),
        ):
            verdicts = await grade(
                complete,
                item.question,
                item.answer,
                item.evidence,
                max_input_tokens=budgets["max_input_tokens"],
            )
    except customer.HOLDS:
        # The org's model calls off, a refusal for its identity, or an endpoint that may
        # not carry this text (ModelEndpointInsecure, raised before anything is sent).
        _skipped("held")
        return
    finally:
        emit_worker_cost_event_for(
            org=item.org,
            namespace=item.namespace,
            operation=OPERATION,
            started=started,
            user_id=item.user_id,
        )
    if verdicts is None:
        _skipped("too_large")
        return
    stored = await _stored_answer(item)
    if stored is None:
        _skipped("gone")
        return
    label = scoring_label(verdicts)
    with pipeline_actor(JUDGE_ACTOR):
        row = _judge_row(item, label, verdicts, stored=stored, judge=fingerprint(config))
        await feedback_store.insert_rows([row])
    _judged += 1
    metrics.record_answer_judgment(outcome="judged", reason="")
    metrics.record_answer_feedback(label=label, labeler_kind="judge")


def _judge_row(
    item: QueuedAnswer,
    label: str,
    verdicts: Mapping[str, str],
    *,
    stored: Mapping[str, Any],
    judge: str,
) -> dict[str, Any]:
    """The judge row: the label and each criterion's verdict under fingerprint `judge`,
    written as the answer row is (its `answered_at`, the stored row's `ts` and
    `retention_days`, its asker and namespaces read), so it replaces this judge's earlier
    row of the run, expires with the run and is erased with the answer. Only the server
    judged it, so it is `derived`. No draft and no credit follows from it."""
    return {
        "answered_at": item.answered_at,
        "ts": stored["ts"],
        "org": item.org,
        "namespace": item.namespace,
        "run_id": item.run_id,
        "kind": "judge",
        "labeler": "judge:" + judge,
        "labeler_kind": "judge",
        "label": label,
        "criteria": dict(verdicts),
        "answer_sha256": item.answer_sha256,
        "fingerprint": judge,
        "namespaces_read": list(item.namespaces_read),
        "agent": "-",
        "user_id": item.user_id,
        "session_id": "-",
        "actor": writer_actor(),
        "source_class": "derived",
        "retention_days": stored["retention_days"],
    }


async def _judge_counted(item: QueuedAnswer) -> None:
    try:
        await _judge_one(item)
    except Exception as e:  # noqa: BLE001 — one answer's judgment must not stop the queue
        # A provider error after the client's own retries lands here: no other model is
        # asked and no row is written.
        _skipped("error")
        log.warning("answer judge: %s judgment failed (%s)", item.run_id, type(e).__name__)


# Traced: each judgment is paid model calls whose generations need a trace, made only
# after capture consent `all` was checked for every scope whose text they carry.
_q = LoopBoundQueue(name="answer-judge", maxsize=_MAX_QUEUE, handle=_judge_counted, traced=True)


async def stop() -> None:
    """Shutdown: stop the worker without grading what is queued. Each judgment is three
    paid calls, which shutdown does not wait for, so the backlog is counted in
    `dropped_shutdown`."""
    global _dropped_shutdown
    q = _q.queue
    await _q.stop_worker()
    if q is not None and q.qsize():
        _dropped_shutdown += q.qsize()
        log.warning("answer judge: %d queued answers dropped at shutdown", q.qsize())
    _q.reset()


def status() -> dict[str, Any]:
    """The `/v1/health` block: whether the judge is on and ready, the fingerprint in force
    (a calibration must name it), and this process's queue and counts."""
    ready, reason = readiness()
    return {
        "enabled": _rate() > 0.0,
        "ready": ready,
        "reason": reason,
        "fingerprint": fingerprint_in_force(),
        "sample_rate": _rate(),
        "queued": _q.qsize(),
        "judged": _judged,
        "skipped": dict(_skips),
        "dropped_shutdown": _dropped_shutdown,
        "worker_running": _q.running(),
    }
