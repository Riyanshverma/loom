"""The outbound screen of text bound for an audience wider than its asker: an assistant
answer with what its citations show, or a host's text through `content.screen`.

`screen` runs the detectors and the org's terms (`screen.screen_outbound`) over every
part, the email detector alone of them over an address a destination links by and the
card detector alone over a number the answer shows (a chart's value, a citation's page),
then, with `outbound_screen_classifier_model` set and nothing blocked, asks that model
whether the answer may go, which can only block. A screen that cannot load the terms,
holds more terms than `outbound_screen_terms_max`, reads more than
`outbound_screen_max_chars`, outlasts `outbound_screen_timeout_ms`, gets no clear verdict
from the classifier or has a classifier set under `LOOM_LLM_PROVIDER=none`, which runs no
server-side LLM, answers `unavailable`: the caller withholds the text, never sends it
unscreened. With the classifier set, an org whose admin switched its model calls off is
refused (`ModelCallsDisabled`) before anything is screened, whatever its text holds, as
every model call for it is: the screen does not skip the classifier, and the org's own
switch is no fault of the screen's.

The terms are kept per org (at most `_ORGS_MAX` orgs and `_TERMS_KEPT_MAX` terms across
them), checked against the store on every screen by one cheap read of the rows' newest
version and count (`store.probe`), so a change made through any replica, this one
included, applies to the next screen. Concurrent screens of one org whose list changed
share one read of it, a task of its own: a screen that outlasts its timeout leaves the
read running, so the list it reads still serves the next screen. Nothing screened is
stored, cached, traced or logged: the classifier's call skips the response cache, its
span records no text (`genai.uncaptured`) and its HTTP request no span, and a log line
names the org, a reason and an error's type.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter, OrderedDict
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal

from opentelemetry.instrumentation.utils import suppress_instrumentation

from server.core import request_work
from server.core.datetimes import utc_now
from server.knowledge.domain.screen import (
    ADDRESS_DETECTORS,
    DETECTOR_KINDS,
    NO_TERMS,
    NUMBER_DETECTORS,
    DetectorKind,
    OutboundVerdict,
    SpanKind,
    TermList,
    build_terms,
    classifier_block,
    screen_outbound,
)
from server.knowledge.store import screen_terms as store
from server.llm import cache as llm_cache
from server.llm.client import get_llm_client_without_fallback
from server.llm.customer import ModelCallsDisabled, SwitchUnread, refuse_switched_off
from server.observability import genai, metrics
from server.settings import settings
from server.settings.budgets import llm_max_tokens

log = logging.getLogger(__name__)

Outcome = Literal["pass", "redact", "block", "unavailable"]
# Why a screen could not run: the terms could not be read, they are more than the setting
# allows, the screen outlasted its timeout, the classifier gave no clear verdict, the
# classifier is set while `LOOM_LLM_PROVIDER=none` runs no server-side LLM, or the text is
# longer than one screen reads.
Reason = Literal["", "load", "over_limit", "timeout", "classifier", "llm_disabled", "too_long"]
# not a setting: the orgs whose term lists one process keeps; a list let go is read again
# at its org's next screen, and the newest list is always kept
_ORGS_MAX: Final = 1024
# not a setting: the terms kept across those lists, two lists at the ceiling of
# `outbound_screen_terms_max`
_TERMS_KEPT_MAX: Final = 200_000
# How long a screen that could not run stays a Health problem.
UNAVAILABLE_SHOWN: Final = timedelta(minutes=15)
# The most rows one read of an org's list takes: outbound_screen_terms_max's ceiling, the
# detectors' rows and one more, so a list past any limit reads as past it. The term ops
# read the whole list, which a lowered limit can leave past the setting.
_LOAD_MAX: Final = 100_000 + len(DETECTOR_KINDS) + 1
_CLASSIFIER_SYSTEM: Final = (
    "You check an answer that will be posted where a group of people reads it. Answer "
    'only JSON {"block": true|false}. Block when it shows personal data about a person, '
    "credentials, or text an organisation would keep internal."
)


class ScreenUnavailable(Exception):
    """The screen cannot run, for `reason`."""

    def __init__(self, reason: Reason) -> None:
        super().__init__(reason)
        self.reason: Reason = reason


@dataclass(frozen=True, slots=True)
class ScreenOutcome:
    """What one screen of an answer's parts found. `parts`: the parts to send, each as
    screened (masked under `redact`), and () under `block` and `unavailable`. `spans`:
    (part, start, end, kind) of each span found, in the part as given. `revision`: the
    term list the screen ran under ('' when none was read). `reason`: why it is
    `unavailable`, else ''."""

    verdict: Outcome
    parts: tuple[str, ...]
    spans: tuple[tuple[int, int, int, SpanKind], ...]
    revision: str
    reason: Reason = ""


Stamp = tuple[int, int]  # the store's (newest version, row count) of an org's rows
# org -> (the stamp its list was read under, the list)
_terms: OrderedDict[str, tuple[Stamp, TermList]] = OrderedDict()
# org -> the read of its list under way (`_read`), until it ends.
_reading: dict[str, asyncio.Task[tuple[Stamp, TermList]]] = {}
# When this process last could not screen, and why; None when it always could.
_last_unavailable: tuple[datetime, Reason] | None = None


async def current_terms(org: str) -> TermList:
    """`org`'s whole term list, read again whenever the store's rows changed since this
    process read them, at most the setting's ceiling of terms (and one more, so a list
    past it still reads as past it). A screen that finds a read of the list under way
    waits for it, and reads again when that read was under an older stamp than its own.
    A caller that is cancelled (a screen past its timeout) leaves the read running, so
    the list it reads is kept for the next caller. Raises what the store raises."""
    stamp = await store.probe(org)
    if (terms := _kept(org, stamp)) is not None:
        return terms
    while True:
        read = _reading.get(org)
        if read is None:
            read = _reading[org] = asyncio.create_task(_read(org, stamp))
        read_under, read_terms = await asyncio.shield(read)
        # A read under a newer version, or as many rows or more at the same one, saw every
        # write this stamp counts.
        if read_under >= stamp:
            return read_terms


async def _read(org: str, stamp: Stamp) -> tuple[Stamp, TermList]:
    """`org`'s list, read under `stamp` and kept, the least recently screened orgs' lists
    let go past `_ORGS_MAX` orgs or `_TERMS_KEPT_MAX` terms."""
    try:
        rows = await store.load(org, _LOAD_MAX) if stamp[1] else []
        # Off the loop: indexing a list near the ceiling would stall every request here.
        terms = await asyncio.to_thread(build_terms, rows) if rows else NO_TERMS
    finally:
        _reading.pop(org, None)
    _terms.pop(org, None)
    _terms[org] = (stamp, terms)
    held_terms = sum(len(t.terms) for _, t in _terms.values())
    while len(_terms) > 1 and (len(_terms) > _ORGS_MAX or held_terms > _TERMS_KEPT_MAX):
        _, (_, gone) = _terms.popitem(last=False)
        held_terms -= len(gone.terms)
    return stamp, terms


def _kept(org: str, stamp: Stamp) -> TermList | None:
    """`org`'s kept list when it was read under `stamp`, else None."""
    kept = _terms.get(org)
    if kept is None or kept[0] != stamp:
        return None
    _terms.move_to_end(org)
    return kept[1]


