"""The outbound screen: the detectors and the term matcher (`server.knowledge.domain.screen`),
the term list's rules and revision, the screen's withholding paths
(`server.knowledge.app.outbound_screen`), what the ledger, the logs and Health keep of a
screen, and the row builder of `loom.content_screen_terms`, held to the table's columns."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import string
import threading
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any, get_args

import pytest
from loom.cli_screen_terms import screen_term_id, screen_term_problem
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from server.core import request_work
from server.knowledge.api.models_content_screen import ContentScreenInput
from server.knowledge.app import outbound_screen
from server.knowledge.domain.screen import (
    DETECTOR_ID_PREFIX,
    NO_TERMS,
    TERM_MAX_CHARS,
    build_terms,
    screen_outbound,
    term_id,
    term_problem,
    term_revision,
)
from server.knowledge.store import screen_terms as store
from server.llm.customer import ModelCallsDisabled
from server.observability import event_args, genai
from server.observability.problems import HealthState, collect_problems
from server.settings import settings
from tests.unit.schema_ddl import column_names
from tests.unit.switch_state import switch_off, switch_stale


def _terms(*entries: tuple[str, str], detectors: dict[str, str] | None = None) -> Any:
    rows: list[dict[str, Any]] = [
        {"term_id": term_id(t), "term": t, "action": a} for t, a in entries
    ]
    rows += [
        {"term_id": DETECTOR_ID_PREFIX + k, "term": "", "action": a}
        for k, a in (detectors or {}).items()
    ]
    return build_terms(rows)


def _found(text: str, terms: Any = NO_TERMS) -> list[tuple[str, str]]:
    out = screen_outbound(text, terms)
    return [(text[s:e], k) for s, e, k in out.spans]


# ---- detectors ----


def test_an_email_is_found_where_it_is() -> None:
    assert _found("Write to ada@example.com today.") == [("ada@example.com", "email")]


@pytest.mark.parametrize(
    "phone", ["555-123-4567", "(555) 123-4567", "+1 555 123 4567", "5551234567"]
)
def test_a_phone_number_is_found_in_each_form(phone: str) -> None:
    assert _found(f"Call {phone} now.") == [(phone, "phone")]


def test_a_card_number_is_found_only_when_its_check_digit_holds() -> None:
    assert _found("Card 4111 1111 1111 1111 on file.") == [("4111 1111 1111 1111", "card")]
    assert _found("Card 4111 1111 1111 1112 on file.") == []


def test_a_detector_redacts_by_default_and_blocks_when_set() -> None:
    out = screen_outbound("Mail ada@example.com.", NO_TERMS)
    assert out.verdict == "redact" and out.redacted == "Mail [removed: email]."
    blocked = screen_outbound("Mail ada@example.com.", _terms(detectors={"email": "block"}))
    assert blocked.verdict == "block" and blocked.redacted == ""


def test_a_text_with_nothing_passes_as_it_is() -> None:
    out = screen_outbound("Nothing to see here.", _terms(("Falcon", "block")))
    assert (out.verdict, out.spans, out.redacted) == ("pass", (), "Nothing to see here.")


# ---- terms ----


def test_a_term_matches_in_any_case_and_whole_words_only() -> None:
    terms = _terms(("secret", "redact"))
    assert _found("A SECRET plan.", terms) == [("SECRET", "term")]
    assert _found("The secretary and the topsecret.", terms) == []


def test_a_term_of_several_words_with_punctuation_matches() -> None:
    terms = _terms(("Q3 plan, final", "redact"))
    out = screen_outbound("See the q3 PLAN, final draft.", terms)
    assert out.redacted == "See the [removed: term] draft."


def test_the_longest_term_at_a_word_wins() -> None:
    terms = _terms(("Project", "redact"), ("Project Falcon", "block"))
    assert _found("The Project Falcon brief.", terms) == [("Project Falcon", "term")]
    assert screen_outbound("The Project Falcon brief.", terms).verdict == "block"
    assert screen_outbound("The Project brief.", terms).verdict == "redact"


def test_a_shorter_term_that_blocks_at_a_word_blocks_the_longer_match() -> None:
    terms = _terms(("Falcon", "block"), ("Falcon project", "redact"))
    out = screen_outbound("The Falcon project brief.", terms)
    assert out.verdict == "block"
    assert [(s, e, k) for s, e, k in out.spans] == [(4, 18, "term")]


def test_overlapping_spans_join_and_block_wins() -> None:
    terms = _terms(("ada", "block"))
    out = screen_outbound("Mail ada@example.com.", terms)
    assert out.verdict == "block"
    assert [(s, e) for s, e, _ in out.spans] == [(5, 20)]


def test_a_redacted_answer_names_no_term() -> None:
    out = screen_outbound("Ship acme roadmap now.", _terms(("acme roadmap", "redact")))
    assert out.redacted == "Ship [removed: term] now."
    assert "acme" not in str(out.spans)


@pytest.mark.parametrize(
    ("term", "problem"),
    [
        ("", "the term is empty"),
        ("   ", "the term is empty"),
        ("x" * (TERM_MAX_CHARS + 1), f"the term is longer than {TERM_MAX_CHARS} characters"),
        ("a\tb", "the term holds a control character"),
        ("a\x00b", "the term holds a control character"),
        ("#tag", "the term must start and end with a letter, a digit or an underscore"),
        ("end.", "the term must start and end with a letter, a digit or an underscore"),
        ("Project Falcon", ""),
        ("  padded  ", ""),
        ("x" * TERM_MAX_CHARS, ""),
        ("_under_", ""),
        ("Zürich", ""),
    ],
)
def test_a_term_is_refused_for_its_problem_and_the_cli_agrees(term: str, problem: str) -> None:
    assert term_problem(term) == problem
    assert screen_term_problem(term) == problem


def test_a_term_id_ignores_case_and_padding_and_the_cli_computes_it_too() -> None:
    assert (
        term_id(" Project Falcon ") == term_id("project falcon") == screen_term_id("PROJECT FALCON")
    )
    assert len(term_id("x")) == 24


def test_the_revision_holds_under_row_order_and_names_the_detectors() -> None:
    rows = [
        {"term_id": term_id("a"), "term": "a", "action": "redact"},
        {"term_id": term_id("b"), "term": "b", "action": "block"},
        {"term_id": "detector:phone", "term": "", "action": "block"},
    ]
    assert build_terms(rows).revision == build_terms(rows[::-1]).revision
    assert build_terms(rows).revision != build_terms(rows[:2]).revision
    assert build_terms(rows).detectors["phone"] == "block"
    # The revision alone, as a set answers it without indexing the list.
    pairs = [(term_id("b"), "block"), (term_id("a"), "redact")]
    detectors = {"email": "redact", "phone": "block", "card": "redact"}
    assert term_revision(pairs, detectors) == build_terms(rows).revision


def test_an_unknown_action_reads_as_block() -> None:
    terms = build_terms([{"term_id": term_id("a"), "term": "a", "action": "quarantine"}])
    assert terms.terms[0].action == "block"


def test_a_long_text_under_many_terms_screens_in_linear_time() -> None:
    """A guard against a quadratic matcher: 200,000 characters under 10,000 terms. The
    bound is loose for a loaded runner; a matcher that reads every term at every word
    takes minutes."""
    rnd = random.Random(7)
    words = ["".join(rnd.choices(string.ascii_lowercase, k=8)) for _ in range(20_000)]
    terms = _terms(*((f"{w} {words[i + 1]}", "redact") for i, w in enumerate(words[:10_000])))
    text = " ".join(rnd.choice(words) for _ in range(23_000))[:200_000]
    began = time.perf_counter()
    screen_outbound(text, terms)
    assert time.perf_counter() - began < 2.0


def test_a_text_repeating_the_first_word_of_every_term_screens_in_linear_time() -> None:
    """10,000 terms share their first word and the text repeats it: a word costs one
    bisect into the sorted terms per word read, never a look at each term."""
    rnd = random.Random(7)
    names = (
        "".join(rnd.choices(string.ascii_lowercase, k=rnd.randint(3, 40))) for _ in range(10_000)
    )
    terms = _terms(*((f"Project {n}{i}", "redact") for i, n in enumerate(names)))
    text = ("project " * 25_000)[:200_000]
    began = time.perf_counter()
    assert screen_outbound(text, terms).verdict == "pass"
    assert time.perf_counter() - began < 2.0


def test_a_text_repeating_a_first_word_with_terms_of_every_length_screens_in_linear_time() -> None:
    """Terms of every length up to `TERM_MAX_CHARS` share their first word and the text
    repeats it: a word is read on only while a term starts with what was read."""
    terms = _terms(*((f"a {'x' * n}", "redact") for n in range(1, TERM_MAX_CHARS - 1)))
    text = ("a " * 100_000)[:200_000]
    began = time.perf_counter()
    assert screen_outbound(text, terms).verdict == "pass"
    assert time.perf_counter() - began < 2.0


def _nested() -> tuple[Any, str]:
    """Terms each a longer run of one word, and a text of that word: every word of the text
    is read through the longest term."""
    terms = _terms(*((" ".join(["a"] * n) + " b", "redact") for n in range(1, 127)))
    return terms, ("a " * 100_000)[:200_000]


def test_a_screen_past_its_deadline_stops() -> None:
    terms, text = _nested()
    began = time.perf_counter()
    with pytest.raises(TimeoutError):
        screen_outbound(text, terms, deadline=time.monotonic() + 0.05)
    assert time.perf_counter() - began < 1.0


def test_a_term_matches_text_of_its_own_length_only() -> None:
    terms = _terms(("Straße", "redact"))
    assert _found("Die STRASSE und die Straße.", terms) == [("Straße", "term")]


# ---- the screen ----


@pytest.fixture(autouse=True)
def _fresh_screen() -> Iterator[None]:
    outbound_screen.reset_for_tests()
    yield
    outbound_screen.reset_for_tests()


def _stored(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> None:
    async def probe(org: str) -> tuple[int, int]:
        return (1, len(rows))

    async def load(org: str, cap: int) -> list[dict[str, Any]]:
        return rows[:cap]

    monkeypatch.setattr(store, "probe", probe)
    monkeypatch.setattr(store, "load", load)


@dataclass
class _Reply:
    text: str


class _Classifier:
    def __init__(self, reply: str = '{"block": false}', delay: float = 0.0) -> None:
        self.reply, self.delay, self.calls = reply, delay, 0

    async def complete(self, **_: Any) -> _Reply:
        self.calls += 1
        await asyncio.sleep(self.delay)
        return _Reply(self.reply)


def _classify(monkeypatch: pytest.MonkeyPatch, classifier: _Classifier) -> None:
    monkeypatch.setattr(settings, "outbound_screen_classifier_model", "judge-1")
    monkeypatch.setattr(outbound_screen, "get_llm_client_without_fallback", lambda _m: classifier)


ROWS = [{"term_id": term_id("Project Falcon"), "term": "Project Falcon", "action": "redact"}]


async def test_a_screen_masks_each_part_and_reports_the_spans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stored(monkeypatch, ROWS)
    out = await outbound_screen.screen("acme", ["Project Falcon ships.", "Ask ada@example.com."])
    assert out.verdict == "redact"
    assert out.parts == ("[removed: term] ships.", "Ask [removed: email].")
    assert [(p, k) for p, _, _, k in out.spans] == [(0, "term"), (1, "email")]
    assert out.revision == build_terms(ROWS).revision


async def test_an_address_is_read_by_the_terms_and_the_email_detector_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stored(monkeypatch, ROWS)
    page = "https://wiki.example.com/pages/2345678901/Deploys"
    out = await outbound_screen.screen(
        "acme",
        [f"See {page}."],
        [page, "https://wiki.example.com/people/ada@example.com", "handbook/Project Falcon.md"],
    )
    assert out.parts == (
        "See https://wiki.example.com/pages/[removed: phone]/Deploys.",
        page,
        "https://wiki.example.com/people/[removed: email]",
        "handbook/[removed: term].md",
    )
    assert [(p, k) for p, _, _, k in out.spans] == [(0, "phone"), (2, "email"), (3, "term")]


async def test_a_number_is_read_by_the_terms_and_the_card_detector_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stored(monkeypatch, [*ROWS, {"term_id": term_id("2048"), "term": "2048", "action": "redact"}])
    # A timestamp in seconds and one in milliseconds, a byte count, a card number, a term.
    numbers = ["1767225600", "1767225600123", "54975581388", "4111111111111111", "2048"]
    out = await outbound_screen.screen("acme", ["Call 415-555-0123 today."], (), numbers)
    assert out.parts == (
        "Call [removed: phone] today.",
        *numbers[:3],
        "[removed: card]",
        "[removed: term]",
    )
    assert [(p, k) for p, _, _, k in out.spans] == [(0, "phone"), (4, "card"), (5, "term")]


async def test_a_store_that_cannot_be_read_withholds(monkeypatch: pytest.MonkeyPatch) -> None:
    async def probe(org: str) -> tuple[int, int]:
        raise ConnectionError("down")

    monkeypatch.setattr(store, "probe", probe)
    out = await outbound_screen.screen("acme", ["text"])
    assert (out.verdict, out.reason, out.parts) == ("unavailable", "load", ())
    assert outbound_screen.recent_unavailable() == "load"


async def test_a_list_past_the_limit_withholds(monkeypatch: pytest.MonkeyPatch) -> None:
    _stored(monkeypatch, ROWS + [{"term_id": term_id("b"), "term": "b", "action": "redact"}])
    monkeypatch.setattr(settings, "outbound_screen_terms_max", 1)
    out = await outbound_screen.screen("acme", ["text"])
    assert (out.verdict, out.reason) == ("unavailable", "over_limit")


async def test_a_text_past_the_limit_is_not_screened_in_part(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stored(monkeypatch, ROWS)
    monkeypatch.setattr(settings, "outbound_screen_max_chars", 1000)
    out = await outbound_screen.screen("acme", ["x" * 600, "y" * 600])
    assert (out.verdict, out.reason) == ("unavailable", "too_long")
    # An answer's addresses count with its texts.
    out = await outbound_screen.screen("acme", ["x" * 600], ["y" * 600])
    assert (out.verdict, out.reason) == ("unavailable", "too_long")
    # A limit set below what answers reach withholds them all, so Health names it.
    assert outbound_screen.recent_unavailable() == "too_long"


async def test_a_stalled_classifier_withholds_at_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stored(monkeypatch, ROWS)
    _classify(monkeypatch, _Classifier(delay=10))
    monkeypatch.setattr(settings, "outbound_screen_timeout_ms", 100)
    began = time.perf_counter()
    out = await outbound_screen.screen("acme", ["text"])
    assert (out.verdict, out.reason) == ("unavailable", "timeout")
    assert time.perf_counter() - began < 5


async def test_a_matcher_that_outlasts_the_timeout_withholds_and_stops_in_its_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    terms, text = _nested()
    monkeypatch.setattr(outbound_screen, "terms_for", lambda _org: _ready(terms))
    monkeypatch.setattr(settings, "outbound_screen_timeout_ms", 100)
    stopped = threading.Event()

    def watched(*args: Any, **kwargs: Any) -> Any:
        try:
            return screen_outbound(*args, **kwargs)
        except TimeoutError:
            stopped.set()
            raise

    monkeypatch.setattr(outbound_screen, "screen_outbound", watched)
    out = await outbound_screen.screen("acme", [text])
    assert (out.verdict, out.reason) == ("unavailable", "timeout")
    assert await asyncio.to_thread(stopped.wait, 5)


async def _ready(terms: Any) -> Any:
    return terms


async def test_a_classifier_set_with_no_server_llm_withholds_and_calls_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stored(monkeypatch, ROWS)
    classifier = _Classifier()
    _classify(monkeypatch, classifier)
    monkeypatch.setattr(settings, "llm_provider", "none")
    out = await outbound_screen.screen("acme", ["Plain text."])
    assert (out.verdict, out.reason, out.parts) == ("unavailable", "llm_disabled", ())
    assert classifier.calls == 0
    assert outbound_screen.recent_unavailable() == "llm_disabled"


async def test_a_classifier_reply_that_is_no_clear_verdict_withholds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stored(monkeypatch, ROWS)
    _classify(monkeypatch, _Classifier('{"block": "yes"}'))
    out = await outbound_screen.screen("acme", ["text"])
    assert (out.verdict, out.reason) == ("unavailable", "classifier")


@pytest.mark.parametrize("text", ["Plain text.", "Project Falcon ships."])
async def test_an_org_with_model_calls_off_is_refused_as_every_call_for_it_is(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    """Whatever the text holds, a term that blocks included: one answer for the org."""
    _stored(monkeypatch, [{**ROWS[0], "action": "block"}])
    classifier = _Classifier()
    _classify(monkeypatch, classifier)
    switch_off("acme")
    with pytest.raises(ModelCallsDisabled):
        await outbound_screen.screen("acme", [text])
    assert classifier.calls == 0
    # The org's own switch, not a screen that could not run: Health names nothing.
    assert outbound_screen.recent_unavailable() == ""


async def test_a_switch_too_old_to_trust_withholds(monkeypatch: pytest.MonkeyPatch) -> None:
    _stored(monkeypatch, ROWS)
    _classify(monkeypatch, _Classifier())
    switch_stale()
    out = await outbound_screen.screen("acme", ["text"])
    assert (out.verdict, out.reason) == ("unavailable", "classifier")


async def test_the_classifier_can_block_and_never_passes_a_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stored(monkeypatch, [{**ROWS[0], "action": "block"}])
    allows = _Classifier('{"block": false}')
    _classify(monkeypatch, allows)
    blocked = await outbound_screen.screen("acme", ["Project Falcon ships."])
    assert blocked.verdict == "block" and allows.calls == 0
    _classify(monkeypatch, _Classifier('{"block": true}'))
    out = await outbound_screen.screen("acme", ["Plain text."])
    assert out.verdict == "block" and [k for *_, k in out.spans] == ["classifier"]


class _TracedClassifier(_Classifier):
    """A classifier whose call opens its spans and records its text as a provider's does,
    and keeps the prompt and the text it was sent."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: dict[str, str] = {}

    async def complete(self, **kwargs: Any) -> _Reply:
        self.sent = {"system": kwargs["system"], "user": kwargs["user"]}
        with genai.provider_call(provider="fake", model="judge-1") as call:
            reply = await call.send(super().complete(**kwargs))
            call.record_content(system=kwargs["system"], user=kwargs["user"], output=reply.text)
        return reply


