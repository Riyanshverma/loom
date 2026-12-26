"""What an assistant answer is doing, as steps a person follows: one per tool call, plus
the host's own steps, each with a phase and a one-line label. A label is built only from
catalogue source names a search resolved, the title of the document a read returned, the
titles of the approved operations a live request ran and fixed words per op and per
corpus, never from the model's text or a result's body. A query's step also shows the
statement it ran, never its rows. Pure: authenticated calls and receipts belong to the app
layer (docs/architecture/assistant.md#steps)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Final, Literal

from server.assistant.domain import live_cites
from server.assistant.domain.citations import query_statement
from server.assistant.domain.searched import page_handle, skips_documents

Phase = Literal[
    "searching", "reading", "querying", "counting", "charting", "answering", "wrapping_up"
]

LABEL_MAX: Final = 80  # not a setting: one line of a progress display


@dataclass(frozen=True)
class Step:
    """One step of an answer: the op it called ("" for a host step), whether it succeeded,
    who started it (`host_context`, `model_tool` or `host`), how long it took, its phase,
    and its label, plain text of at most `LABEL_MAX` characters. A query's step also
    carries the statement it ran, as its result returned it (`query_statement`)."""

    op: str
    ok: bool
    origin: str
    duration_ms: int
    phase: Phase
    label: str
    statement: str | None = None


# Every assistant op's phase: a toolset op without a row fails its answers (reported as
# `model_failed`), and `tests/unit/test_assistant_steps.py` fails first.
PHASE_BY_OP: Final[Mapping[str, Phase]] = {
    "memory.search": "searching",
    "memory.ask": "searching",
    "memory.list": "searching",
    "knowledge.search": "searching",
    "knowledge.list": "searching",
    "knowledge.grep": "searching",
    "search.query": "searching",
    "code.search": "searching",
    "help.search": "searching",
    "facts.traverse": "searching",
    "facts.path": "searching",
    "memory.get": "reading",
    "memory.history": "reading",
    "memory.provenance": "reading",
    "memory.inspect": "reading",
    "knowledge.get": "reading",
    "knowledge.inspect": "reading",
    "help.get": "reading",
    "code.symbol": "reading",
    "insights.catalog": "reading",
    "namespace.get": "reading",
    "namespace.summary": "reading",
    "namespace.inventory": "reading",
    "namespace.worklist": "reading",
    "namespace.tune": "reading",
    "namespace.taxonomy": "reading",
    "namespace.audit": "reading",
    "namespace.validate": "reading",
    "namespace.guide_get": "reading",
    "namespace.guide_history": "reading",
    "namespace.list_categories": "reading",
    "mentor.brief": "reading",
    "mentor.guide": "reading",
    "grants.list": "reading",
    "memory.aggregate": "counting",
    "insights.query": "counting",
    "knowledge.query": "counting",
    "live.query": "querying",
}

# The fixed words of each op's step, for a call whose label names nothing it read.
LABEL_BY_OP: Final[Mapping[str, str]] = {
    "memory.search": "Searching memories",
    "memory.ask": "Asking the memories",
    "memory.list": "Listing memories",
    "knowledge.search": "Searching documents",
    "knowledge.list": "Listing documents",
    "knowledge.grep": "Searching document lines",
    "search.query": "Searching documents",
    "code.search": "Searching code",
    "help.search": "Searching Loom's docs",
    "facts.traverse": "Walking the graph",
    "facts.path": "Finding a path in the graph",
    "memory.get": "Reading a memory",
    "memory.history": "Reading a memory's history",
    "memory.provenance": "Reading where memories came from",
    "memory.inspect": "Reading a subject's memories",
    "knowledge.get": "Reading a document",
    "knowledge.inspect": "Reading the documents",
    "help.get": "Reading a page of Loom's docs",
    "code.symbol": "Looking up a symbol",
    "insights.catalog": "Reading the SQL catalog",
    "namespace.get": "Reading the namespace",
    "namespace.summary": "Reading the namespace summary",
    "namespace.inventory": "Reading the inventory",
    "namespace.worklist": "Reading the worklist",
    "namespace.tune": "Drafting improvements",
    "namespace.taxonomy": "Reading the tags",
    "namespace.audit": "Reading the audit",
    "namespace.validate": "Validating the namespace",
    "namespace.guide_get": "Reading the guide",
    "namespace.guide_history": "Reading the guide's history",
    "namespace.list_categories": "Reading the categories",
    "mentor.brief": "Reading the mentor brief",
    "mentor.guide": "Reading Loom's memory guide",
    "grants.list": "Reading the grants",
    "memory.aggregate": "Counting memories",
    "insights.query": "Running a SQL query",
    "knowledge.query": "Counting documents",
    "live.query": "Running a live operation",
}

# A failed step's words: its phase alone, never what it asked for.
FAILED_LABEL: Final[Mapping[Phase, str]] = {
    "searching": "A search failed",
    "reading": "A read failed",
    "counting": "A count failed",
    "querying": "A live query failed",
    "charting": "A chart was dropped",
}

# The words of the host's own steps.
HOST_LABEL: Final[Mapping[Phase, str]] = {
    "answering": "Writing the answer",
    "wrapping_up": "Wrapping up",
    "charting": "Drawing a chart",
}

# The searches whose `sources` the label names: the op refuses any name that is not an
# active source the token reads, so each one it served is a catalogue source name.
_SOURCE_NAMED_OPS: Final = frozenset({"knowledge.search", "search.query"})

# The words of each corpus `search.query` reads beside the documents: a call whose
# `sections` leave the documents out reads no source, so its label names these.
_CORPUS_WORDS: Final[Mapping[str, str]] = {
    "memory": "memories",
    "profile": "the profile",
    "conversations": "conversations",
    "tracker": "trackers",
    "catalog": "the catalogue",
}


def step_of(
    op: str,
    arguments: Mapping[str, Any],
    result: Mapping[str, Any] | None,
    *,
    ok: bool,
    origin: str,
    duration_ms: int,
) -> Step:
    """The step of one call of an assistant op, from its arguments and result as served;
    a failed call's label is its phase's fixed words."""
    phase = PHASE_BY_OP[op]
    if not ok:
        return Step(op, False, origin, duration_ms, phase, FAILED_LABEL[phase])
    result = result or {}
    label = _label(op, arguments, result)
    # The statement alone, never the result's rows.
    statement = query_statement(op, arguments, result)
    return Step(op, True, origin, duration_ms, phase, label, statement or None)


def host_step(phase: Phase) -> Step:
    """A step the host takes itself, such as starting the answer's text."""
    return Step("", True, "host", 0, phase, HOST_LABEL[phase])


