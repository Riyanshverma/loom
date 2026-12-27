"""The ledger row of a call, and the audit row of a write, keep nothing of a text a
secret's screen or the `high` tier withholds from a reader the row has, so the row
confirms no guess of that text.

`loom.agent_events.args` keeps a text argument as `sha256:<16 hex>/<length>` and the whole
call as `_sha256`, both unkeyed, and `erasure.export` hands the rows to a namespace admin.
A document's screen stores a PIN as a placeholder, and a `high` memory value is kept from
a reader below its tier, yet a digest of the text as sent would let that reader test every
guess offline, and a viewer's `policy.check` online: ten thousand PINs is a loop. So the
input marks each such field `LedgerWithheld` (`server/operations/base.py`): where its mark
withholds the text sent there, the map and its digest are built without the field and the
row keeps only its length under `_withheld` (`event_args.read_args`,
`event_args.project_args`), and the answer's prompt keys go too
(`ledger._TEXT_HASH_RESULT`). An argument named for a SHA-256 is left out of every call,
and an answer's `content_sha256` is kept for `skill.get` alone. The policy gate, a
`policy.check` dry run and the stored row read the call alike. An audit row built from an
input keeps only the length of a marked field (`audit.input_subject`), and a write's
receipt keeps no hash of a `high` row (`sensitivity.receipt_hash`)."""

from __future__ import annotations

import base64
import dataclasses
import functools
import hashlib
import inspect
import json
import re
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime
from enum import Enum, StrEnum
from types import SimpleNamespace, UnionType
from typing import Annotated, Any, Literal, TypedDict, Union, get_args, get_origin
from uuid import UUID

import pytest
from pydantic import AwareDatetime, BaseModel, EmailStr, Field, HttpUrl, TypeAdapter
from pydantic.fields import FieldInfo

from server.core import ch as ch_core
from server.core.errors import ValidationError as Refused
from server.core.hashing import sha256_value
from server.identity.api.models_policy import PolicyCheckInput
from server.identity.app import history_policy_ops, namespace_classification, policy_gate
from server.knowledge.domain import screen
from server.memory.api.models_apply import ApplySearch, ApplyTarget, MemoryApplyInput
from server.memory.app import bulk_set, update, webhooks
from server.memory.app.bulk_verdicts import BulkVerdictPlan
from server.memory.app.decision import handle_decision_record
from server.memory.app.write import handle_memory_set
from server.memory.domain import record_kinds, sensitivity
from server.memory.domain.sensitivity import holds_high_text, receipt_hash, resolve_sensitivity
from server.memory.store import pg_publish
from server.memory.store.inserts import insert_memory_versions
from server.memory.store.lifecycle import insert_versions_over_heads
from server.memory.store.pg_memory import commit_versions, redact
from server.memory.store.redaction import redact_versions
from server.memory.store.rows import build_embedding_row, build_memory_version_row
from server.observability import audit, events, ledger
from server.observability.audit import input_subject, names_a_hash
from server.observability.event_args import IDENTITY_KEYS, WITHHELD_KEY, project_args
from server.observability.events import AgentEvent, EventEmitter
from server.observability.instance import stamps
from server.observability.token_estimate import estimate_value
from server.operations import content
from server.operations.base import LEDGER_WITHHELD, WITHHELD_READ_CHARS, LedgerWithheld
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit._call_graph import name_of, paths_to
from tests.unit.ch_fake import RecordingCH

_IDENTITY = {"org": "acme", "namespace": "team", "agent": "a", "user_id": "-", "session_id": "-"}
_SCOPE = {"org": "acme", "namespace": "team"}
_PINS = [f"{n:04d}" for n in range(10_000)]
_SECRET = "Door PIN: {pin}"
_PLAIN = ("the lobby opens at nine", "the lobby opens at ten!")


class _Emitter:
    def __init__(self) -> None:
        self.events: list[AgentEvent] = []

    def emit(self, event: AgentEvent) -> None:
        self.events.append(event)


Stored = Callable[..., dict[str, str]]


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> Stored:
    """The `args` of the ledger row a call of an op is recorded with, given its body and
    the answer it returned."""
    emitter = _Emitter()
    monkeypatch.setattr(ledger, "get_emitter", lambda: emitter)

    def row_args(op_name: str, body: dict[str, Any], result: Any = None) -> dict[str, str]:
        ledger.emit_agent_event(
            op_name=op_name,
            identity=_IDENTITY,
            request_id="r",
            latency_ms=1,
            success=True,
            error_code="",
            raw_args=body,
            result=result,
        )
        return emitter.events[-1].args

    return row_args


def _outsider_digest(value: Any) -> str:
    """The digest a reader with no secret computes of a guessed argument object, as the
    ledger digests one: key-sorted compact JSON, SHA-256, 16 hex."""
    text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _outsider_text_digest(text: str) -> str:
    """The ledger's form of a text argument, as a reader with no secret computes it."""
    return f"sha256:{hashlib.sha256(text.encode()).hexdigest()[:16]}/{len(text)}"


def _without_identity(body: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in body.items() if key not in IDENTITY_KEYS}


def _confirmed(row: dict[str, str], body_of: Callable[[str], dict[str, Any]]) -> list[str]:
    """The guessed PINs a value of `row` confirms: the digest of the guessed text, of the
    guessed call, or the hash of the guessed text an answer or a precondition holds, which
    the server computes as `sha256_value` (compact JSON: a string is hashed with its
    quotes)."""
    values = set(row.values())
    return [
        pin
        for pin in _PINS
        if {
            _outsider_text_digest(_SECRET.format(pin=pin)),
            _outsider_digest(_without_identity(body_of(pin))),
            sha256_value(_SECRET.format(pin=pin)),
        }
        & values
    ]


def _withheld_lengths(row: dict[str, str]) -> dict[str, int]:
    """The `_withheld` entry of `row` as {field: chars}."""
    pairs = (item.split("=") for item in row.get(WITHHELD_KEY, "").split(",") if item)
    return {field: int(chars) for field, chars in pairs}


def test_a_document_whose_pin_the_screen_removes_leaves_no_guess_to_confirm(
    stored: Stored,
) -> None:
    """Fails when the row of a `knowledge.add` call holds a digest against which a reader
    of the export confirms the PIN the document's screen removed, or when the row differs
    with the PIN."""

    def body(pin: str) -> dict[str, Any]:
        return {
            **_SCOPE,
            "source_uri": "notes/door.md",
            "title": "Door",
            "content": _SECRET.format(pin=pin),
        }

    document = screen.document_key("acme", "team", "notes/door.md")
    kept = screen.scan(
        body("4471")["content"], policy="redact", hold_key=b"k" * 32, document=document
    )
    assert "4471" not in kept.text and kept.masked
    row = stored("knowledge.add", body("4471"))
    assert _confirmed(row, body) == []
    assert not any("4471" in value for value in row.values())
    assert row == stored("knowledge.add", body("9052"))


def test_a_memory_value_leaves_no_guess_to_confirm(stored: Stored) -> None:
    """Fails when the row of a `memory.set` holds a digest of the value or of the call, or
    the answer's hash of the value, or differs with the value, whatever tier the value
    reads as."""

    def body(pin: str) -> dict[str, Any]:
        return {**_SCOPE, "agent": "a", "memory_key": "door", "value": _SECRET.format(pin=pin)}

    def answer(pin: str) -> dict[str, Any]:
        return {"memory_id": "m1", "content_sha256": sha256_value(_SECRET.format(pin=pin))}

    assert resolve_sensitivity(None, _SECRET.format(pin="4471")) == "high"
    row = stored("memory.set", body("4471"), answer("4471"))
    assert _confirmed(row, body) == []
    assert row[WITHHELD_KEY] == f"value={len(_SECRET.format(pin='4471'))}"
    assert "value" not in row and "out_content_sha256" not in row
    assert row == stored("memory.set", body("9052"), answer("9052"))
    plain = {**_SCOPE, "agent": "a", "memory_key": "door", "value": _PLAIN[0]}
    assert resolve_sensitivity(None, _PLAIN[0]) != "high"
    kept = stored("memory.set", plain, {"content_sha256": sha256_value(_PLAIN[0])})
    assert kept[WITHHELD_KEY] == f"value={len(_PLAIN[0])}" and "value" not in kept
    assert "out_content_sha256" not in kept


@pytest.mark.parametrize("op_name", ["memory.set", "memory.pin"])
def test_a_restatement_of_a_held_high_row_leaves_no_guess_to_confirm(
    stored: Stored, op_name: str
) -> None:
    """Fails when the row of an agent's unlabelled call that restates a row a person
    wrote `high` and pinned holds a digest of the value or of the call, or differs with
    the value. The write keeps the held row's `high` level (`write.py`), which the call
    does not show: no label, and the detector reads the value below `high`."""

    def said(day: int) -> str:
        return f"The launch ships on March {day}"

    def restated(day: int) -> dict[str, Any]:
        return {**_SCOPE, "agent": "a", "memory_key": "launch", "value": said(day)}

    person = {**restated(13), "agent": "alice", "sensitivity": "high", "pinned": True}
    assert resolve_sensitivity(None, said(13)) != "high"
    guesses = {_outsider_text_digest(said(day)) for day in range(1, 32)} | {
        _outsider_digest(_without_identity(restated(day))) for day in range(1, 32)
    }
    for row in (stored(op_name, person), stored(op_name, restated(13))):
        assert not guesses & set(row.values())
        assert row[WITHHELD_KEY] == f"value={len(said(13))}" and "value" not in row
    assert stored(op_name, restated(13)) == stored(op_name, restated(17))


def test_a_revision_keeps_only_the_length_of_any_value(stored: Stored) -> None:
    """Fails when the row of a `memory.update_by_id` holds a digest of its value: the
    revision keeps the stored row's tier, which the call cannot tell."""
    row = stored("memory.update_by_id", {"org": "acme", "memory_id": "m1", "value": _PLAIN[0]})
    assert row[WITHHELD_KEY] == f"value={len(_PLAIN[0])}"
    assert _outsider_text_digest(_PLAIN[0]) not in row.values()


@pytest.mark.parametrize(
    ("op_name", "body"),
    [
        ("profile.set", {"label": "door", "value": "{secret}"}),
        ("profile.append", {"label": "door", "addition": "{secret}"}),
        ("profile.replace", {"label": "door", "old": "{secret}", "new": "{secret}"}),
        (
            "procedure.add",
            {"name": "open the door", "situation": "{secret}", "steps": ["{secret}", "push"]},
        ),
    ],
)
def test_a_profile_or_procedure_write_leaves_no_guess_to_confirm(
    stored: Stored, op_name: str, body: dict[str, Any]
) -> None:
    """Fails when the row of a call that writes a profile section or a procedure, each
    stored as a memory value, holds a digest of a PIN in its text or of the call, or
    differs with the PIN."""

    def sent(pin: str) -> dict[str, Any]:
        secret = _SECRET.format(pin=pin)

        def filled(value: Any) -> Any:
            if isinstance(value, list):
                return [filled(item) for item in value]
            return secret if value == "{secret}" else value

        return {**_SCOPE, "agent": "a", **{k: filled(v) for k, v in body.items()}}

    row = stored(op_name, sent("4471"))
    assert row == stored(op_name, sent("9052")) and WITHHELD_KEY in row
    assert _confirmed(row, sent) == []


