"""The outbound screen of an answer held for an audience wider than its asker (`screened`):
what its destination shows of it, read by `outbound_screen.screen`, then the answer as
screened, or withheld.

The screen reads the answer's text, the searches and unknown names it lists, every field
of each citation but its addresses and the fields that hold no text a source or a person
wrote (`_FIXED_FIELDS`), so a field a citation gains is read unless it is listed there,
the names its coverage shows (`_COVERAGE_NAMES`), its charts' titles, columns and values
(`_chart_shown`) and the titles of the charts it left out. What a host links a citation
or a coverage entry by is read apart, as an address (`_ADDRESS_FIELDS`,
`_COVERAGE_ADDRESSES`), and so is every number those parts hold, such as a chart's values
or a citation's page (`screen.NUMBER_DETECTORS`). A clarification's question and its
choices' labels and values are read as text too. The echo of what the answer read
(`runtime.read_echo`) is not screened: a host compares it with what it asked for, and a
masked name would fail that check.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any, Final

import pydantic
from annotated_types import MaxLen
from pydantic.fields import FieldInfo

from server.assistant.api.models import (
    CHART_TITLE_MAX,
    LOWER_BOUND_NOTE,
    AssistantChart,
    AssistantNotChecked,
    ChartDropped,
    ScreenWithheld,
)
from server.assistant.app import evidence
from server.assistant.domain.steps import LABEL_BY_OP
from server.assistant.domain.support import NONE
from server.core.read_envelope import Coverage, coverage_withhold, finish_coverage
from server.knowledge.app import outbound_screen
from server.observability import metrics

if TYPE_CHECKING:
    from server.assistant.app.runtime import Answer

# The fields of a citation that hold no text a source or a person wrote, which the screen
# does not read: its kind and verdict, its dates, digests, counts and flags, and the fixed
# words Loom writes (why it is not verified, a help page's anchor, a document set's match
# mode and why it held fewer). Every other field is read.
_FIXED_FIELDS: Final[dict[str, Any]] = {
    **dict.fromkeys(
        (
            "kind",
            "verified",
            "reason",
            "anchor",
            "date",
            "date_kind",
            "modified_at",
            "created_at",
            "synced_at",
            "complete",
            "discussion",
            "sql_digest",
            "parameter_digest",
            "fetched_at",
            "row_count",
        ),
        True,
    ),
    "doc_sets": {
        "__all__": {
            "contains_whole",
            "match",
            "tags_every",
            "window",
            "documents",
            "truncated",
            "cut",
        }
    },
    "decision": {
        "origin",
        "said_at",
        "offset_ms",
        "recording_file",
        "decision_maker_basis",
        "decision_maker_resolved",
        "owner_basis",
        "owner_resolved",
        "version",
    },
}
# What a host links a citation by, which the screen reads as addresses: by the terms and
# the email detector alone (`screen.ADDRESS_DETECTORS`), since an id in a link or a key
# is often a long run of digits. A citation whose address it masked would link nowhere.
_ADDRESS_FIELDS: Final[set[str]] = {"ref", "link", "namespace"}
# What the screen does not read of a citation as text.
_NOT_TEXT: Final[dict[str, Any]] = {**_FIXED_FIELDS, **dict.fromkeys(_ADDRESS_FIELDS, True)}
# The names a coverage block shows, which the screen reads with its answer: each leg's
# name and the namespaces it concerns, the sources that are not current, those to connect
# or an admin withheld, and its summary; not its states, reasons or counts.
_COVERAGE_NAMES: Final[dict[str, Any]] = {
    "legs": {"__all__": {"leg": True, "namespaces": True, "vector": {"__all__": {"namespace"}}}},
    "sources": {"__all__": {"name"}},
    "connect_to_read": {"__all__": {"name", "namespace"}},
    "source_withheld": {"__all__": {"name", "namespace"}},
    "summary": True,
}
# The addresses a coverage block shows, read as a citation's are: the links of the sources
# to connect or an admin withheld, and the refs whose recheck failed. One the screen
# masked stays masked in place: the source's name still says what to connect.
_COVERAGE_ADDRESSES: Final[dict[str, Any]] = {
    "connect_to_read": {"__all__": {"link"}},
    "source_withheld": {"__all__": {"link"}},
    "recheck_unavailable": True,
}


async def screened(org: str, answer: Answer) -> str:
    """Screen `answer` under `org`'s terms, and the text to send of it.

    Under `pass` or `redact`, each part as screened, less a citation whose address the
    screen masked, which is left out with its marker, and a chart it masked anything in,
    which is left out whole and listed in `charts_dropped` as `screened`: a partly masked
    chart would plot values its result does not hold, and a clarification it masked
    anything in, whose text alone then asks. The support is the one of what is sent, so a
    verified citation left out no longer backs the text; a clarification's stays `none`,
    as it claims nothing. Under `block` or `unavailable`, '' and an answer withheld
    (`_withhold`). Either way the calls it did not send are labelled by their ops' fixed
    words, as its steps are (`unnamed`)."""
    answer.not_checked = [
        AssistantNotChecked(op=n.op, label=LABEL_BY_OP.get(n.op, n.label))
        for n in answer.not_checked
    ]
    coverage, clarification = answer.coverage, answer.clarification
    shown: dict[str, Any] = {
        "text": "".join(answer.text),
        "searched": answer.searched,
        "unknown_names": answer.unknown_names,
        "citations": [c.model_dump(exclude=_NOT_TEXT) for c in answer.citations],
        "coverage": coverage.model_dump(include=_COVERAGE_NAMES) if coverage else {},
        "charts": [_chart_shown(c) for c in answer.charts],
        "charts_dropped": [d.title for d in answer.charts_dropped],
        # Its index is no text a source or a person wrote.
        "clarification": clarification.model_dump(exclude={"recommended"}) if clarification else {},
    }
    addressed: dict[str, Any] = {
        "citations": [c.model_dump(include=_ADDRESS_FIELDS) for c in answer.citations],
        "coverage": coverage.model_dump(include=_COVERAGE_ADDRESSES) if coverage else {},
    }
    parts = {"shown": shown, "addressed": addressed}
    texts, addresses = list(_strings(shown)), list(_strings(addressed))
    out = await outbound_screen.screen(org, texts, addresses, list(_strings(parts, numbers=True)))
    if out.verdict == "block" or out.verdict == "unavailable":
        _withhold(answer, out.verdict)
        return ""
    # The screen answers the texts, then the addresses, then the numbers: the order
    # `_strings` reads `parts` in, its strings apart from its numbers.
    read = len(texts) + len(addresses)
    now = _restrung(parts, iter(out.parts[:read]), iter(out.parts[read:]))
    text: str = now["shown"]["text"]
    kept = []
    for c, address, was, cited in zip(
        answer.citations,
        now["addressed"]["citations"],
        addressed["citations"],
        now["shown"]["citations"],
        strict=True,
    ):
        if address != was:
            if marker := cited["text"]:
                text = re.sub(" ?" + re.escape(marker), "", text)
            continue
        kept.append(_overlaid(c, cited))
    answer.text, answer.citations = [text], kept
    answer.searched = now["shown"]["searched"]
    answer.unknown_names = now["shown"]["unknown_names"]
    if clarification is None:
        receipts = answer.state.receipts if answer.state else []
        answer.support = evidence.support(text, receipts, kept, unknown_names=answer.unknown_names)
    if coverage is not None:
        answer.coverage = _overlaid(
            _overlaid(coverage, now["shown"]["coverage"]), now["addressed"]["coverage"]
        )
    _screen_charts(answer, shown["charts"], now["shown"])
    if now["shown"]["clarification"] != shown["clarification"]:
        # A masked choice would ask a question nobody wrote: the screened text alone asks.
        answer.clarification = None
    return text


def _withhold(answer: Answer, verdict: ScreenWithheld) -> None:
    """`answer` withheld for `verdict`: no text, citation, chart, clarification, name or
    search, and a coverage that counts the withhold alone (`withheld.screen`,
    `screen_withheld`). It claims nothing, so its outcome is `no_answer`."""
    answer.text, answer.citations = [], []
    answer.unknown_names, answer.searched = [], []
    answer.charts, answer.charts_dropped, answer.clarification = [], [], None
    answer.support, answer.screen_withheld = NONE, verdict
    withheld = Coverage(complete=True, summary="")
    coverage_withhold(withheld, "screen", 1)
    answer.coverage = finish_coverage(withheld, empty=True, view="summary", narrowed=True)


def _screen_charts(answer: Answer, was: list[dict[str, Any]], now: dict[str, Any]) -> None:
    """`answer`'s charts as screened: each chart whose shown parts, `was`, the screen left
    as they were (`now["charts"]`), and the titles of those it left out as screened
    (`now["charts_dropped"]`), with each chart it masked anything in listed after them."""
    # A masked title can outgrow the wire bound of a dropped chart's title.
    dropped = [
        d.model_copy(update={"title": title[:CHART_TITLE_MAX]})
        for d, title in zip(answer.charts_dropped, now["charts_dropped"], strict=True)
    ]
    charts: list[AssistantChart] = []
    for chart, before, after in zip(answer.charts, was, now["charts"], strict=True):
        if after == before:
            charts.append(chart)
            continue
        title = after["title"].removesuffix(LOWER_BOUND_NOTE)[:CHART_TITLE_MAX]
        dropped.append(ChartDropped(title=title, reason="screened"))
        metrics.record_assistant_chart_dropped("screened")
    answer.charts, answer.charts_dropped = charts, dropped


def _chart_shown(chart: AssistantChart) -> dict[str, Any]:
    """What a destination shows of `chart`, which the outbound screen reads with its answer:
    its title, its columns and the values its spec plots (`charts.vega_lite`), not the
    spec's fixed words."""
    shown = chart.model_dump(include={"title", "x", "y", "color"})
    return {**shown, "values": chart.spec["data"]["values"]}