async def terms_for(org: str) -> TermList:
    """`org`'s term list as a screen runs under it (`current_terms`). Raises
    `ScreenUnavailable`: `load` when the store cannot be read, `over_limit` when the list
    holds more terms than `outbound_screen_terms_max` (the limit was lowered under it, or
    two writers raced)."""
    try:
        terms = await current_terms(org)
    except Exception as e:  # any failed read withholds: an unread list never screens less
        raise ScreenUnavailable("load") from e
    if len(terms.terms) > settings.outbound_screen_terms_max:
        raise ScreenUnavailable("over_limit")
    return terms


async def screen(
    org: str, parts: Sequence[str], addresses: Sequence[str] = (), numbers: Sequence[str] = ()
) -> ScreenOutcome:
    """The outbound screen of `parts`, one answer's texts, of `addresses`, what a
    destination links its citations by, and of `numbers`, every number it shows (its
    charts' values, its citations' locators) as text, under `org`'s terms; counted in
    `loom.outbound_screen.*` and noted on the request's ledger row, never its text. An
    address is read by the terms and `ADDRESS_DETECTORS` alone, a number by the terms and
    `NUMBER_DETECTORS` alone. The outcome numbers `parts`, then `addresses`, then
    `numbers`. Texts longer than `outbound_screen_max_chars` in all are not screened in
    part: they are `unavailable` (`too_long`). With the classifier set, nothing is
    screened under `LOOM_LLM_PROVIDER=none` (`llm_disabled`), and `ModelCallsDisabled` is
    raised when `org`'s model calls are switched off, before the detectors and terms
    run."""
    groups = ((parts, DETECTOR_KINDS), (addresses, ADDRESS_DETECTORS), (numbers, NUMBER_DETECTORS))
    texts = (*parts, *addresses, *numbers)
    if sum(map(len, texts)) > settings.outbound_screen_max_chars:
        return _unavailable(org, "too_long")
    classifier = settings.outbound_screen_classifier_model
    if classifier and settings.llm_disabled():
        return _unavailable(org, "llm_disabled")
    revision = ""
    timeout_s = settings.outbound_screen_timeout_ms / 1000
    # The matcher's thread checks the same deadline: a cancelled await does not stop it.
    deadline = time.monotonic() + timeout_s
    try:
        async with asyncio.timeout(timeout_s):
            if classifier:
                await _refuse_switched_off(org)
            terms = await terms_for(org)
            revision = terms.revision
            verdicts = await asyncio.to_thread(_screened, groups, terms, deadline)
            if classifier and all(v.verdict != "block" for v in verdicts):
                if await _classifier_blocks(classifier, [v.redacted for v in verdicts]):
                    verdicts = [classifier_block(t) for t in texts]
    except TimeoutError:
        return _unavailable(org, "timeout", revision)
    except ScreenUnavailable as e:
        return _unavailable(org, e.reason, revision, e.__cause__)
    except ModelCallsDisabled:
        raise  # the org's own switch refused the classifier: not a fault of the screen
    except Exception as e:  # noqa: BLE001 — a screen that cannot run withholds; it never passes text
        return _unavailable(org, "load", revision, e)
    found = tuple((i, s, e, k) for i, v in enumerate(verdicts) for s, e, k in v.spans)
    verdict: Outcome = (
        "block" if any(v.verdict == "block" for v in verdicts) else "redact" if found else "pass"
    )
    kinds = Counter(k for *_, k in found)
    metrics.record_outbound_screen_verdict(verdict, tuple(kinds) or ("none",))
    request_work.note_screen(verdict, ",".join(f"{k}:{n}" for k, n in kinds.items()), revision)
    sent = () if verdict == "block" else tuple(v.redacted for v in verdicts)
    return ScreenOutcome(verdict, sent, found, revision)