def _filled(value: Any, secret: str) -> Any:
    """`value` with each `{secret}` in it, at any depth, replaced by `secret`."""
    if isinstance(value, dict):
        return {key: _filled(item, secret) for key, item in value.items()}
    if isinstance(value, list):
        return [_filled(item, secret) for item in value]
    return secret if value == "{secret}" else value


_ASKED = {
    "question": "{secret}",
    "context": "{secret}",
    "options": [{"id": "a", "label": "{secret}", "why": "{secret}"}, {"id": "b", "label": "wait"}],
    "recommended": "a",
    "recommended_reason": "{secret}",
    "links": {"files": ["{secret}"]},
}
_ANSWERED = {"question_id": "q1", "choice": "other", "text": "{secret}", "note": "{secret}"}


@pytest.mark.parametrize(
    ("op_name", "body"), [("question.ask", _ASKED), ("question.answer", _ANSWERED)]
)
def test_a_question_or_its_answer_leaves_no_guess_to_confirm(
    stored: Stored, op_name: str, body: dict[str, Any]
) -> None:
    """Fails when the row of a question or of its answer, whose texts the question stores
    masked and the answer writes as a decision's outcome and reasoning, holds a digest of
    a PIN in them or of the call, or differs with the PIN; or when the audit row of an
    answer does."""

    def sent(pin: str) -> dict[str, Any]:
        return {**_SCOPE, "agent": "a", **_filled(body, _SECRET.format(pin=pin))}

    row = stored(op_name, sent("4471"))
    assert row == stored(op_name, sent("9052")) and WITHHELD_KEY in row
    assert _confirmed(row, sent) == []
    model = OPERATIONS_BY_NAME[op_name].input_model
    subjects = [input_subject(model.model_validate(sent(pin))) for pin in ("4471", "9052")]
    assert subjects[0] == subjects[1]
    if op_name == "question.answer":
        length = {"chars": len(_SECRET.format(pin="4471"))}
        assert (subjects[0]["text"], subjects[0]["note"]) == (length, length)


def _snapshot(text: str) -> dict[str, Any]:
    """A `namespace.restore` payload whose one memory holds `text`."""
    row = {
        "memory_id": "00000000-0000-4000-8000-000000000001",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "run_id": "-",
        "memory_key": "door",
        "memory_type": "semantic",
        "value": text,
        "confidence": 1.0,
        "source_trace": "",
        "pinned": False,
    }
    return {
        "snapshot_id": "00000000-0000-4000-8000-000000000002",
        "org": "acme",
        "source_namespace": "team",
        "created_at": "2026-01-01T00:00:00Z",
        "memory_count": 1,
        "type_count": 0,
        "grant_count": 0,
        "audit_tail_count": 0,
        "include_embeddings": False,
        "memories": [row],
        "types": [],
        "grants": [],
        "audit_tail": [],
    }


def test_a_declared_run_intent_leaves_no_guess_to_confirm(stored: Stored) -> None:
    """Fails when the row of a `run.intent` that declares a summary holding a PIN, which
    the run's intent row stores blacklist-masked, differs with the PIN, keeps a digest of
    the summary or of the call, or keeps the summary other than by its length."""

    def body(pin: str) -> dict[str, Any]:
        summary = _SECRET.format(pin=pin)
        return {**_SCOPE, "agent": "a", "run_id": "r1", "source": "declared", "summary": summary}

    row = stored("run.intent", body("4471"))
    assert row == stored("run.intent", body("9052"))
    assert _confirmed(row, body) == []
    assert "summary" not in row
    assert _withheld_lengths(row) == {"summary": len(_SECRET.format(pin="4471"))}


def test_a_set_aside_note_that_reads_high_as_the_row_keeps_it_is_withheld(
    stored: Stored,
) -> None:
    """Fails when the row of a set-aside whose note reads as high only as the row keeps it
    (`record_kinds.clean_note` drops the control character between the label and the PIN)
    differs with the PIN, keeps a digest of the note or of the call, or keeps the note
    other than by its length."""

    def note(pin: str) -> str:
        return f"Door PIN:\x00{pin}"

    def body(pin: str) -> dict[str, Any]:
        return {**_SCOPE, "agent": "a", "memory_key": "door", "note": note(pin)}

    assert not holds_high_text(note("4471"))
    assert holds_high_text(record_kinds.clean_note(note("4471")))
    row = stored("memory.set_aside", body("4471"))
    assert row == stored("memory.set_aside", body("9052"))
    assert "note" not in row and _withheld_lengths(row) == {"note": len(note("4471"))}
    values = set(row.values())
    guesses = {
        pin: {_outsider_text_digest(note(pin)), _outsider_digest(_without_identity(body(pin)))}
        for pin in _PINS
    }
    assert [pin for pin, digests in guesses.items() if digests & values] == []


# `text` in the shape a field takes, by its name: a field not named holds the text itself.
_SHAPES: dict[str, Callable[[str], Any]] = {
    "entries": lambda text: [{"memory_key": "door", "value": text}],
    "messages": lambda text: [{"role": "user", "content": text}],
    "external": lambda text: [{"label": text, "address": "https://wiki.example", "state": "read"}],
    "plan": lambda text: [{"item": "i1", "action": "revise", "target": {}, "value": text}],
    "payload": _snapshot,
    "original_bytes_b64": lambda text: base64.b64encode(text.encode()).decode(),
    "relations": lambda text: [["door", "opens with", text]],
    "fields": lambda text: {"outcome": text},
    "alternatives": lambda text: [text],
    "evidence_refs": lambda text: [text],
    "steps": lambda text: [text, "lock the door"],
    "metadata": lambda text: {"note": text},
    "graph": lambda text: {"nodes": [{"id": "n1", "text": text}]},
    "reflection": lambda text: {"what_worked": [text]},
    "clusters": lambda text: [
        {
            "cluster_hash": "a" * 64,
            "canonical_key": "door",
            "canonical_value": text,
            "members": [
                {"memory_key": key, "memory_id": key, "content_sha256": "b" * 64}
                for key in ("door-1", "door-2")
            ],
        }
    ],
    "citations": lambda text: [{"ref": {"key": "door.md", "version": 1}, "quote": text}],
    "options": lambda text: [{"id": "a", "label": text}, {"id": "b", "label": "wait"}],
    "links": lambda text: {"files": [text]},
    "summary": lambda text: {"done": text},
    "checks": lambda text: [{"name": "pytest", "result": "pass", "command": text}],
    "commits": lambda text: [{"sha": "c" * 40, "subject": text}],
    "chunks": lambda text: [{"session_id": "s", "content": text}],
    "digests": lambda text: [{"session_id": "s", "summary_text": text}],
    "evidence": lambda text: [text],
    "session_values": lambda text: [text],
    "last_messages": lambda text: [{"role": "user", "content": text}],
    "requirements": lambda text: [{"id": "R1", "text": text}],
}
# Where an entry of a field holds the text another way than `_SHAPES` gives it.
_OP_SHAPES: dict[tuple[str, str], Callable[[str], Any]] = {
    ("memory.import", "entries"): lambda text: [{"value": text}],
    ("knowledge.bulk_add", "entries"): lambda text: [
        {"source_uri": "notes/door.md", "content": text}
    ],
    ("run.intent", "summary"): lambda text: text,
}


def _shaped(op_name: str, field: str, text: str) -> Any:
    """`text` in a shape the field of the op's input accepts."""
    shape = _OP_SHAPES.get((op_name, field)) or _SHAPES.get(field) or (lambda text: text)
    return shape(text)