def _strings(value: Any, *, numbers: bool = False) -> Iterator[str]:
    """Each non-empty string `value` holds through its dicts and lists, in order; with
    `numbers`, each number it holds as text instead: a destination shows a number's
    digits as it shows a string's."""
    if isinstance(value, str):
        if value and not numbers:
            yield value
    elif type(value) in (int, float):  # the exact types: a bool shows no digits
        if numbers:
            yield str(value)
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v, numbers=numbers)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v, numbers=numbers)


def _restrung(value: Any, strings: Iterator[str], numbers: Iterator[str]) -> Any:
    """`value` with each non-empty string it holds replaced by the next of `strings`, and
    each number by the next of `numbers`, in the order `_strings` reads them; a number the
    screen left as it was stays the number."""
    if isinstance(value, str):
        return next(strings) if value else value
    if type(value) in (int, float):
        return value if (text := next(numbers)) == str(value) else text
    if isinstance(value, dict):
        return {k: _restrung(v, strings, numbers) for k, v in value.items()}
    if isinstance(value, list):
        return [_restrung(v, strings, numbers) for v in value]
    return value


def _overlaid(value: Any, part: Any) -> Any:
    """`value` with `part`, a dump of some of its fields, put back in place: a model as a
    copy updated with each field `part` holds, a string cut to its field's maximum length
    (a mask can outgrow what it replaced, and the copy is not validated), a list of models
    item by item."""
    if isinstance(value, pydantic.BaseModel):
        fields = type(value).model_fields
        update = {k: _within(fields[k], _overlaid(getattr(value, k), v)) for k, v in part.items()}
        return value.model_copy(update=update)
    if isinstance(value, list) and value and isinstance(value[0], pydantic.BaseModel):
        return [_overlaid(v, p) for v, p in zip(value, part, strict=True)]
    return part


def _within(field: FieldInfo, value: Any) -> Any:
    """`value` cut to the maximum length `field` declares when it is a string."""
    if isinstance(value, str):
        for bound in field.metadata:
            if isinstance(bound, MaxLen):
                return value[: bound.max_length]
    return value


__all__ = ["screened"]