def recent_unavailable() -> Reason:
    """Why this process last could not screen, when that was within `UNAVAILABLE_SHOWN`;
    '' otherwise."""
    last = _last_unavailable
    return last[1] if last is not None and utc_now() - last[0] <= UNAVAILABLE_SHOWN else ""


def _screened(
    groups: Sequence[tuple[Sequence[str], Collection[DetectorKind]]],
    terms: TermList,
    deadline: float,
) -> list[OutboundVerdict]:
    """Each text of `groups` screened under `terms` and its group's detectors, in order.
    Raises `TimeoutError` past `deadline` (monotonic seconds)."""
    return [
        screen_outbound(t, terms, detectors=d, deadline=deadline)
        for texts, d in groups
        for t in texts
    ]


def _unavailable(
    org: str, reason: Reason, revision: str = "", cause: BaseException | None = None
) -> ScreenOutcome:
    """A screen that could not run: counted, kept for Health and logged by its org, its
    reason and the type of the error behind it, never the error's message, which could
    quote what it read."""
    global _last_unavailable
    _last_unavailable = (utc_now(), reason)
    metrics.record_outbound_screen_unavailable(reason)
    request_work.note_screen("unavailable", "", revision)
    error = type(cause).__name__ if cause is not None else ""
    log.warning("outbound screen unavailable", extra={"org": org, "reason": reason, "error": error})
    return ScreenOutcome("unavailable", (), (), revision, reason)


async def _refuse_switched_off(org: str) -> None:
    """Raises `ModelCallsDisabled` when `org`'s model calls are switched off, as the
    classifier's call would, so the org is refused whatever its text holds;
    `ScreenUnavailable` (`classifier`) when this process cannot read the switch."""
    try:
        await refuse_switched_off(org)
    except SwitchUnread as e:
        raise ScreenUnavailable("classifier") from e


async def _classifier_blocks(model: str, parts: Sequence[str]) -> bool:
    """Whether `model`, `outbound_screen_classifier_model`, blocks an answer of `parts`,
    each as the detectors and terms left it. Its call skips the response cache, its span
    records no text and its HTTP request no span, so no copy of the text is kept. Raises
    `ScreenUnavailable` (`classifier`) for a provider error or a reply that is not
    `{"block": <bool>}`. Lets `ModelCallsDisabled` through: an org whose admin switched
    its model calls off is refused as every call for it is."""
    try:
        client = get_llm_client_without_fallback(model)
        with (
            genai.llm_stage("outbound_screen_classify"),
            genai.uncaptured(),
            llm_cache.bypass(),
            suppress_instrumentation(),
        ):
            reply = await client.complete(
                system=_CLASSIFIER_SYSTEM,
                user="\n\n".join(parts),
                max_tokens=llm_max_tokens("outbound_screen_classify"),
                response_format={"type": "json_object"},
            )
        verdict = json.loads(reply.text)
    except ModelCallsDisabled:
        raise
    except Exception as e:  # any failure withholds: a classifier that cannot answer never passes
        raise ScreenUnavailable("classifier") from e
    block = verdict.get("block") if isinstance(verdict, dict) else None
    if not isinstance(block, bool):
        raise ScreenUnavailable("classifier")
    return block


def reset_for_tests() -> None:
    global _last_unavailable
    _terms.clear()
    _reading.clear()
    _last_unavailable = None


__all__ = [
    "ScreenOutcome",
    "ScreenUnavailable",
    "current_terms",
    "recent_unavailable",
    "reset_for_tests",
    "screen",
    "terms_for",
]