# Each field an input marks `LedgerWithheld`, and which values its mark withholds:
# `always` every one (`LEDGER_WITHHELD`: the call cannot tell what the store withholds),
# and `high` one that reads as high.
_WITHHELD: list[tuple[str, str, str]] = [
    ("blacklist.add", "pattern", "always"),
    ("blacklist.add", "reason", "always"),
    ("conflicts.resolve", "reason", "always"),
    ("content.screen", "text", "always"),
    ("conversation.append", "content", "high"),
    ("conversation.create", "title", "high"),
    ("conversation.import", "content", "high"),
    ("conversation.save_message", "content", "high"),
    ("conversation.update", "title", "high"),
    ("decision.outcome", "realized_outcome", "always"),
    ("decision.record", "alternatives", "always"),
    ("decision.record", "category", "always"),
    ("decision.record", "outcome", "always"),
    ("decision.record", "reasoning", "always"),
    ("decision.record", "scenario", "always"),
    ("decision.review", "fields", "always"),
    ("decision.review", "note", "always"),
    ("decision.review", "reason", "always"),
    ("experiment.record", "conditions", "always"),
    ("experiment.record", "evidence_refs", "always"),
    ("experiment.record", "name", "always"),
    ("experiment.record", "result", "always"),
    ("experiment.record", "tried", "always"),
    ("hypothesis.record", "claim", "always"),
    ("hypothesis.record", "name", "always"),
    ("hypothesis.record", "rationale", "always"),
    ("hypothesis.record", "refutation_criterion", "always"),
    ("knowledge.add", "content", "always"),
    ("knowledge.add", "description", "always"),
    ("knowledge.add", "original_bytes_b64", "always"),
    ("knowledge.add", "title", "always"),
    ("knowledge.bulk_add", "entries", "always"),
    ("knowledge.corrections.cancel", "reason", "high"),
    ("knowledge.corrections.checkpoint", "external", "high"),
    ("knowledge.corrections.checkpoint", "reason", "high"),
    ("knowledge.corrections.close", "plan", "always"),
    ("knowledge.corrections.close", "reason", "high"),
    ("knowledge.ingest", "description", "always"),
    ("knowledge.ingest", "title", "always"),
    ("knowledge.update_metadata", "description", "always"),
    ("knowledge.update_metadata", "title", "always"),
    ("knowledge.upsert", "content", "always"),
    ("knowledge.upsert", "description", "always"),
    ("knowledge.upsert", "original_bytes_b64", "always"),
    ("knowledge.upsert", "title", "always"),
    ("learnings.review", "reason", "always"),
    ("learnings.review", "value", "always"),
    ("memory.amend", "value", "always"),
    ("memory.append_batch", "entries", "always"),
    ("memory.apply", "reason", "always"),
    ("memory.bulk_set", "entries", "always"),
    ("memory.consolidate_apply", "clusters", "always"),
    ("memory.copy_to", "rationale", "always"),
    ("memory.cross_promote", "rationale", "always"),
    ("memory.demote", "rationale", "always"),
    ("memory.import", "entries", "always"),
    ("memory.import_curated", "content", "always"),
    ("memory.import_evidence", "chunks", "always"),
    ("memory.import_evidence", "digests", "always"),
    ("memory.link", "evidence", "always"),
    ("memory.link", "explanation", "always"),
    ("memory.link", "label", "always"),
    ("memory.lock", "reason", "always"),
    ("memory.move", "value", "always"),
    ("memory.pin", "citations", "always"),
    ("memory.pin", "expire_reason", "always"),
    ("memory.pin", "relations", "always"),
    ("memory.pin", "value", "always"),
    ("memory.promote", "rationale", "always"),
    ("memory.proposal_decide", "reason", "always"),
    ("memory.reject", "rejection_reason", "always"),
    ("memory.set", "citations", "always"),
    ("memory.set", "expire_reason", "always"),
    ("memory.set", "relations", "always"),
    ("memory.set", "value", "always"),
    ("memory.set_aside", "note", "high"),
    ("memory.set_from_messages", "extraction_instructions", "always"),
    ("memory.set_from_messages", "last_messages", "high"),
    ("memory.set_from_messages", "messages", "high"),
    ("memory.set_from_messages", "session_values", "always"),
    ("memory.suggest_change", "reason", "always"),
    ("memory.suggest_change", "value", "always"),
    ("memory.suggestion_decide", "note", "always"),
    ("memory.touch", "expire_reason", "always"),
    ("memory.update", "reason", "always"),
    ("memory.update", "relations", "always"),
    ("memory.update", "value", "always"),
    ("memory.update_by_id", "relations", "always"),
    ("memory.update_by_id", "value", "always"),
    ("memory.user_corrections.undecline", "subject", "always"),
    ("namespace.restore", "payload", "always"),
    ("observe.record", "error", "always"),
    ("observe.record", "metadata", "always"),
    ("observe.record", "tool_input", "always"),
    ("observe.record", "tool_output", "always"),
    ("procedure.add", "graph", "always"),
    ("procedure.add", "metadata", "always"),
    ("procedure.add", "situation", "always"),
    ("procedure.add", "steps", "always"),
    ("procedure.fork", "reason", "always"),
    ("procedure.revise", "graph", "always"),
    ("procedure.revise", "reason", "always"),
    ("profile.append", "addition", "always"),
    ("profile.append", "separator", "always"),
    ("profile.replace", "new", "always"),
    ("profile.replace", "old", "always"),
    ("profile.set", "value", "always"),
    ("question.answer", "note", "always"),
    ("question.answer", "text", "always"),
    ("question.ask", "context", "always"),
    ("question.ask", "links", "always"),
    ("question.ask", "options", "always"),
    ("question.ask", "question", "always"),
    ("question.ask", "recommended_reason", "always"),
    ("requirement.record", "exception", "always"),
    ("requirement.record", "name", "always"),
    ("requirement.record", "rationale", "always"),
    ("requirement.record", "source", "always"),
    ("requirement.record", "statement", "always"),
    ("run.begin", "requirements", "always"),
    ("run.complete", "checks", "always"),
    ("run.complete", "commits", "always"),
    ("run.complete", "final_response", "always"),
    ("run.complete", "metadata", "always"),
    ("run.complete", "reflection", "always"),
    ("run.complete", "summary", "always"),
    ("run.grade", "reason", "always"),
    ("run.intent", "summary", "always"),
    ("run.progress", "checks", "always"),
    ("run.progress", "commits", "always"),
    ("run.progress", "doing", "always"),
    ("run.progress", "last_action", "always"),
]
_WITHHELD_IDS = [f"{op}:{field}" for op, field, _ in _WITHHELD]


def _marks(op_name: str, field: str) -> list[LedgerWithheld]:
    info = OPERATIONS_BY_NAME[op_name].input_model.model_fields[field]
    return [m for m in info.metadata if isinstance(m, LedgerWithheld)]


def test_every_field_an_input_marks_ledger_withheld_is_listed() -> None:
    """Fails when an op's input gains or loses a `LedgerWithheld` field this file does not
    list, or a listed field's mark withholds other values than the list says."""
    marked = sorted(
        (op.name, name)
        for op in ALL_OPERATIONS
        for name, info in op.input_model.model_fields.items()
        if any(isinstance(m, LedgerWithheld) for m in info.metadata)
    )
    assert marked == sorted((op_name, field) for op_name, field, _ in _WITHHELD)
    for op_name, field, kind in _WITHHELD:
        marks = _marks(op_name, field)
        assert (marks == [LEDGER_WITHHELD]) is (kind == "always"), (op_name, field)