def _carried(spans: list[dict[str, Any]], texts: Iterable[str]) -> set[tuple[str, str]]:
    """Each (attribute, text) where an attribute of `spans`, whatever its name, holds one of
    `texts`, as written or JSON-quoted, as an attribute holding JSON writes it."""
    found: set[tuple[str, str]] = set()
    for attributes in spans:
        for name, value in attributes.items():
            said = "\n".join(map(str, value if isinstance(value, list | tuple) else [value]))
            found |= {(name, t) for t in texts if t in said or json.dumps(t)[1:-1] in said}
    return found


async def test_the_classifier_call_records_no_text_on_its_span(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", lambda name, *_a, **_k: provider.get_tracer(name))
    monkeypatch.setattr(settings, "langfuse_capture_io_level", "all")
    monkeypatch.setattr(settings, "langfuse_generation_io_max_chars", 2000)
    _stored(monkeypatch, ROWS)
    classifier = _TracedClassifier()
    _classify(monkeypatch, classifier)
    screened = "Project Falcon ships to ada@example.com."
    out = await outbound_screen.screen("acme", [screened])
    assert out.verdict == "redact" and classifier.calls == 1
    prompt, sent = classifier.sent["system"], classifier.sent["user"]
    # The call's span and its one request's span, which holds the text when any does.
    spans = [dict(span.attributes or {}) for span in exporter.get_finished_spans()]
    assert len(spans) == 2
    assert {a["loom.llm.stage"] for a in spans} == {"outbound_screen_classify"}
    assert not any("langfuse.observation.input" in a for a in spans)
    assert not any("langfuse.observation.output" in a for a in spans)
    # No attribute of either span, whatever its name, holds the whole text screened, its
    # term or its address, the text the classifier was sent, its prompt or its reply.
    texts = (screened, "Project Falcon", "ada@example.com", sent, prompt, classifier.reply)
    assert _carried(spans, texts) == set()
    # The capture level allows text: the same call outside the screen records it, where
    # the scan finds each text it was sent and its reply.
    exporter.clear()
    await classifier.complete(system=prompt, user=sent)
    spans = [dict(span.attributes or {}) for span in exporter.get_finished_spans()]
    assert any("langfuse.observation.input" in a for a in spans)
    said = (prompt, sent, classifier.reply)
    assert {t for _, t in _carried(spans, said)} == set(said)


async def test_a_set_through_another_replica_applies_to_the_next_screen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = list(ROWS)
    stamp = [1]

    async def probe(org: str) -> tuple[int, int]:
        return (stamp[0], len(rows))

    async def load(org: str, cap: int) -> list[dict[str, Any]]:
        return list(rows)

    monkeypatch.setattr(store, "probe", probe)
    monkeypatch.setattr(store, "load", load)
    assert (await outbound_screen.screen("acme", ["Project Falcon"])).verdict == "redact"
    rows[0] = {**ROWS[0], "action": "block"}
    stamp[0] = 2
    assert (await outbound_screen.screen("acme", ["Project Falcon"])).verdict == "block"


async def test_screens_of_a_changed_list_share_one_read(monkeypatch: pytest.MonkeyPatch) -> None:
    loads = 0

    async def probe(org: str) -> tuple[int, int]:
        return (1, len(ROWS))

    async def load(org: str, cap: int) -> list[dict[str, Any]]:
        nonlocal loads
        loads += 1
        await asyncio.sleep(0.01)
        return list(ROWS)

    monkeypatch.setattr(store, "probe", probe)
    monkeypatch.setattr(store, "load", load)
    held = await asyncio.gather(*(outbound_screen.current_terms("acme") for _ in range(5)))
    assert loads == 1 and all(h is held[0] for h in held)


async def test_a_read_that_outlasts_its_screens_is_kept_for_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loads, release = 0, asyncio.Event()

    async def probe(org: str) -> tuple[int, int]:
        return (1, len(ROWS))

    async def load(org: str, cap: int) -> list[dict[str, Any]]:
        nonlocal loads
        loads += 1
        await release.wait()
        return list(ROWS)

    monkeypatch.setattr(store, "probe", probe)
    monkeypatch.setattr(store, "load", load)
    monkeypatch.setattr(settings, "outbound_screen_timeout_ms", 100)
    for _ in range(2):
        out = await outbound_screen.screen("acme", ["Project Falcon ships."])
        assert (out.verdict, out.reason) == ("unavailable", "timeout")
    release.set()
    (read,) = outbound_screen._reading.values()
    await read
    out = await outbound_screen.screen("acme", ["Project Falcon ships."])
    assert out.parts == ("[removed: term] ships.",) and loads == 1


async def test_a_screen_that_finds_a_read_under_another_stamp_reads_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows, stamp = list(ROWS), [1]
    started, release = asyncio.Event(), asyncio.Event()

    async def probe(org: str) -> tuple[int, int]:
        return (stamp[0], len(rows))

    async def load(org: str, cap: int) -> list[dict[str, Any]]:
        read = list(rows)
        started.set()
        await release.wait()
        return read

    monkeypatch.setattr(store, "probe", probe)
    monkeypatch.setattr(store, "load", load)
    before = asyncio.create_task(outbound_screen.current_terms("acme"))
    await started.wait()
    rows[0], stamp[0] = {**ROWS[0], "action": "block"}, 2
    after = asyncio.create_task(outbound_screen.current_terms("acme"))
    await asyncio.sleep(0)
    release.set()
    assert [t.action for t in (await before).terms] == ["redact"]
    assert [t.action for t in (await after).terms] == ["block"]


async def test_a_screen_that_finds_a_newer_read_takes_its_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A screen whose probe came before the write a read under way is under waits for
    that read and takes its list, which stays kept under the newer stamp."""
    stamp, loads = [2], 0
    started, release = asyncio.Event(), asyncio.Event()

    async def probe(org: str) -> tuple[int, int]:
        return (stamp[0], len(ROWS))

    async def load(org: str, cap: int) -> list[dict[str, Any]]:
        nonlocal loads
        loads += 1
        started.set()
        await release.wait()
        return list(ROWS)

    monkeypatch.setattr(store, "probe", probe)
    monkeypatch.setattr(store, "load", load)
    newer = asyncio.create_task(outbound_screen.current_terms("acme"))
    await started.wait()
    stamp[0] = 1
    older = asyncio.create_task(outbound_screen.current_terms("acme"))
    await asyncio.sleep(0)
    release.set()
    assert await older is await newer
    stamp[0] = 2
    await outbound_screen.current_terms("acme")
    assert loads == 1


async def test_the_kept_lists_are_bounded_by_their_terms(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outbound_screen, "_TERMS_KEPT_MAX", 20)
    sizes = {"big": 15, "small": 1, "other": 10}

    async def probe(org: str) -> tuple[int, int]:
        return (1, sizes[org])

    async def load(org: str, cap: int) -> list[dict[str, Any]]:
        return [
            {"term_id": f"{org}{i}", "term": f"t{i}", "action": "redact"} for i in range(sizes[org])
        ]

    monkeypatch.setattr(store, "probe", probe)
    monkeypatch.setattr(store, "load", load)
    for org in sizes:
        await outbound_screen.current_terms(org)
    assert list(outbound_screen._terms) == ["small", "other"]


# ---- what is kept of a screen ----


async def test_the_ledger_keeps_the_verdict_and_never_the_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stored(monkeypatch, ROWS)
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        await outbound_screen.screen("acme", ["Project Falcon and ada@example.com"])
    columns = event_args.request_work_columns(bag)
    assert columns["out_screen_verdict"] == "redact"
    assert columns["out_screen_spans"] == "term:1,email:1"
    assert columns["out_screen_revision"] == build_terms(ROWS).revision
    body = {"org": "acme", "namespace": "team", "text": "Project Falcon", "destination": "everyone"}
    args = event_args.project_args(body, ContentScreenInput)
    assert "text" not in args and "Project Falcon" not in str(args)


async def test_no_log_line_holds_the_screened_text(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    _stored(monkeypatch, ROWS)
    _classify(monkeypatch, _Classifier("not json"))
    await outbound_screen.screen("acme", ["Project Falcon at ada@example.com"])

    async def probe(org: str) -> tuple[int, int]:
        raise RuntimeError("Project Falcon at ada@example.com")

    monkeypatch.setattr(store, "probe", probe)
    await outbound_screen.screen("acme", ["Project Falcon at ada@example.com"])
    logged = caplog.text + "".join(str(r.__dict__) for r in caplog.records)
    assert "Project Falcon" not in logged and "ada@example.com" not in logged
    # Each unavailable line names the type of the error behind it.
    errors = [getattr(r, "error", None) for r in caplog.records]
    assert errors == ["JSONDecodeError", "RuntimeError"]


def _screen_problems(reason: str) -> list[Any]:
    return [
        p
        for p in collect_problems(settings, HealthState(outbound_screen_unavailable=reason))
        if p.code == "outbound_screen_unavailable"
    ]


# What each reason's next step names: what clears it.
_FIX_NAMES = {
    "load": "ClickHouse",
    "over_limit": "outbound_screen_terms_max",
    "timeout": "outbound_screen_timeout_ms",
    "classifier": "outbound_screen_classifier_model",
    "llm_disabled": "LOOM_LLM_PROVIDER=none",
    "too_long": "outbound_screen_max_chars",
}


def test_health_shows_a_screen_that_could_not_run_with_what_clears_its_reason() -> None:
    assert set(get_args(outbound_screen.Reason)) - {""} == set(_FIX_NAMES)
    for reason, named in _FIX_NAMES.items():
        (found,) = _screen_problems(reason)
        assert reason in found.message and named in found.fix
    (found,) = _screen_problems("llm_disabled")
    assert "outbound_screen_classifier_model" in found.fix
    assert not _screen_problems("")


# ---- loom.content_screen_terms ----


def test_the_row_builder_fills_every_column_of_loom_content_screen_terms() -> None:
    row = store.term_row("acme", term_id("a"), "a", "block", "admin@example.com")
    assert list(row) == column_names("content_screen_terms")
    assert row["removed"] == 0 and row["version"] > 0
    tomb = store.term_row("acme", term_id("a"), "a", "block", "admin@example.com", removed=True)
    assert tomb["removed"] == 1 and tomb["version"] >= row["version"]