def declaration_step(op: str, *, ok: bool, duration_ms: int) -> Step:
    """The step of a host declaration tool, which is no registry op and so has no
    `PHASE_BY_OP` row: fixed words only, never what the model declared."""
    label = HOST_LABEL["charting"] if ok else FAILED_LABEL["charting"]
    return Step(op, ok, "model_tool", duration_ms, "charting", label)


def unnamed(step: Step) -> Step:
    """`step` naming nothing it read, as an answer held for the outbound screen shows it:
    a step that ran an op labelled with the op's fixed words, and no statement. A host
    step and a failed one name nothing already."""
    if step.ok and step.op in LABEL_BY_OP:
        return replace(step, label=LABEL_BY_OP[step.op], statement=None)
    return replace(step, statement=None)


def _label(op: str, arguments: Mapping[str, Any], result: Mapping[str, Any]) -> str:
    if skips_documents(op, arguments) and (corpora := _corpora(arguments["sections"])):
        return _fit("Searching ", corpora)
    if op in _SOURCE_NAMED_OPS and (names := _source_names(arguments)):
        return _fit("Searching ", names)
    if op == "knowledge.get" and (title := clean(result.get("title"))):
        return _fit("Reading ", [title])
    if op == live_cites.LIVE_OP and (titles := _call_titles(result)):
        return _fit("Running ", titles)
    return LABEL_BY_OP[op]


def _call_titles(result: Mapping[str, Any]) -> list[str]:
    """The `title` of each call of a live result, in order and each once: the title of
    its approved operation, which the host added (`live_cites.annotate`); [] when a call
    has none, so a label never names some calls and hides the rest."""
    titles = [clean(call.get("title")) for call in live_cites.calls(result)]
    return list(dict.fromkeys(titles)) if titles and all(titles) else []


def _source_names(arguments: Mapping[str, Any]) -> list[str]:
    """The `sources` a search ran with, in order, each once. A page of a search's hits
    runs no search and resolves no source, so whatever it carries names nothing."""
    raw = arguments.get("sources")
    if not isinstance(raw, list) or page_handle(arguments):
        return []
    return list(dict.fromkeys(name for s in raw if (name := clean(s))))


def _corpora(sections: list[object]) -> list[str]:
    """The words of the corpora a search's `sections` name, in order, each once."""
    named = (s for s in sections if isinstance(s, str) and s in _CORPUS_WORDS)
    return list(dict.fromkeys(_CORPUS_WORDS[s] for s in named))


def clean(value: object) -> str:
    """`value` as one line of printable text: every run of whitespace one space, any other
    unprintable character (a control or format character) dropped; "" for a non-string."""
    if not isinstance(value, str):
        return ""
    return " ".join("".join(c for c in value if c.isprintable() or c.isspace()).split())


def _more(left: int) -> str:
    return f" and {left} more" if left else ""


def _fit(prefix: str, names: list[str]) -> str:
    """`prefix` and `names` joined by ", " within `LABEL_MAX`: the names that fit, then
    " and N more" for the rest; a first name too long to fit alone is cut with "…"."""
    whole = prefix + ", ".join(names)
    if len(whole) <= LABEL_MAX:
        return whole
    # Short of all of them, each name shown adds more than its " and N more" saves.
    shown, width = 0, len(prefix)
    while shown < len(names) - 1:
        wider = width + len(names[shown]) + (2 if shown else 0)
        if wider + len(_more(len(names) - shown - 1)) > LABEL_MAX:
            break
        shown, width = shown + 1, wider
    if shown:
        return prefix + ", ".join(names[:shown]) + _more(len(names) - shown)
    tail = _more(len(names) - 1)
    return prefix + names[0][: LABEL_MAX - len(prefix) - len(tail) - 1].rstrip() + "…" + tail