# Why the ledger row may keep a place in a field of an op in the census below that can
# hold text: no place named here holds text a secret's screen or the `high` tier keeps
# from a reader. A place is a field of the input, or a field of a model, a TypedDict or a
# dataclass the input holds, by its path (`_text_places`): `a.b` is the field `b` of the
# record `a` holds, `a[].b` of each record of the list `a`, `a{}.b` of each record a
# mapping `a` holds, and `a.*` the undeclared keys of a record that keeps them. A field
# whose own type holds text (a string, a list of strings, a free-form object) is one place
# however deep the text sits in it. The identity keys, which are columns of the row, and a
# field named for a SHA-256, which the ledger leaves out at any depth, need no entry.
_A_KEY = "a key, an id, a version or a cursor of a row, a candidate, an offer or a rule"
_A_SCOPE = "a scope: an org, a namespace, an identity or who reads the answer"
_A_NAME = "a name the memory key is made of"
_A_LABEL = "a label the row carries beside its value: a tag, an entity, a type or a relation"
_A_ADDRESS = "an address: a path, a URI, a commit, a provenance tag or a check's id"
_A_WHO = "who acted or graded: a person's, an agent's, a tool's or an integration's name"
_A_WORD = "a word from a set the handler checks: an option id, a source class, a projection"
_A_TIME = "a date or a time"
_A_REASON = "the caller's reason, which the audit row keeps as sent and no row holds"
_STEP = (
    "the ids and options of the extraction steps, which no memory row or decision record"
    " holds: a step reads its id and `judge` alone"
)
_NOT_A_TEXT: dict[str, dict[str, str]] = {
    "blacklist.add": {"created_by": _A_WHO},
    "blacklist.sweep": {"pattern_id": _A_KEY},
    "code.refresh": {"consumer": _A_WHO, "expected_head": _A_ADDRESS},
    "conflicts.bulk_accept": {"items[].memory_id": _A_KEY, "items[].peer_id": _A_KEY},
    "conflicts.resolve": {"memory_id": _A_KEY, "peer_id": _A_KEY, "resolved_by": _A_WHO},
    "decision.outcome": {"audience": _A_SCOPE, "memory_key": _A_KEY},
    "decision.record": {
        "answered_via": _A_WORD,
        "audience": _A_SCOPE,
        "caused_by": _A_KEY,
        "decision_maker": _A_WHO,
        "depends_on": _A_KEY,
        "evidence[].namespace": _A_SCOPE,
        "evidence[].source_uri": _A_ADDRESS,
        "files": _A_ADDRESS,
        "influenced_by": _A_KEY,
        "owner": _A_WHO,
        "source_resource_id": _A_ADDRESS,
        "supersedes": _A_KEY,
        "tags": _A_LABEL,
    },
    "decision.review": {"memory_id": _A_KEY},
    "experiment.record": {
        "audience": _A_SCOPE,
        "depends_on": _A_KEY,
        "memory_key": _A_KEY,
        "tags": _A_LABEL,
        "tests[].key": _A_KEY,
    },
    "governance.declassify": {
        "audience": _A_SCOPE,
        "drop_namespaces": _A_SCOPE,
        "filter.run": _A_KEY,
        "filter.source_class": "a source class, matched as sent against the rows' own",
        "filter.tags": _A_LABEL,
        "filter.writer": _A_WHO,
        "items[].id": _A_KEY,
        "reason": _A_REASON,
        "run": _A_KEY,
    },
    "hypothesis.record": {
        "audience": _A_SCOPE,
        "depends_on": _A_KEY,
        "memory_key": _A_KEY,
        "tags": _A_LABEL,
    },
    "knowledge.corrections.apply": {"audience": _A_SCOPE, "correction_id": _A_KEY},
    "knowledge.corrections.close": {"audience": _A_SCOPE, "correction_id": _A_KEY},
    "knowledge.restore": {"source_uri": _A_ADDRESS},
    "learnings.review": {"approver": _A_WHO, "candidate_id": _A_KEY},
    "memory.amend": {
        "memory_key": _A_KEY,
        "reason": _A_REASON,
        "source_trace": _A_ADDRESS,
    },
    "memory.append_batch": {"audience": _A_SCOPE},
    "memory.apply": {
        "label.tags": _A_LABEL,
        "target.filter.key_prefix": _A_KEY,
        "target.filter.memory_type": _A_LABEL,
        "target.filter.source_trace": _A_ADDRESS,
        "target.filter.tags_all": _A_LABEL,
        "target.filter.tags_any": _A_LABEL,
        "target.keys": _A_KEY,
        "target.rows[].memory_key": _A_KEY,
        "target.rows[].version": _A_KEY,
        "target.search.query": "the query that picks the rows, which no memory row or decision"
        " record holds: the ledger digests it as it digests a search's query, the audit row"
        " keeps its length alone (`audit.input_subject`), and only an operator's opt-in"
        " keeps it in clear (`search_trace_log_enabled`, `memory_query_nodes_enabled`, each"
        " also behind the namespace's capture consent)",
    },
    "memory.apply_everywhere": {"memory_id": _A_KEY, "memory_key": _A_KEY},
    "memory.bulk_set": {"audience": _A_SCOPE},
    "memory.change_request_decide": {
        "fingerprint": "the change's id, a digest of a text that a request stores only when"
        " it neither reads high nor rewrites a high memory, which the card serves",
        "if_version": _A_KEY,
        "memory_id": _A_KEY,
    },
    "memory.change_requests": {
        "audience": _A_SCOPE,
        "cursor": _A_KEY,
        # The digest of what a cut reply's first page read, which `cut.next` sends.
        "reply_set": _A_KEY,
    },
    "memory.clear": {"confirm_subject": _A_SCOPE},
    "memory.consolidate": {"audience": _A_SCOPE},
    "memory.copy_rule.run": {"rule_id": _A_KEY},
    "memory.copy_to": {
        "from_agent": _A_SCOPE,
        "from_namespace": _A_SCOPE,
        "from_org": _A_SCOPE,
        "from_session_id": _A_SCOPE,
        "from_user_id": _A_SCOPE,
        "memory_key": _A_KEY,
        "target_agent": _A_SCOPE,
        "target_key": _A_KEY,
        "to_namespace": _A_SCOPE,
    },
    "memory.cross_promote": {
        "from_memory_id": _A_KEY,
        "from_namespace": _A_SCOPE,
        "from_org": _A_SCOPE,
        "target_agent": _A_SCOPE,
        "target_key": _A_KEY,
        "to_namespace": _A_SCOPE,
    },
    "memory.dedup_collapse": {"prefix": _A_KEY},
    "memory.dedup_resolve": {
        "canonical_id": _A_KEY,
        "canonical_key": _A_KEY,
        "confirm_canonical_key": _A_KEY,
        "duplicate_id": _A_KEY,
        "duplicate_key": _A_KEY,
    },
    "memory.delete": {"memory_key": _A_KEY},
    "memory.delete_version": {"memory_key": _A_KEY, "version": _A_KEY},
    "memory.demote": {"memory_key": _A_KEY},
    "memory.import_curated": {
        "audience": _A_SCOPE,
        "extra_tags": _A_LABEL,
        "source_uri": _A_ADDRESS,
    },
    "memory.import_evidence": {"source_trace": _A_ADDRESS},
    "memory.link": {
        "from_key": _A_KEY,
        "relation": _A_LABEL,
        "successor_key": _A_KEY,
        "to_key": _A_KEY,
    },
    "memory.lock": {"locked_by": _A_WHO, "memory_key": _A_KEY},
    "memory.move": {
        "audience": _A_SCOPE,
        "entities": _A_LABEL,
        "from_key": _A_KEY,
        "memory_type": _A_LABEL,
        "source_resource_id": _A_ADDRESS,
        "tags": _A_LABEL,
        "to_key": _A_KEY,
    },
    "memory.outcome": {"memory_id": _A_KEY, "memory_key": _A_KEY, "source": _A_WHO},
    "memory.pin": {
        "audience": _A_SCOPE,
        "derived_from": _A_ADDRESS,
        "derived_from_run": _A_KEY,
        "entities": _A_LABEL,
        "entity_types": _A_LABEL,
        "files": _A_ADDRESS,
        "labels": _A_SCOPE,
        "memory_key": _A_KEY,
        "memory_type": _A_LABEL,
        "source_class": _A_WORD,
        "source_resource_id": _A_ADDRESS,
        "source_trace": _A_ADDRESS,
        "tags": _A_LABEL,
    },
    "memory.promote": {
        "approver": _A_WHO,
        "memory_key": _A_KEY,
        "promoted_from_candidate_id": _A_KEY,
        "target_key": _A_KEY,
    },
    "memory.proposal_decide": {
        # Each key of `approved_rows` is a memory key.
        "approved_rows": _A_KEY,
        "approved_rows{}.memory_id": _A_KEY,
        "approved_rows{}.version": _A_KEY,
        "memory_keys": _A_KEY,
    },
    "memory.move_to_team": {"memory_key": _A_KEY, "new_key": _A_KEY},
    "memory.redact": {
        "memory_id": _A_KEY,
        "reason": "the redaction's reason, which memory.history serves as written",
        "redacted_by": _A_WHO,
        "version": _A_KEY,
    },
    "memory.reindex": {"cursor": _A_KEY},
    "memory.reject": {"memory_key": _A_KEY},
    "memory.restore": {"if_superseded_by": _A_KEY, "memory_key": _A_KEY},
    "memory.set": {
        "audience": _A_SCOPE,
        "derived_from": _A_ADDRESS,
        "derived_from_run": _A_KEY,
        "entities": _A_LABEL,
        "entity_types": _A_LABEL,
        "files": _A_ADDRESS,
        "labels": _A_SCOPE,
        "memory_key": _A_KEY,
        "memory_type": _A_LABEL,
        "source_class": _A_WORD,
        "source_resource_id": _A_ADDRESS,
        "source_trace": _A_ADDRESS,
        "tags": _A_LABEL,
    },
    "memory.set_aside": {"audience": _A_SCOPE, "memory_key": _A_KEY},
    "memory.set_from_messages": {
        "audience": _A_SCOPE,
        "changed_files[].definitions": "the names of the definitions the changed lines are in",
        "changed_files[].modified_at": _A_TIME,
        "changed_files[].path": _A_ADDRESS,
        "extra_tags": _A_LABEL,
        "memory_key": _A_KEY,
        "observation_date": _A_TIME,
        "pipeline_steps": _STEP,
        "record_schema": "the field names and types of the record to extract, and the words"
        " a category field takes",
        "served_keys": _A_KEY,
    },
    "memory.suggest_change": {"if_version": _A_KEY, "memory_id": _A_KEY, "memory_key": _A_KEY},
    "memory.suggestion_decide": {"ids": _A_KEY},
    "memory.touch": {
        "clear_expiry_at_version": _A_KEY,
        "memory_key": _A_KEY,
        "memory_keys": _A_KEY,
    },
    "memory.unlock": {"memory_key": _A_KEY, "unlocked_by": _A_WHO},
    "memory.unpin": {"memory_key": _A_KEY},
    "memory.update": {
        "concepts": _A_LABEL,
        "entities": _A_LABEL,
        "entity_types": _A_LABEL,
        "memory_key": _A_KEY,
        "tags": _A_LABEL,
    },
    "memory.update_by_id": {
        "concepts": _A_LABEL,
        "entities": _A_LABEL,
        "entity_types": _A_LABEL,
        "memory_id": _A_KEY,
        "tags": _A_LABEL,
    },
    "memory.user_corrections.accept": {"offer_id": _A_KEY},
    "memory.user_corrections.decline": {"offer_id": _A_KEY},
    "memory.user_corrections.dismiss": {"event_id": _A_KEY, "memory_key": _A_KEY},
    "memory.verify": {"actor": _A_WHO, "memory_id": _A_KEY, "memory_key": _A_KEY},
    "namespace.restore": {"rebind_agent": _A_SCOPE, "target_namespace": _A_SCOPE},
    "namespace.rollback": {"memory_keys": _A_KEY},
    "observe.record": {
        "action_type": _A_LABEL,
        "audience": _A_SCOPE,
        "file_paths": _A_ADDRESS,
        "observation_date": _A_TIME,
        "observed_at": _A_TIME,
        "tags": _A_LABEL,
        "tool_name": _A_WHO,
    },
    "ops.projection_failures.retry": {"projection": _A_WORD},
    "procedure.add": {"name": _A_NAME, "tags": _A_LABEL},
    "procedure.evolve": {"audience": _A_SCOPE, "memory_key": _A_KEY},
    "procedure.fork": {
        "audience": _A_SCOPE,
        "from_namespace": _A_SCOPE,
        "from_org": _A_SCOPE,
        "memory_key": _A_KEY,
        "new_name": _A_NAME,
    },
    "procedure.revise": {"audience": _A_SCOPE, "memory_key": _A_KEY},
    "profile.append": {"label": _A_NAME},
    "profile.replace": {"label": _A_NAME},
    "profile.set": {"label": _A_NAME, "source_trace": _A_ADDRESS},
    "question.answer": {"audience": _A_SCOPE, "choice": _A_WORD, "question_id": _A_KEY},
    "requirement.record": {
        "audience": _A_SCOPE,
        "depends_on": _A_KEY,
        "derived_from": _A_KEY,
        "memory_key": _A_KEY,
        "tags": _A_LABEL,
    },
    "run.complete": {
        "memories_delivered": _A_KEY,
        "memories_likely_used": _A_KEY,
        "memories_misled": _A_KEY,
        "memories_used": _A_KEY,
        "recalled_keys": _A_KEY,
        "used_versions": _A_KEY,
    },
    "run.grade": {"ref": _A_ADDRESS, "source": _A_WHO},
    "stewardship.review": {"audience": _A_SCOPE, "target_key": _A_KEY},
}


def _withheld_here(info: FieldInfo) -> bool:
    """Whether the field carries a `LedgerWithheld` mark in its own metadata, the one place
    the ledger reads a mark (`event_args._ledger_withheld`)."""
    return any(isinstance(mark, LedgerWithheld) for mark in info.metadata)


def _text_places(tp: Any, path: str, seen: frozenset[type] = frozenset()) -> Iterator[str]:
    """Each place below `path` where a value of `tp` can hold text, by the walk that
    classifies content (`content.text_shape`, `content.record_fields`): the path itself
    when a leaf of `tp` outside the records nested in it holds text, then each field of
    such a record, but a field named for a SHA-256, which the ledger and an audit row
    built from the input leave out at any depth. A record already on the path adds no
    place its first visit did not."""
    text, records = content.text_shape(tp)
    if text:
        yield path
    for record, suffix in records:
        if record not in seen:
            for name, field in content.record_fields(record):
                if not names_a_hash(name):
                    yield from _text_places(field, f"{path}{suffix}.{name}", seen | {record})


def _unmarked_text(model: type[BaseModel]) -> set[str]:
    """Each place where a call of an op whose input is `model` can send text its ledger row
    keeps: in a field the input does not mark `LedgerWithheld`, at any depth, and under a
    key it does not declare (`*`) where it keeps such keys."""
    infos = model.model_fields
    return {
        place
        for name, field in content.record_fields(model)
        if name not in IDENTITY_KEYS
        and not names_a_hash(name)
        and not (name in infos and _withheld_here(infos[name]))
        for place in _text_places(field, name, frozenset({model}))
    }


# What writes a memory row or a decision record: the point write, the record, the
# Postgres commit, the row builders, the row inserts, and the redactions that rewrite
# stored versions in place.
_ROW_WRITERS: tuple[Callable[..., Any], ...] = (
    handle_memory_set,
    handle_decision_record,
    commit_versions,
    build_memory_version_row,
    build_embedding_row,
    insert_memory_versions,
    insert_versions_over_heads,
    redact_versions,
    redact,
)
# The calls the census does not follow, each of which writes nothing the caller sent: a
# read that waits for the publication pump to deliver revisions other calls committed,
# and a search that scores the document a revision's row would make, in memory.
_WRITES_NOTHING_SENT = frozenset(
    {
        (
            "server.memory.app.pg_admission.wait_searchable",
            "server.memory.app.pg_delivery.deliver_namespace",
        ),
        (
            "server.memory.app.search.overlay.overlay_of",
            "server.memory.app.pg_delivery.search_document",
        ),
    }
)


def _writer_test(writers: Iterable[Callable[..., Any]]) -> Callable[[Callable[..., Any]], bool]:
    """Whether a function the call graph reads is one of `writers`, told by the qualified
    name of the function each unwraps to: the graph reads a decorated function through its
    `__wrapped__`, never as the wrapper a module imports."""
    names = frozenset(name_of(inspect.unwrap(fn)) for fn in writers)
    return lambda fn: name_of(inspect.unwrap(fn)) in names


def _row_writers() -> dict[str, tuple[str, ...]]:
    """Each op whose handler reaches one of `_ROW_WRITERS`, read from the source however
    many calls down, with a shortest chain of calls to one."""
    handlers = [op.handler for op in ALL_OPERATIONS]
    found = paths_to(handlers, _writer_test(_ROW_WRITERS), skip=_WRITES_NOTHING_SENT)
    return {op.name: found[op.handler] for op in ALL_OPERATIONS if op.handler in found}


