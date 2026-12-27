"""An answer's facts on its ledger row: counts, states and codes, never text.

The facts ride the answer's request work bag (`RequestWork.answer_facts`), which the
ledger flattens onto the row as `out_<key>` (`event_args.request_work_columns`): the op
transport's row and the chat route's row each write with that bag current, so both carry
them, whatever the request body held. A mirrored answer's row is marked and keeps none of
them (`event_args.marked_request_args`).
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Sequence
from typing import TYPE_CHECKING, Final, TypedDict, Unpack, get_args

from server.assistant.api.models import AssistantChart, AssistantCompletion, ChartDropped
from server.assistant.domain import live_cites
from server.assistant.domain.answer_set import AnswerSet
from server.assistant.domain.receipts import bare
from server.auth.reach import AudienceKind
from server.core.read_envelope import Coverage
from server.core.request_work import RequestWork
from server.live.api.models import CallStatus
from server.observability.event_args import RESULT_PREFIX, coverage_columns
from server.observability.ledger import composite_part_states

if TYPE_CHECKING:
    from server.assistant.app.agent import State
    from server.assistant.app.tools import CallRecord

log = logging.getLogger(__name__)

# The statuses a live call answers with: the only values `live_outcomes` names of a call.
_LIVE_STATUSES: Final = frozenset(get_args(CallStatus))


class AnswerFacts(TypedDict, total=False):
    """What an answer reports that its facts count: what it read, what its searches
    covered, and how it ran once it ended."""

    searched: Sequence[str]
    coverage: Coverage | None
    completion: AssistantCompletion | None
    # Its turn key's claim: whether it was checked (None for no key), and its state.
    turn_key_checked: bool | None
    turn_key_state: str
    # Its set, and the kind of audience it read for (`self` for the asker alone).
    answer_set: AnswerSet
    audience: AudienceKind
    # The charts it sent, and those it left out.
    charts: Sequence[AssistantChart]
    charts_dropped: Sequence[ChartDropped]


def facts(state: State | None, **answer: Unpack[AnswerFacts]) -> dict[str, str]:
    """The ledger facts of an answer whose agent state is `state` (None for a request
    that ran none) and which reported `answer`.

    - With the state: `cache_read_tokens` and `cache_write_tokens`, the prompt tokens
      its model turns read from and wrote to the provider's cache; `corpus_mode`, `true`
      when it ran in corpus mode; `planned_ops`, the ops of its host plan, comma-joined;
      `wrapped_up`, `true` when it was asked to finish from what it held;
      `wrap_up_trigger`, the budget that asked ('' for none); `recoverable_codes`, each
      code its calls were refused with as the model could correct and how often
      (`CODE:n`, comma-joined in code order); `repeats`, how many of its calls repeated
      an earlier one; `effort`, the reasoning effort its turns were sent with ('' for
      none); `reasoning_tokens`, their reasoning tokens ('' unless every turn reported a
      count: unknown, never 0); once it read its catalogue, `catalogue_read`, `ok` or
      `failed`, which tells a failed read from a namespace without a corpus; once it
      fitted the caller's history, `history_used` as `read/left_out/cut`, counts alone;
      of its live requests (`_live`), `live_calls`, how many calls they sent, and
      `live_outcomes`, each way a call ended and how often (`status:n`, comma-joined in
      order), never a row, a parameter or an operation; `quote_checks`, each result its
      citations' quote checks ended in over every check of its texts and how often
      (`result:n`, comma-joined in result order; '' when it checked no quote), never a
      quote; `correction_turns`, `1` when it ran a correction turn, else `0`;
      `correction_ended`, why that turn ended on the first text: the reason it would have
      refused the answer with (such as `tool_outside_plan` or `model_failed`), or
      `cannot_finish` ('' when it ran none or its text was checked); and, once it ran a
      composite read, `composite_part_states`, each status its parts answered and how
      often, as a `live.query` row counts them (`ledger.composite_part_states`), never
      a part's id or result.
    - With `searched`: `searched_count`, how many distinct sets of search filters it used.
    - With a coverage block: `coverage_complete` and `coverage_legs` as a search's own
      row has them (`event_args.coverage_columns`): leg states and reasons, never a
      source's name.
    - With a completion: its `cost_status` and `outcome`.
    - With a turn key: `turn_key_checked` (`true` or `false`) and `turn_key_state`
      (`claimed`, or `unchecked` when the claim store could not answer), never the key.
    - With its set: `namespaces_read`, how many namespaces it read, home included, and
      `namespaces_skipped`, how many it was asked to read and left out, never a name.
    - With an audience kind: `audience`, the kind alone (`self`, `user`, `group`,
      `everyone`, `public`), never who; the ledger's own audience column names it.
    - With charts: `charts`, each as `<12 hex of its receipt digest>:<mark>:<points>`,
      comma-joined, never a title, a column or a value.
    - With charts left out: `charts_dropped`, each reason and how often (`reason:n`,
      comma-joined in the order the reasons came).
    """
    out: dict[str, str] = {}
    if state is not None:
        out["cache_read_tokens"] = str(state.cache_read_tokens)
        out["cache_write_tokens"] = str(state.cache_write_tokens)
        out["corpus_mode"] = "true" if state.corpus else "false"
        out["planned_ops"] = ",".join(state.planned)
        out["wrapped_up"] = "true" if state.wrapped else "false"
        out["wrap_up_trigger"] = state.wrap_up_trigger
        codes = Counter(c.code for c in state.calls if c.outcome == "recoverable")
        out["recoverable_codes"] = ",".join(f"{code}:{n}" for code, n in sorted(codes.items()))
        out["repeats"] = str(sum(c.outcome == "repeat" for c in state.calls))
        out["effort"] = state.effort
        out["reasoning_tokens"] = "" if state.reasoning is None else str(state.reasoning)
        if state.catalogue is not None:
            out["catalogue_read"] = "failed" if state.catalogue.failed else "ok"
        if (used := state.history_used) is not None:
            out["history_used"] = f"{used.read}/{used.left_out}/{used.cut}"
        sent, outcomes = _live(state.calls)
        out["live_calls"] = str(sent)
        out["live_outcomes"] = ",".join(f"{o}:{n}" for o, n in sorted(outcomes.items()))
        checks = sorted(state.quote_checks.items())
        out["quote_checks"] = ",".join(f"{result}:{n}" for result, n in checks)
        out["correction_turns"] = str(state.corrections)
        out["correction_ended"] = state.correction_ended
        live = (r.result for r in state.receipts if r.op == live_cites.LIVE_OP)
        if states := composite_part_states(live):
            out["composite_part_states"] = states
    if (searched := answer.get("searched")) is not None:
        out["searched_count"] = str(len(searched))
    if (coverage := answer.get("coverage")) is not None:
        columns = coverage_columns({"coverage": coverage.model_dump(mode="json")})
        out |= {key.removeprefix(RESULT_PREFIX): value for key, value in columns.items()}
    if (completion := answer.get("completion")) is not None:
        out["cost_status"] = completion.cost_status
        out["outcome"] = completion.outcome
    if (checked := answer.get("turn_key_checked")) is not None:
        out["turn_key_checked"] = "true" if checked else "false"
        out["turn_key_state"] = answer.get("turn_key_state", "")
    if (answer_set := answer.get("answer_set")) is not None:
        out["namespaces_read"] = str(len(answer_set.namespaces))
        out["namespaces_skipped"] = str(answer_set.unread_count)
    if audience := answer.get("audience"):
        out["audience"] = audience
    if charts := answer.get("charts"):
        out["charts"] = ",".join(f"{bare(c.receipt)[:12]}:{c.mark}:{c.points}" for c in charts)
    if dropped := answer.get("charts_dropped"):
        reasons = Counter(d.reason for d in dropped)
        out["charts_dropped"] = ",".join(f"{reason}:{n}" for reason, n in reasons.items())
    return out


def _live(calls: Sequence[CallRecord]) -> tuple[int, Counter[str]]:
    """The calls of the live requests the live plane took, those that answered and those
    refused whole for load, a page read one call; and how each call ended: its status
    (`CallStatus`), or `rate_limited_call` or `unavailable_call` once for a request
    refused whole, by the state of the leg it marks. A request refused before it reached
    a call, by the host or for its input, sent none."""
    sent, outcomes = 0, Counter[str]()
    for record in calls:
        if record.op != live_cites.LIVE_OP or (record.outcome != "ok" and record.leg is None):
            continue
        sent += len(live_cites.calls(record.arguments)) or 1
        if record.leg is not None:
            outcomes[f"{record.leg.state}_call"] += 1
            continue
        statuses = (call.get("status") for call in live_cites.calls(record.result))
        outcomes.update(s for s in statuses if isinstance(s, str) and s in _LIVE_STATUSES)
    return sent, outcomes


def record(work: RequestWork | None, state: State | None, **answer: Unpack[AnswerFacts]) -> None:
    """Add the answer's `facts` to `work`, its request work bag; nothing without one."""
    if work is None:
        return
    try:
        work.answer_facts.update(facts(state, **answer))
    except Exception as e:  # noqa: BLE001 — a ledger fact must not fail an answer
        log.debug("assistant ledger facts not recorded: %s", type(e).__name__)


__all__ = ["AnswerFacts", "facts", "record"]