def test_every_text_a_memory_or_decision_write_takes_is_withheld() -> None:
    """Fails when an op whose handler writes a memory row or a decision record can be sent
    text, in a field or at any depth below one, which its handler can write into the row
    or the record, where the input neither marks the field `LedgerWithheld` nor names the
    place, under the op, in `_NOT_A_TEXT`; or when `_NOT_A_TEXT` names a place no such op
    takes unmarked."""
    writers = _row_writers()
    assert {"memory.set", "decision.record", "memory.lock", "memory.touch"} <= set(writers)
    unmarked = {
        (op_name, place)
        for op_name in writers
        for place in _unmarked_text(OPERATIONS_BY_NAME[op_name].input_model)
    }
    allowed = {(op_name, place) for op_name, places in _NOT_A_TEXT.items() for place in places}
    assert sorted(unmarked - allowed) == []
    assert sorted(allowed - unmarked) == []


class _Word(StrEnum):
    DOOR = "door"


class _Handle(str):
    pass


class _Opaque:
    pass


class _Point(TypedDict):
    label: str
    count: int


@dataclasses.dataclass
class _Pair:
    left: _Handle
    when: datetime


@dataclasses.dataclass
class _Envelope[T]:
    note: str
    count: int


class _Node(BaseModel):
    name: str
    word: _Word
    name_sha256: str = ""
    children: list[_Node] = []


class _Open(BaseModel, extra="allow"):
    size: int = 0


type _Tree = int | list[_Tree]
type _Notes = str | list[_Notes]


class _Probe(BaseModel, arbitrary_types_allowed=True):
    count: int
    choice: Literal["a", "b"]
    word: _Word
    stamp: datetime
    aware: AwareDatetime
    ident: UUID
    proof_sha256: str
    tree: _Tree
    notes: _Notes
    site: HttpUrl
    handle: _Handle
    opaque: _Opaque
    point: _Point
    pairs: list[_Pair]
    env: _Envelope[int]
    nodes: dict[_Word, _Node] | None = None
    opened: _Open
    either: int | Annotated[list[_Handle], Field(max_length=2)]


def test_the_census_finds_text_at_any_depth_and_in_any_class_it_does_not_know() -> None:
    """Fails when the census reads a place that can hold text as one that cannot: a str
    subclass, a URL, a class it does not know, a field of a TypedDict, a dataclass (a
    generic one by its class) or a model held in a list, a mapping or a union, the
    undeclared keys of a model that keeps them, a self-naming alias of text; or reads a
    fixed word, a number, a date or time (an `AwareDatetime` too), an id or a self-naming
    alias of numbers as text, or keeps a field named for a SHA-256 at any depth."""
    assert _unmarked_text(_Probe) == {
        "notes",
        "site",
        "handle",
        "opaque",
        "point.label",
        "pairs[].left",
        "env.note",
        "nodes{}.name",
        "opened.*",
        "either",
    }
    # A class the walk does not know reads as text, whatever pydantic needs to validate
    # it: `EmailStr` without the email validator installed, as here, or with it.
    assert list(_text_places(EmailStr, "to")) == ["to"]


def test_a_text_added_below_a_listed_field_needs_its_own_entry() -> None:
    """Fails when a text field added to a model a field of `_NOT_A_TEXT` holds (a note on
    `memory.apply`'s target, which a lock could store as its reason) passes the census
    under the entries of the places beside it."""

    class Target(ApplyTarget):
        note: str = ""

    class Input(MemoryApplyInput):
        target: Target

    assert _unmarked_text(Input) - set(_NOT_A_TEXT["memory.apply"]) == {"target.note"}


def test_a_row_writer_a_decorator_wraps_is_still_a_row_writer() -> None:
    """Fails when the census, handed a row writer as a decorator returns it, misses the
    function the call graph reads through the wrapper's `__wrapped__`, which would drop
    every op that reaches the writer alone from the census."""

    @functools.wraps(build_memory_version_row)
    def decorated(*args: Any, **kwargs: Any) -> Any:
        return build_memory_version_row(*args, **kwargs)

    assert decorated is not build_memory_version_row
    assert _writer_test([decorated])(build_memory_version_row)
    assert not _writer_test([decorated])(build_embedding_row)


def _marked_in(tp: Any) -> bool:
    """Whether a `LedgerWithheld` mark sits on `tp` or on a type inside it."""
    if get_origin(tp) is Annotated and any(isinstance(m, LedgerWithheld) for m in tp.__metadata__):
        return True
    return any(_marked_in(arg) for arg in get_args(tp))


def _buried_marks(model: type[BaseModel]) -> set[str]:
    """Each place of an input that carries a `LedgerWithheld` mark the ledger does not
    read: inside a field's type, or on a field of a record the input holds."""
    found: set[str] = set()

    def walk(record: type, prefix: str, seen: frozenset[type]) -> None:
        infos = record.model_fields if issubclass(record, BaseModel) else {}
        for name, tp in content.record_fields(record):
            path = prefix + name
            if (prefix and name in infos and _withheld_here(infos[name])) or _marked_in(tp):
                found.add(path)
            for inner, suffix in content.text_shape(tp)[1]:
                if inner not in seen:
                    walk(inner, f"{path}{suffix}.", seen | {inner})

    walk(model, "", frozenset({model}))
    return found


def test_no_input_carries_a_ledger_withheld_mark_the_ledger_does_not_read() -> None:
    """Fails when an op's input carries a `LedgerWithheld` mark anywhere but in the metadata
    of one of its own fields: inside a field's type (`list[Annotated[str, mark]]`) or on a
    field of a model, a TypedDict or a dataclass it holds. The ledger reads the marks of
    the input's own fields alone, so such a mark withholds nothing from the row, though an
    audit row built from the input honours one on a nested model's field (`audit._shape`):
    mark the input's own field instead."""

    class Inner(BaseModel):
        note: Annotated[str, LEDGER_WITHHELD] = ""

    class Body(BaseModel):
        inner: Inner
        notes: list[Annotated[str, LEDGER_WITHHELD]] = []
        own: Annotated[str, LEDGER_WITHHELD] = ""

    assert _buried_marks(Body) == {"inner.note", "notes"}
    buried = {op.name: found for op in ALL_OPERATIONS if (found := _buried_marks(op.input_model))}
    assert buried == {}


@pytest.mark.parametrize(("op_name", "field", "kind"), _WITHHELD, ids=_WITHHELD_IDS)
def test_each_shape_sent_is_one_its_field_accepts(op_name: str, field: str, kind: str) -> None:
    """Fails when this file sends a marked field a text in a shape its model refuses, so a
    case below would test a call no client can make."""
    info = OPERATIONS_BY_NAME[op_name].input_model.model_fields[field]
    form: Any = Annotated[(info.annotation, *info.metadata)]
    accepts: TypeAdapter[Any] = TypeAdapter(form)
    for text in (_SECRET.format(pin="4471"), *_PLAIN):
        accepts.validate_python(_shaped(op_name, field, text))


@pytest.mark.parametrize("restricted", [False, True], ids=["open", "restricted"])
@pytest.mark.parametrize(("op_name", "field", "kind"), _WITHHELD, ids=_WITHHELD_IDS)
def test_the_row_of_a_call_is_the_same_whatever_its_withheld_text_holds(
    stored: Stored,
    monkeypatch: pytest.MonkeyPatch,
    op_name: str,
    field: str,
    kind: str,
    restricted: bool,
) -> None:
    """Fails when the row of a call whose marked field holds a PIN differs with the PIN,
    keeps a digest of the PIN's text or of the call, or names the field other than by its
    length; or when a mark that withholds only high text withholds a plain one. In a
    restricted namespace, whose redaction removes every text first and keeps no length,
    fails when the row differs with the PIN or keeps a digest of it (a write's
    `relations`, which the redaction keeps)."""
    if restricted:
        monkeypatch.setattr(namespace_classification, "is_restricted_cached", lambda o, n: True)

    def sent(text: str) -> dict[str, Any]:
        return {**_SCOPE, "agent": "a", field: _shaped(op_name, field, text)}

    def body(pin: str) -> dict[str, Any]:
        return sent(_SECRET.format(pin=pin))

    row = stored(op_name, body("4471"))
    assert row == stored(op_name, body("9052"))
    assert _confirmed(row, body) == []
    assert field not in row
    if restricted:
        return
    assert field in _withheld_lengths(row)
    plain = [stored(op_name, sent(text)) for text in _PLAIN]
    if kind == "always":
        assert plain[0] == plain[1] and WITHHELD_KEY in plain[0]
    else:
        assert plain[0]["_sha256"] != plain[1]["_sha256"] and WITHHELD_KEY not in plain[0]


def test_a_text_too_long_to_read_is_withheld_unread(stored: Stored) -> None:
    """Fails when a value longer than the mark reads keeps its digest, or when one at that
    length loses it."""

    def row(chars: int) -> dict[str, str]:
        return stored("conversation.append", {**_SCOPE, "agent": "a", "content": "a" * chars})

    assert row(WITHHELD_READ_CHARS + 1)[WITHHELD_KEY] == f"content={WITHHELD_READ_CHARS + 1}"
    assert WITHHELD_KEY not in row(WITHHELD_READ_CHARS)


def test_a_withheld_value_keeps_its_length_as_sent(stored: Stored) -> None:
    """Fails when the length a row keeps of a withheld value leaves out what a key named for
    a SHA-256 inside it holds, which the row drops: the length is that of the value sent."""
    metadata = {"build_sha256": "a" * 64, "note": "lobby"}
    sent = {**_SCOPE, "agent": "a", "run_id": "r1", "status": "done", "metadata": metadata}
    row = stored("run.complete", sent)
    as_sent = json.dumps(metadata, sort_keys=True, separators=(",", ":"))
    assert "metadata" not in row and _withheld_lengths(row)["metadata"] == len(as_sent)


def test_a_check_that_fails_withholds_the_text(
    stored: Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mark whose check raises keeps the digest of the text it could not
    read."""

    def broken(text: str) -> bool:
        raise RuntimeError("unreadable")

    monkeypatch.setattr(sensitivity, "reads_high", broken)
    row = stored("conversation.append", {**_SCOPE, "agent": "a", "content": _PLAIN[0]})
    assert row[WITHHELD_KEY] == f"content={len(_PLAIN[0])}"


def test_a_restricted_namespace_keeps_no_prompt_key_of_a_withheld_text(
    stored: Stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the row of a capture addressed at a restricted namespace, whose redaction
    already left the transcript out, keeps the prompt keys of a transcript that reads high,
    or loses them for a plain one."""
    monkeypatch.setattr(namespace_classification, "is_restricted_cached", lambda org, ns: True)
    answer = {"extract_prompt_keys": ["d" * 64]}

    def row(text: str) -> dict[str, str]:
        messages = [{"role": "user", "content": text}]
        return stored(
            "memory.set_from_messages", {**_SCOPE, "agent": "a", "messages": messages}, answer
        )

    assert "out_extract_prompt_keys" not in row(_SECRET.format(pin="4471"))
    assert "d" * 64 in row(_PLAIN[0])["out_extract_prompt_keys"]


def test_a_capture_of_a_high_transcript_keeps_no_prompt_key(stored: Stored) -> None:
    """Fails when the row of a `memory.set_from_messages` call whose transcript reads high
    keeps the SHA-256 keys of the extractor prompts, which hold the transcript."""
    messages = [{"role": "user", "content": _SECRET.format(pin="4471")}]
    answer = {"extract_prompt_keys": ["d" * 64]}
    row = stored("memory.set_from_messages", {**_SCOPE, "agent": "a", "messages": messages}, answer)
    assert "out_extract_prompt_keys" not in row
    plain = [{"role": "user", "content": _PLAIN[0]}]
    kept = stored("memory.set_from_messages", {**_SCOPE, "agent": "a", "messages": plain}, answer)
    assert "d" * 64 in kept["out_extract_prompt_keys"]


def test_a_pin_split_across_two_messages_is_withheld(stored: Stored) -> None:
    """Fails when a transcript that states a PIN's label in one message and the PIN in the
    next keeps a digest of either: the check reads the texts under one key together, never
    the keys between them."""

    def body(pin: str) -> dict[str, Any]:
        messages = [{"role": "user", "content": "Door PIN:"}, {"role": "user", "content": pin}]
        return {**_SCOPE, "agent": "a", "messages": messages}

    assert holds_high_text(body("4471")["messages"])
    row = stored("memory.set_from_messages", body("4471"))
    assert "messages" in _withheld_lengths(row) and row == stored(
        "memory.set_from_messages", body("9052")
    )
    assert holds_high_text({"badge_pin": "4471"})
    assert not holds_high_text([{"role": "user", "content": t} for t in _PLAIN])


_ANSWER_HASHES = sorted(
    op.name for op in ALL_OPERATIONS if "content_sha256" in op.output_model.model_fields
)


@pytest.mark.parametrize("op_name", _ANSWER_HASHES)
def test_an_answer_hash_is_kept_for_skill_get_alone(stored: Stored, op_name: str) -> None:
    """Fails when the row of an op whose answer holds `content_sha256` keeps it, but for
    `skill.get`, whose fetch census reads it: on the row of a `memory.get` or a write, any
    viewer's `policy.check` would compare a guess with the hash of a value they may not
    read."""
    full = sha256_value(_SECRET.format(pin="4471"))
    row = stored(op_name, {**_SCOPE, "agent": "a"}, {"content_sha256": full})
    assert (row.get("out_content_sha256") == full) is (op_name == "skill.get")
    assert op_name == "skill.get" or full not in row.values()


def _members(annotation: Any) -> list[Any]:
    """The types `annotation` allows, out of `Annotated` and unions, None left out."""
    origin = get_origin(annotation)
    if origin is Annotated:
        return _members(get_args(annotation)[0])
    if origin in (Union, UnionType):
        return [m for a in get_args(annotation) if a is not type(None) for m in _members(a)]
    return [annotation]


def _held_models(annotation: Any) -> Iterator[tuple[type[BaseModel], tuple[str, ...]]]:
    """Each model `annotation` holds, with the steps to it: `[]` an item of a list, `{}`
    a value of an object."""
    for member in _members(annotation):
        origin = get_origin(member)
        if origin in (list, tuple, set, frozenset):
            for model, steps in _held_models(get_args(member)[0]):
                yield model, ("[]", *steps)
        elif origin is dict:
            for model, steps in _held_models(get_args(member)[1]):
                yield model, ("{}", *steps)
        elif isinstance(member, type) and issubclass(member, BaseModel):
            yield member, ()


def _hash_paths(
    model: type[BaseModel], seen: tuple[type[BaseModel], ...] = ()
) -> Iterator[tuple[str, ...]]:
    """The path to each field named for a SHA-256 that `model` reads, at any depth."""
    for name, info in model.model_fields.items():
        if name.endswith("sha256"):
            yield (name,)
            continue
        for inner, steps in _held_models(info.annotation):
            if inner not in seen:
                for rest in _hash_paths(inner, (*seen, model)):
                    yield (name, *steps, *rest)


def _sent_at(path: tuple[str, ...], sha: str) -> Any:
    """A call's JSON holding `sha` at `path`."""
    if not path:
        return sha
    step, *rest = path
    inner = _sent_at(tuple(rest), sha)
    return [inner] if step == "[]" else {"k": inner} if step == "{}" else {step: inner}


_HASH_ARGUMENTS = sorted(
    (op.name, path) for op in ALL_OPERATIONS for path in _hash_paths(op.input_model)
)


@pytest.mark.parametrize(
    ("op_name", "path"),
    _HASH_ARGUMENTS,
    ids=[f"{op}:{'.'.join(path)}" for op, path in _HASH_ARGUMENTS],
)
def test_an_argument_named_for_a_hash_is_left_out(
    stored: Stored, op_name: str, path: tuple[str, ...]
) -> None:
    """Fails when the row of a call keeps, or digests, an argument named for a SHA-256 at
    any depth (`memory.verify`'s `if_match_sha256`, `conflicts.bulk_accept`'s
    `items[].memory_sha256`): it holds the hash the server answered of a stored text,
    which a reader who guesses the text computes too."""

    def body(pin: str) -> dict[str, Any]:
        sha = sha256_value(_SECRET.format(pin=pin))
        return {**_SCOPE, "agent": "a", "memory_key": "door", **_sent_at(path, sha)}

    row = stored(op_name, body("4471"))
    assert len(path) > 1 or path[0] not in row
    assert row == stored(op_name, body("9052"))
    assert _confirmed(row, body) == []


def test_memory_verify_keeps_no_trace_of_the_hash_it_checks(stored: Stored) -> None:
    """Fails when the row of a `memory.verify` holds its `if_match_sha256` or a digest of
    a call that holds it, so a viewer could confirm the value a guess hashes to."""

    def body(pin: str) -> dict[str, Any]:
        sha = sha256_value(_SECRET.format(pin=pin))
        return {**_SCOPE, "agent": "a", "memory_key": "door", "if_match_sha256": sha}

    row = stored("memory.verify", body("4471"))
    assert row == stored("memory.verify", body("9052")) and _confirmed(row, body) == []
    assert row["memory_key"] == "door"
    assert row["_sha256"] == _outsider_digest({"memory_key": "door"})


def test_an_outcome_is_kept_as_a_word_only_where_the_op_declares_one(stored: Stored) -> None:
    """Fails when the row keeps a caller's `outcome` text verbatim, as it keeps
    `memory.outcome`'s word, or renders an `outcome` that is not a text
    (`task.complete`'s object)."""
    assert (
        stored("memory.outcome", {**_SCOPE, "memory_key": "k", "outcome": "used"})["outcome"]
        == "used"
    )
    text = _SECRET.format(pin="4471")
    assert project_args({"outcome": text}, None)["outcome"] == _outsider_text_digest(text)
    record = stored("decision.record", {**_SCOPE, "agent": "a", "category": "c", "outcome": text})
    assert "outcome" not in record and "outcome" in _withheld_lengths(record)
    task = stored("task.complete", {**_SCOPE, "task_id": "t1", "outcome": {"result": text}})
    assert "outcome" not in task


def _placeholder(annotation: Any) -> Any:
    """A value of `annotation`'s type for a field a test does not care about."""
    origin = get_origin(annotation)
    if origin is Annotated:
        return _placeholder(get_args(annotation)[0])
    if origin is Literal:
        return get_args(annotation)[0]
    if origin in (Union, UnionType):
        return _placeholder(next(a for a in get_args(annotation) if a is not type(None)))
    if origin in (list, tuple, set, frozenset):
        return []
    if origin is dict:
        return {}
    if isinstance(annotation, type):
        if issubclass(annotation, BaseModel):
            return _built(annotation, {})
        if issubclass(annotation, Enum):
            return next(iter(annotation))
        if issubclass(annotation, datetime):
            return datetime(2026, 1, 1, tzinfo=UTC)
        for kind, value in ((bool, False), (int, 1), (float, 1.0)):
            if issubclass(annotation, kind):
                return value
    return "x"


def _built(model: type[BaseModel], given: dict[str, Any]) -> BaseModel:
    """An instance of `model` holding `given` and a placeholder in every other field it
    needs, unvalidated: what an audit subject builder reads from an input or an answer."""
    needed = {
        name: _placeholder(info.annotation)
        for name, info in model.model_fields.items()
        if info.is_required() and name not in given
    }
    return model.model_construct(**needed, **given)


def _audit_subject_of(op_name: str, given: dict[str, Any], sha: str) -> dict[str, Any]:
    """The audit subject a call of `op_name` holding `given` gets, by the builder the op
    declares or else `audit.input_subject`, over an answer whose every field named for a
    SHA-256 holds `sha` (a review's hashes before and after)."""
    op = OPERATIONS_BY_NAME[op_name]
    assert op.audit, op_name
    inp = _built(op.input_model, {**_SCOPE, **given})
    if op.audit_subject is None:
        return input_subject(inp)
    hashes = {name: sha for name in op.output_model.model_fields if name.endswith("sha256")}
    return op.audit_subject(inp, _built(op.output_model, hashes).model_dump(mode="json"))


def _holds(subject: dict[str, Any], sha: str) -> bool:
    """Whether `subject` holds `sha`, or the hash of it as a value or a text."""
    text = json.dumps(subject, default=str)
    return any(
        h in text for h in (sha, sha256_value(sha), hashlib.sha256(sha.encode()).hexdigest())
    )


# An input of each op whose audit row is built from it, with a PIN in one marked field.
_AUDITED: list[tuple[str, str, dict[str, Any]]] = [
    ("decision.record", "scenario", {"category": "c", "reasoning": "r", "outcome": "o"}),
    ("decision.review", "fields", {"memory_id": "m1", "action": "correct"}),
    ("knowledge.update_metadata", "title", {"source_uri": "notes/door.md"}),
    ("memory.apply", "reason", {"target": ApplyTarget(keys=["door"]), "action": "lock"}),
    ("memory.import_curated", "content", {}),
    ("memory.lock", "reason", {"memory_key": "door"}),
    ("memory.move", "value", {"from_key": "a", "to_key": "b"}),
    ("memory.suggest_change", "value", {"memory_key": "door"}),
    ("memory.user_corrections.undecline", "subject", {}),
    ("namespace.restore", "payload", {"target_namespace": "dst"}),
]


@pytest.mark.parametrize(("op_name", "field", "rest"), _AUDITED, ids=[a[0] for a in _AUDITED])
def test_an_audit_row_keeps_nothing_of_a_marked_field_but_its_length(
    op_name: str, field: str, rest: dict[str, Any]
) -> None:
    """Fails when the audit subject of a call, by the path the op takes, keeps the text of
    a field the op marks `LedgerWithheld`, a hash of it or the hash its answer states of
    it (`decision.review`'s `sha256_before`): any viewer of the namespace reads
    `audit.list`."""
    text = _SECRET.format(pin="4471")
    sent = _shaped(op_name, field, text)
    if not isinstance(sent, str):
        model = OPERATIONS_BY_NAME[op_name].input_model.model_fields[field].annotation
        assert model is not None
        sent = TypeAdapter(model).validate_python(sent)
    subject = _audit_subject_of(op_name, {**rest, field: sent}, sha256_value(text))
    assert subject and text not in json.dumps(subject, default=str)
    assert not _holds(subject, sha256_value(text))
    if isinstance(sent, str) and (
        OPERATIONS_BY_NAME[op_name].audit_subject is None or field in subject
    ):
        assert subject[field] == {"chars": len(text)}


def _value_at(annotation: Any, path: tuple[str, ...], sha: str) -> Any:
    """A value of `annotation`, models built as `_built` builds them, holding `sha` at
    `path`: at its end, as a value of a map (`approved_sha256`, ids to hashes) where the
    field takes one, or as its key where the map's values hold no text, and in a list
    where the field takes a list and no text."""
    if not path:
        members = _members(annotation)
        for member in members:
            if get_origin(member) is dict:
                values = (get_args(member) or (str, Any))[1]
                if content.text_shape(values)[0]:
                    return {"m1": _value_at(values, (), sha)}
                return {sha: _placeholder(values)}
        listed = any(get_origin(m) in (list, tuple, set, frozenset) for m in members)
        return [sha] if listed and str not in members else sha
    step, *rest = path
    for member in _members(annotation):
        origin = get_origin(member)
        if step == "[]" and origin in (list, tuple, set, frozenset):
            return [_value_at(get_args(member)[0], tuple(rest), sha)]
        if step == "{}" and origin is dict:
            return {"k": _value_at(get_args(member)[1], tuple(rest), sha)}
        if (
            isinstance(member, type)
            and issubclass(member, BaseModel)
            and step in member.model_fields
        ):
            inner = _value_at(member.model_fields[step].annotation, tuple(rest), sha)
            return _built(member, {step: inner})
    raise AssertionError(f"no {step!r} in {annotation!r}")


_AUDITED_HASHES = sorted(
    (op.name, path) for op in ALL_OPERATIONS if op.audit for path in _hash_paths(op.input_model)
)


@pytest.mark.parametrize(
    ("op_name", "path"),
    _AUDITED_HASHES,
    ids=[f"{op}:{'.'.join(path)}" for op, path in _AUDITED_HASHES],
)
def test_an_audit_row_keeps_no_hash_an_argument_or_the_answer_names(
    op_name: str, path: tuple[str, ...]
) -> None:
    """Fails when the audit subject of an audited op differs with an argument named for a
    SHA-256 at any depth (`memory.verify`'s `if_match_sha256`, `conflicts.bulk_accept`'s
    `items[].memory_sha256`, digested with its list), or with a hash its answer states
    (`decision.review`'s, a suite result's `content_sha256`), or holds such a hash or a
    hash of it: each is the hash of a stored text, which a viewer tests guesses against
    through `audit.list`."""
    model = OPERATIONS_BY_NAME[op_name].input_model

    def subject(pin: str) -> dict[str, Any]:
        sha = sha256_value(_SECRET.format(pin=pin))
        field, *rest = path
        given = {field: _value_at(model.model_fields[field].annotation, tuple(rest), sha)}
        return _audit_subject_of(op_name, given, sha)

    assert subject("4471") and subject("4471") == subject("9052")
    assert not _holds(subject("4471"), sha256_value(_SECRET.format(pin="4471")))


# Pairs of texts of one length, a pair for each shape a caller sends: free text, an email
# address and a URL. A value built from one of a pair differs from the other's, and a
# length does not.
_SAMPLES = (
    ("Door PIN: 4471", "Door PIN: 9052"),
    ("ada@example.com", "bob@example.com"),
    ("https://ada.example/notes", "https://bob.example/notes"),
)
# What a builder may raise on a sample its handler would have refused first.
_REFUSALS = (AttributeError, KeyError, ValueError, Refused)


def _strings(value: Any, at: str = "") -> Iterator[tuple[str, str]]:
    """Each string and number `value` holds at any depth, keys of its objects included,
    with its place, a number written as a string."""
    if isinstance(value, dict):
        for i, (key, item) in enumerate(value.items()):
            yield f"{at}{{{i}}}", str(key)
            yield from _strings(item, f"{at}.{key}")
    elif isinstance(value, list | tuple):
        for i, item in enumerate(value):
            yield from _strings(item, f"{at}[{i}]")
    elif isinstance(value, str | int | float) and not isinstance(value, bool):
        yield at, str(value)


def _unkeyed_hashes(
    build: Callable[[str], Any], monkeypatch: pytest.MonkeyPatch
) -> list[str] | None:
    """The places where what `build` makes of a sent text holds a value a reader without
    the root secret computes from the text: a string, a number or a key of an object that
    changes with the text and not with the secret, and neither holds the text nor is part
    of it, which a text kept in clear or cut is. So a hash is found under any name, of a
    normalised text or under a fixed salt. None when `build` refuses every sample.

    It misses a hash under a salt drawn at each call and stored beside it, which changes
    at each build; a value at a place a keyed hash names, which moves with the secret; a
    value of another type, bytes or a set; and a value that differs between the two texts
    of no sample pair, a length or a count."""

    def strings(text: str) -> dict[str, str]:
        # A place named by the text, a key that holds it, is the same place for either text.
        named = re.compile(re.escape(text), re.IGNORECASE)
        return {named.sub("<text>", at): value for at, value in _strings(build(text))}

    found: set[str] = set()
    built = False
    for first, second in _SAMPLES:
        try:
            monkeypatch.setattr(settings, "jwt_secret", "census-root-secret-one")
            one, other = strings(first), strings(second)
            monkeypatch.setattr(settings, "jwt_secret", "census-root-secret-two")
            rekeyed = strings(first)
        except _REFUSALS:
            continue
        built = True
        found |= {
            at
            for at, value in one.items()
            if value != other.get(at)
            and value == rekeyed.get(at)
            and value.casefold() not in first.casefold()
            and first.casefold() not in value.casefold()
        }
    return sorted(found) if built else None


def _place_steps(place: str) -> tuple[str, ...]:
    """The steps of a place of `_text_places` (`items[].note`) as `_sent_at` takes them."""
    return tuple(re.findall(r"\[\]|\{\}|[^.\[\]{}]+", place))


_AUDITED_TEXTS = sorted(
    (op.name, place)
    for op in ALL_OPERATIONS
    if op.audit
    for name, field in content.record_fields(op.input_model)
    if not names_a_hash(name)
    for place in _text_places(field, name, frozenset({op.input_model}))
)


def _shaped_at(op_name: str, place: str, text: str) -> dict[str, Any]:
    """The subject `audit.input_subject` builds from a call of `op_name` holding `text` at
    `place`."""
    return audit._shape(
        OPERATIONS_BY_NAME[op_name].input_model, _sent_at(_place_steps(place), text)
    )


def test_an_audit_row_built_from_an_input_keeps_no_hash_of_any_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the audit subject `audit.input_subject` builds from the input of an
    audited op keeps a hash of a text sent at any place of it, a nested field or a list
    of records included, marked `LedgerWithheld` or not: any viewer of the namespace reads
    `audit.list`, and an unkeyed hash of a short text, such as a `high` memory's text a
    `memory.apply` preview searched for, confirms a guess of it."""
    assert ("memory.apply", "target.search.query") in _AUDITED_TEXTS
    hashed = [
        (op_name, place)
        for op_name, place in _AUDITED_TEXTS
        if _unkeyed_hashes(functools.partial(_shaped_at, op_name, place), monkeypatch)
    ]
    assert hashed == []


def test_a_memory_apply_preview_keeps_no_hash_of_its_search_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the audit row of a `memory.apply` preview whose target is a search keeps
    the query other than as its length: a writer can search for a `high` memory's text,
    and a viewer below the tier would confirm a guess of it against a hash."""
    text = _SECRET.format(pin="4471")
    given = {"target": ApplyTarget(search=ApplySearch(query=text)), "action": "lock", "limit": 5}
    subject = _audit_subject_of("memory.apply", {**given, "reason": "r"}, sha256_value(text))
    assert subject["dry_run"] is True
    assert subject["target"]["search"]["query"] == {"chars": len(text)}
    assert text not in json.dumps(subject)

    def preview(query: str) -> dict[str, Any]:
        target = ApplyTarget(search=ApplySearch(query=query))
        return _audit_subject_of("memory.apply", {**given, "target": target, "reason": "r"}, "")

    assert _unkeyed_hashes(preview, monkeypatch) == []


_DECLARED_TEXTS = sorted(
    (op.name, place)
    for op in ALL_OPERATIONS
    if op.audit and op.audit_subject is not None
    for name, field in content.record_fields(op.input_model)
    if not names_a_hash(name)
    for place in _text_places(field, name, frozenset({op.input_model}))
)
# Values a declared builder needs beside the text, as its handler checked them first, or
# to name what the call sent at all (a removal's requester, with its documents only).
_SAMPLE_REST: dict[str, dict[str, Any]] = {
    "knowledge.source.remove": {"delete_documents": True},
    "live.source.set_spec": {"spec": {"operations": []}},
    "memory.instructions_sync": {"repo": "repo:0123456789"},
}
# Each op, or `op:place`, whose declared builder builds no subject from a sample input, and
# why. The `org` builders read what their handler left on the input, and
# `tests/unit/test_identity_audit_subjects.py` runs them on it.
_UNSAMPLED = {
    "org.issuers.set": "reads the issuer its handler wrote",
    "org.scim.revoke": "reads the token its handler found",
    "org.set_identity_source": "reads the sources its handler designated and ended",
    "org.sso.delete": "reads the connection its handler removed",
    "org.sso.set": "reads the connection its handler wrote",
    "knowledge.suites.add_draft:case.origin[].namespace": "refuses an origin entry that "
    "names no run and no report",
    "memory.instructions_sync:repo": "refuses a repository that is no repo:<id> tag or "
    "remote URL, and names one by that tag",
}
# Each place whose text a declared builder keeps an unkeyed hash of, and why it stays: no
# one can guess the text, or a reader matches rows by the hash.
_HASHED_ON_PURPOSE = {
    **{
        ("erasure.speaker_preview", f"identifiers.{kind}"): "a person's hash salted by the org "
        "and a version, never the root secret, so a later step of the erasure compares it "
        "after a rotation (`docs/architecture/speaker-erasure.md`)"
        for kind in ("emails", "slack_user_ids", "speaker_names", "upstream_ids")
    },
    ("grants.accept_invite", "secret"): "the server mints the secret from 32 random bytes "
    "and stores the invitation under its hash",
    ("knowledge.source.exclude", "add"): "a document's address, by the hash the document's "
    "audit trail matches (`server/insights/store/audit.py`)",
    ("knowledge.source.exclude", "remove"): "a document's address, by the hash the "
    "document's audit trail matches",
}


def _declared_at(op_name: str, place: str, text: str) -> dict[str, Any]:
    """The subject the builder `op_name` declares makes of a call holding `text` at
    `place`."""
    field, *rest = _place_steps(place)
    annotation = OPERATIONS_BY_NAME[op_name].input_model.model_fields[field].annotation
    given = {**_SAMPLE_REST.get(op_name, {}), field: _value_at(annotation, tuple(rest), text)}
    return _audit_subject_of(op_name, given, sha256_value(_PLAIN[0]))


def test_a_declared_audit_subject_keeps_no_unkeyed_hash_of_a_text_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the `audit_subject` an audited op declares, run on an input that holds a
    text at one place of it, keeps a value a reader computes from that text without the
    root secret (`_unkeyed_hashes`), where `_HASHED_ON_PURPOSE` does not say why it stays;
    or when a builder builds no subject from such an input and `_UNSAMPLED` does not say
    why. A keyed hash (`audit.keyed`) passes."""
    hashed: list[tuple[str, str]] = []
    unsampled: set[str] = set()
    for op_name, place in _DECLARED_TEXTS:
        found = _unkeyed_hashes(functools.partial(_declared_at, op_name, place), monkeypatch)
        if found is None:
            unsampled.add(op_name if op_name in _UNSAMPLED else f"{op_name}:{place}")
        hashed.extend([(op_name, place)] if found else [])
    assert sorted(unsampled) == sorted(_UNSAMPLED)
    assert hashed == sorted(_HASHED_ON_PURPOSE)


def test_a_receipt_keeps_no_hash_of_a_high_row() -> None:
    """Fails when a write's audit receipt keeps the hash of a `high` row, by its column or
    its tag, or loses the hash of another."""
    full = sha256_value(_SECRET.format(pin="4471"))
    assert receipt_hash({"content_sha256": full, "sensitivity": "high", "tags": []}) == {}
    assert receipt_hash({"content_sha256": full, "tags": ["sensitivity:high"]}) == {}
    plain = {"content_sha256": full, "sensitivity": "medium", "tags": ["x"]}
    assert receipt_hash(plain) == {"content_sha256": full}


async def _update_receipt(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]) -> Any:
    """The subject of the audit row `memory.update` records for the revision `row`."""
    emitted: list[Any] = []

    async def emit(**kw: Any) -> None:
        emitted.append(kw["subject"])

    async def announce(events: Any) -> bool:
        return False

    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(webhooks, "announce", announce)
    await update._record_revision(row, op="memory.update", conflict_result=None, duplicate_of_id="")
    (subject,) = emitted
    return subject


async def _bulk_receipt(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]) -> Any:
    """The subject of the audit row `memory.bulk_set` records for a batch of `row`."""
    emitted: list[Any] = []

    async def emit(**kw: Any) -> None:
        emitted.append(kw["subject"])

    monkeypatch.setattr(audit, "emit", emit)
    await bulk_set._audit_bulk_write(SimpleNamespace(**_SCOPE), [row], BulkVerdictPlan())
    (subject,) = emitted
    return subject


async def _revision_receipt(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]) -> Any:
    """The subject of the `memory.revision` audit row a Postgres commit writes for `row`."""
    return json.loads(pg_publish.audit_row_for(row, request_id="r", writer="w")["subject"])


@pytest.mark.parametrize(
    ("receipt", "hashes_of"),
    [
        (_update_receipt, lambda subject: subject.get("content_sha256")),
        (_bulk_receipt, lambda subject: subject["content_sha256"][0] or None),
        (_revision_receipt, lambda subject: subject.get("content_sha256")),
    ],
    ids=["memory.update", "memory.bulk_set", "memory.revision"],
)
async def test_each_write_receipt_keeps_no_hash_of_a_high_row(
    monkeypatch: pytest.MonkeyPatch,
    receipt: Callable[[pytest.MonkeyPatch, dict[str, Any]], Any],
    hashes_of: Callable[[Any], str | None],
) -> None:
    """Fails when the audit receipt a revision, a batch or a Postgres commit writes keeps
    the hash of a `high` row, or loses the hash of another: each builds its subject with
    `receipt_hash`, which a builder that read `row["content_sha256"]` would bypass."""
    full = sha256_value(_SECRET.format(pin="4471"))
    row = {
        **_SCOPE,
        "memory_key": "door",
        "memory_id": "m1",
        "version": 1,
        "content_sha256": full,
        "tags": [],
        "source_class": "asserted",
    }
    high = await receipt(monkeypatch, {**row, "sensitivity": "high"})
    assert hashes_of(high) is None and full not in json.dumps(high, default=str)
    assert hashes_of(await receipt(monkeypatch, {**row, "sensitivity": "medium"})) == full


@pytest.mark.parametrize(
    ("op_name", "body"),
    [
        ("memory.set", {**_SCOPE, "agent": "a", "memory_key": "door", "value": "{secret}"}),
        ("knowledge.add", {**_SCOPE, "source_uri": "notes/door.md", "content": "{secret}"}),
    ],
)
def test_the_gate_judges_a_call_by_the_map_its_row_stores(
    stored: Stored, op_name: str, body: dict[str, Any]
) -> None:
    """Fails when the context a rule's leaves read (`$args`) holds the withheld text or
    differs with it, or holds another digest than the row of the same call."""
    op = OPERATIONS_BY_NAME[op_name]

    def sent(pin: str) -> dict[str, Any]:
        secret = _SECRET.format(pin=pin)
        return {k: secret if v == "{secret}" else v for k, v in body.items()}

    judged = [policy_gate.context_for(op, _IDENTITY, sent(pin)).args for pin in ("4471", "9052")]
    assert judged[0] == judged[1] and WITHHELD_KEY in judged[0]
    assert not {"value", "content"} & judged[0].keys()
    row = stored(op_name, sent("4471"))
    assert judged[0]["_sha256"] == row["_sha256"]


def test_the_row_of_a_dry_run_holds_nothing_of_the_withheld_text(stored: Stored) -> None:
    """Fails when the row of a `policy.check` call that judges a `memory.set` of a high
    value differs with the value or holds a digest of it."""

    def body(pin: str) -> dict[str, Any]:
        judged = {"memory_key": "door", "value": _SECRET.format(pin=pin)}
        return {**_SCOPE, "operation": "memory.set", "args": judged}

    row = stored("policy.check", body("4471"))
    assert row == stored("policy.check", body("9052")) and "_sha256" in row
    assert _confirmed(row, body) == []


async def test_a_dry_run_compares_the_digest_the_gate_compares(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `policy.check` binds a leaf that compares `_sha256` to a digest that
    changes with a high value of the call it is sent, or to another digest than the row
    of that call stores."""
    bound: list[Any] = []

    class _Trace:
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            bound.append((params or {}).get("p_av0"))
            return [{"protected_history": 0, "n": 0}]

    async def flush_now() -> None:
        return None

    monkeypatch.setattr(ch_core, "get_client", lambda: _Trace())
    monkeypatch.setattr(events, "get_emitter", lambda: SimpleNamespace(flush_now=flush_now))
    monkeypatch.setattr(settings, "policy_mode", "enforce")
    rule = {
        "policy_id": "once",
        "effect": "forbid",
        "actions": ["memory.set"],
        "condition": {
            "op": "formerly",
            "within": "1h",
            "operation": ["memory.set"],
            "args_equal": {"_sha256": "$args._sha256"},
        },
    }
    rest = {**_SCOPE, "agent": "a", "memory_key": "door"}
    for pin in ("4471", "9052"):
        await history_policy_ops.handle_policy_check(
            PolicyCheckInput(
                org="acme",
                namespace="team",
                operation="memory.set",
                args={**rest, "value": _SECRET.format(pin=pin)},
                rules=[rule],
            )
        )
    assert len(bound) == 2 and bound[0] == bound[1]
    assert bound[0] == project_args(rest, OPERATIONS_BY_NAME["memory.set"].input_model)["_sha256"]


async def test_the_ledger_row_of_a_high_memory_write_reads_back_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the row a `memory.set` of a high value writes to `loom.agent_events`,
    read back from the insert, differs from the row the call should write in any column,
    or holds anything of the value."""
    ch = RecordingCH().install(monkeypatch, "server.observability.events")
    emitter = EventEmitter()
    monkeypatch.setattr(ledger, "get_emitter", lambda: emitter)
    value = _SECRET.format(pin="4471")
    full = sha256_value(value)
    answer = {"memory_id": "m1", "content_sha256": full}
    before = datetime.now(UTC)
    ledger.emit_agent_event(
        op_name="memory.set",
        identity=_IDENTITY,
        request_id="req-1",
        latency_ms=12,
        success=True,
        error_code="",
        raw_args={**_SCOPE, "agent": "a", "memory_key": "door", "value": value},
        result=answer,
        memory_key="door",
        transport="http",
        slo_class="interactive",
        budget_ms=500,
    )
    await emitter.flush_now()
    (row,) = ch.inserted("agent_events")
    assert before <= row["ts"] <= datetime.now(UTC)
    assert row == {
        **stamps(),
        "ts": row["ts"],
        **_IDENTITY,
        "run_id": "",
        "operation": "memory.set",
        "request_id": "req-1",
        "trace_id": "",
        "latency_ms": 12,
        "input_tokens": 0,
        "output_tokens": 0,
        "embedding_tokens": 0,
        "upstream_cost_usd": 0.0,
        "bytes_written": 0,
        "success": True,
        "error_code": "",
        "memory_key": "door",
        "impersonated_by": "",
        "subject": "",
        "kind": "request",
        "args": {
            "_sha256": _outsider_digest({"memory_key": "door"}),
            WITHHELD_KEY: f"value={len(value)}",
            "memory_key": "door",
            "out_memory_id": "m1",
            "consumer_source": "class",
        },
        "model": "",
        "llm_calls": 0,
        "transport": "http",
        "slo_class": "interactive",
        "status_class": "ok",
        "budget_ms": 500,
        "mirror_marked": 0,
        # The estimated tokens of the answer: a count, nothing of the value.
        "response_tokens": estimate_value(answer),
        "prompt_id": "",
        "tool_call_id": "",
        "bot": "",
        "audience": "",
        "unpriced_calls": 0,
        "cost_by_model": [],
        # No token, no `consumer` argument: the class of no subject, and no traffic class.
        "consumer": "anonymous",
        "traffic_class": "",
    }
    assert "4471" not in json.dumps(row, default=str) and full not in json.dumps(row, default=str)
