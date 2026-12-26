"""An answer bound for an audience wider than its asker passes the outbound screen before
its first byte leaves (`answer_screen.screened`): its text frames are held, a term set to
block withholds the whole answer (`withheld.screen`, outcome `no_answer`,
`screen_withheld`) while its ledger row keeps what it searched, one set to redact masks it
in every frame sent, what a destination shows of a citation (every field of text but its
addresses and fixed words, a decision's line and people included), the searches the
answer lists and the names its coverage shows are screened with it, a citation whose
address holds a term or an email address is left out with its marker and no longer backs
the answer's support, while its ledger row's quality trail grades what the model wrote,
and a long id in its link is no phone number, a coverage link or ref is read as an
address and masked in place, a card number in a citation's locator is masked while a long
offset is kept, a chart whose title, columns or values hold a term, or whose numbers hold
a card number, is left out whole and listed as screened while the titles of the charts
the answer left out are masked, a chart of long counts is no phone number, a masked
snippet is cut to its wire bound, a citation's quote is masked with its other text, the
answer's record keeps only the citations the screened answer carries, a screen that
cannot run withholds, and a text a correction turn voided is never released. The same
answer to its asker alone streams unscreened."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Literal, get_args, get_origin

import pytest
from pydantic import BaseModel

from server.assistant.api.models import AskOptions, AssistantCitation
from server.assistant.app import answer_record, answer_screen, ledger_facts, runtime
from server.assistant.app.charts import CHART_TOOL
from server.assistant.domain.answer_set import AnswerSet
from server.assistant.domain.citation_fields import SNIPPET_CHARS
from server.auth import reach
from server.core import request_work
from server.knowledge.app import outbound_screen
from server.knowledge.domain.screen import build_terms, term_id
from server.observability import metrics
from server.observability.event_args import request_work_columns
from tests.unit._assistant_script import (
    NAMESPACE,
    ORG,
    ScriptedModel,
    ToolAnswer,
    Turn,
    run_answer,
)
from tests.unit.test_assistant_chart_loop import _live_call
from tests.unit.test_assistant_citation_fields import CITED, DECISION_KEY, GOT, HIT
from tests.unit.test_assistant_live_tools import LIVE, OFFERED, STATUS
from tests.unit.test_assistant_sink import ANSWER, GROUP, QUESTION, SEARCH, _search

TERM = "Fridays"


def _terms(monkeypatch: pytest.MonkeyPatch, action: str = "block", term: str = TERM) -> None:
    rows = [{"term_id": term_id(term), "term": term, "action": action}]

    async def current_terms(org: str) -> Any:
        assert org == ORG
        return build_terms(rows)

    monkeypatch.setattr(outbound_screen, "current_terms", current_terms)


def _answer(
    monkeypatch: pytest.MonkeyPatch,
    *,
    audience: str = GROUP,
    text: str = ANSWER,
    tools_answer: Any = None,
    enabled: bool = True,
    calls: Sequence[tuple[str, Mapping[str, Any]]] = (),
    **run: Any,
) -> tuple[runtime.Answer, list[Any]]:
    outbound_screen.reset_for_tests()
    return run_answer(
        monkeypatch,
        QUESTION,
        agent_model=ScriptedModel([Turn(calls=calls), Turn(text)] if calls else [Turn(text)]),
        tools_answer=tools_answer or _search(GROUP),
        answer_set=AnswerSet(NAMESPACE, (NAMESPACE,), audience=audience),
        answer_reach=reach.Reach(org=ORG, audience=reach.parse_audience(audience))
        if audience
        else None,
        progress=True,
        outbound_screen_enabled=enabled,
        **run,
    )


def _text(events: list[Any]) -> str:
    return "".join(
        c.get("delta", {}).get("content") or ""
        for e in events
        if isinstance(e, dict) and e.get("object") == "chat.completion.chunk"
        for c in e.get("choices", ())
    )


def _done(events: list[Any]) -> dict[str, Any]:
    return next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.done")


def _citations(events: list[Any]) -> list[dict[str, Any]]:
    found = [e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations"]
    return list(found[0].get("citations", [])) if found else []


def _hit(**fields: Any) -> ToolAnswer:
    """Each document search answers the deploy hit with `fields`, unlabelled and echoing
    the group, so the answer reads it."""

    def answer(name: str, arguments: dict[str, Any]) -> Any:
        found: Any = _search(None)(name, arguments)
        if found.get("results"):
            found["results"] = [{**HIT, "namespace": NAMESPACE, **fields}]
        return found

    return answer


def test_a_blocked_term_withholds_the_whole_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    _terms(monkeypatch, "block")
    answer, events = _answer(monkeypatch)
    assert "".join(answer.text) == "" and TERM not in _text(events)
    assert answer.citations == [] and _citations(events) == []
    assert answer.screen_withheld == "block" and _done(events)["screen_withheld"] == "block"
    assert answer.coverage is not None and answer.coverage.withheld.get("screen") == 1
    assert answer.support == "none"
    assert "error" not in events[-2]


def test_a_redacted_term_is_masked_in_every_frame_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    _terms(monkeypatch, "redact")
    answer, events = _answer(monkeypatch)
    sent = _text(events)
    assert TERM not in sent and "[removed: term]" in sent
    assert "".join(answer.text) == sent
    assert answer.screen_withheld == "" and "screen_withheld" not in _done(events)


def test_a_citations_shown_text_is_screened_with_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _terms(monkeypatch, "redact")
    address = "ops@example.com"
    hit = {
        **HIT,
        "content": f"Deploys freeze from Friday noon; ask {address}.",
        "namespace": NAMESPACE,
    }

    def tools_answer(name: str, arguments: dict[str, Any]) -> Any:
        found = _search(GROUP)(name, arguments)
        result: Any = getattr(found, "result", found)
        if result.get("results"):
            result["results"] = [hit]
        return found

    text = f"Deploys freeze on Fridays {CITED}."
    _, alone = _answer(monkeypatch, text=text, tools_answer=tools_answer, enabled=False)
    assert address in str(_citations(alone)), "unscreened, the citation shows the address"
    answer, events = _answer(monkeypatch, text=text, tools_answer=tools_answer)
    assert answer.citations, "the answer cites the hit"
    shown = str(_citations(events))
    assert address not in shown and "[removed: email]" in shown
    assert address not in str([c.model_dump() for c in answer.citations])


def test_a_citations_quote_is_screened_with_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _terms(monkeypatch, "redact")
    address = "ops@example.com"
    quote = f"Deploys freeze from Friday noon; ask {address}"
    tools_answer = _hit(content=f"{quote}.")
    quoted = CITED.replace("]", f' | "{quote}"]')
    text = f"Deploys freeze on Friday {quoted}."
    alone, _ = _answer(monkeypatch, text=text, tools_answer=tools_answer, enabled=False)
    assert [(c.verified, c.quote) for c in alone.citations] == [(True, quote)], (
        "unscreened, the quote shows the address"
    )
    answer, events = _answer(monkeypatch, text=text, tools_answer=tools_answer)
    masked = quote.replace(address, "[removed: email]")
    assert [c.quote for c in answer.citations] == [masked]
    assert [c["quote"] for c in _citations(events)] == [masked]
    assert address not in json.dumps(events)


def test_a_term_in_a_search_tag_or_a_citation_tag_is_masked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _terms(monkeypatch, "redact", "falcon")
    calls = [(SEARCH, {"query": "deploy freeze", "tags": ["falcon"]})]
    tools_answer = _hit(tags=["deploys", "falcon"])
    _, alone = _answer(monkeypatch, tools_answer=tools_answer, calls=calls, enabled=False)
    assert "falcon" in json.dumps(alone), "unscreened, the search and the tags show the term"
    answer, events = _answer(monkeypatch, tools_answer=tools_answer, calls=calls)
    assert "all sources (tag [removed: term])" in answer.searched
    assert answer.citations and all(
        c.tags == ["deploys", "[removed: term]"] for c in answer.citations
    )
    assert "falcon" not in json.dumps(events)


def test_a_masked_snippet_is_cut_to_its_wire_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    _terms(monkeypatch, "redact", "z")
    answer, events = _answer(monkeypatch, tools_answer=_hit(content="z " * SNIPPET_CHARS))
    assert answer.citations, "the answer cites the hit"
    for c in answer.citations:
        assert len(c.snippet) == SNIPPET_CHARS and c.snippet.startswith("[removed: term]")
    assert all(len(c["snippet"]) <= SNIPPET_CHARS for c in _citations(events))


def _model_in(annotation: Any) -> type[BaseModel] | None:
    """The model `annotation` holds: itself, a list's item or an optional's value."""
    for t in (annotation, *get_args(annotation)):
        if isinstance(t, type) and issubclass(t, BaseModel):
            return t
    return None


def _leaves(model: type[BaseModel], path: str = "") -> Iterator[tuple[str, Any]]:
    """Each field of `model` that nests no model, by its dotted path, with its type."""
    for name, info in model.model_fields.items():
        if (inner := _model_in(info.annotation)) is not None:
            yield from _leaves(inner, f"{path}{name}.")
        else:
            yield f"{path}{name}", info.annotation


# The types of a field a source or a person can write text into.
_TEXT_TYPES = (str, list[str], dict[str, Any] | None)


def _filled(model: type[BaseModel], path: str = "") -> Any:
    """`model` with each field of text holding its own dotted path, through the models it
    nests, a fixed word its first value and every other field its default."""
    values: dict[str, Any] = {}
    for name, info in model.model_fields.items():
        at, kind = f"{path}{name}", info.annotation
        if (inner := _model_in(kind)) is not None:
            one = _filled(inner, at + ".")
            values[name] = [one] if get_origin(kind) is list else one
        elif kind is str:
            values[name] = at
        elif kind == list[str]:
            values[name] = [at]
        elif kind == dict[str, Any] | None:
            values[name] = {"at": at}
        elif get_origin(kind) is Literal:
            values[name] = get_args(kind)[0]
    return model.model_construct(**values)


def _excluded(path: str, spec: Any) -> bool:
    """Whether a dump `exclude`s the field at `path` by `spec`."""
    head, _, rest = path.partition(".")
    if isinstance(spec, set):
        return head in spec
    inner = spec.get(head)
    if isinstance(inner, dict):
        inner = inner.get("__all__", inner)
    return inner is True or (bool(rest) and inner is not None and _excluded(rest, inner))


def test_every_text_a_citation_shows_is_screened_but_its_addresses_and_fixed_words() -> None:
    """A field a citation gains is screened unless it is listed as fixed, and a field that
    holds no text (a count, a flag, a time, a fixed word) is listed, so the screen reads
    no number or word Loom wrote as a citation's text."""
    leaves = dict(_leaves(AssistantCitation))
    texts = {p for p, kind in leaves.items() if kind in _TEXT_TYPES}
    cited = _filled(AssistantCitation)
    read = set(answer_screen._strings(cited.model_dump(exclude=answer_screen._NOT_TEXT)))
    addressed = set(answer_screen._strings(cited.model_dump(include=answer_screen._ADDRESS_FIELDS)))
    assert read <= texts and addressed == {"ref", "link", "namespace"}
    assert {"decision.line", "decision.decision_maker", "decision.owner"} <= read
    assert texts - read - addressed == {
        "reason",
        "anchor",
        "date",
        "modified_at",
        "created_at",
        "synced_at",
        "sql_digest",
        "parameter_digest",
        "doc_sets.cut",
        "doc_sets.window.since",
        "doc_sets.window.until",
        "decision.said_at",
        "decision.version",
    }
    unlisted = [p for p in leaves.keys() - texts if not _excluded(p, answer_screen._NOT_TEXT)]
    assert unlisted == []


def test_a_term_in_a_decisions_line_and_people_is_masked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _terms(monkeypatch, "redact", "Diaz")
    calls = [("loom_memory_get", {"memory_key": DECISION_KEY})]
    text = f"The rollout ships on Monday [memory:{DECISION_KEY}@v7]."

    def tools_answer(name: str, arguments: dict[str, Any]) -> Any:
        if name == "loom_memory_get":
            return {**GOT, "namespace": NAMESPACE, "audience": GROUP}
        return _search(GROUP)(name, arguments)

    run: dict[str, Any] = {"text": text, "tools_answer": tools_answer, "calls": calls}
    alone, _ = _answer(monkeypatch, enabled=False, **run)
    (decision,) = [c.decision for c in alone.citations if c.decision is not None]
    assert "Diaz" in decision.line, "unscreened, the line names the speaker"
    answer, events = _answer(monkeypatch, **run)
    (cited,) = answer.citations
    assert cited.decision is not None and "[removed: term]" in cited.decision.line
    assert (cited.decision.speaker, cited.decision.decision_maker) == ("Ana [removed: term]",) * 2
    assert "Diaz" not in json.dumps(events)


def test_a_citation_whose_address_holds_a_term_is_left_out_with_its_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _terms(monkeypatch, "redact", "falcon")
    ref = "handbook/falcon.md"
    tools_answer = _hit(source_uri=ref)
    text = f"Deploys freeze on Friday [doc:{ref} § Deploys > Freeze]."
    alone, _ = _answer(monkeypatch, text=text, tools_answer=tools_answer, enabled=False)
    assert [c.ref for c in alone.citations if c.verified] == [ref], "unscreened, it is cited"
    assert alone.support == "supported"
    bag = request_work.RequestWork()
    grades: list[str] = []
    record = ledger_facts.record
    monkeypatch.setattr(ledger_facts, "record", lambda _, state, **f: record(bag, state, **f))
    monkeypatch.setattr(
        metrics, "record_answer_support", lambda *, grade, **_: grades.append(grade)
    )
    with request_work.bind(bag):
        answer, events = _answer(monkeypatch, text=text, tools_answer=tools_answer)
    assert answer.citations == [] and _citations(events) == []
    assert "".join(answer.text) == _text(events) == "Deploys freeze on Friday."
    assert "falcon" not in json.dumps(events)
    # The citation that backed it is not sent, so what is sent claims what nothing backs.
    (checked,) = [e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations"]
    assert answer.support == checked["support"] == "unsupported"
    assert _done(events)["completion"]["outcome"] == "ok_unsupported"
    # The row grades what the model wrote, counted once, and its outcome is what was sent.
    row = request_work_columns(bag)
    assert (row["out_support"], row["out_outcome"]) == ("supported", "ok_unsupported")
    assert grades == ["supported"]


@pytest.mark.parametrize("action", ["redact", "block"])
def test_an_answers_record_keeps_only_the_citations_it_delivered(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """The answer's record (`answer_record.finished_answer`) holds the items of the
    citations the screened answer still carries: none of a withheld answer, nor of a
    citation left out for its address."""
    _terms(monkeypatch, action, "falcon")
    ref = "handbook/falcon.md"

    def tools_answer(name: str, arguments: dict[str, Any]) -> Any:
        found: Any = _hit()(name, arguments)
        if found.get("results"):
            found["results"].append({**found["results"][0], "source_uri": ref})
        return found

    read = AnswerSet(NAMESPACE, (NAMESPACE,), audience=GROUP)
    ticket = runtime.Ticket(ORG, NAMESPACE, "t", 1, "", read, reader_digest="reader")

    def recorded(answer: runtime.Answer) -> list[str]:
        return [c.item_key for c in answer_record.finished_answer(ticket, answer).citations]

    text = f"Deploys freeze on Friday {CITED} [doc:{ref} § Deploys > Freeze]."
    alone, _ = _answer(monkeypatch, text=text, tools_answer=tools_answer, enabled=False)
    assert recorded(alone) == [HIT["source_uri"], ref], "unscreened, it records both"
    answer, _ = _answer(monkeypatch, text=text, tools_answer=tools_answer)
    assert recorded(answer) == ([] if action == "block" else [HIT["source_uri"]])


@pytest.mark.parametrize(
    ("link", "kept"),
    [
        ("https://wiki.example.com/wiki/spaces/ENG/pages/2345678901/Deploy-freeze", True),
        ("https://wiki.example.com/pages/viewpage?pageId=2345678901", True),
        ("https://wiki.example.com/people/ops@example.com", False),
    ],
)
def test_a_citations_link_is_read_by_the_terms_and_the_email_detector_alone(
    monkeypatch: pytest.MonkeyPatch, link: str, kept: bool
) -> None:
    _terms(monkeypatch, "redact", "falcon")
    answer, events = _answer(monkeypatch, tools_answer=_hit(source_link=link))
    assert [c.link for c in answer.citations] == ([link] if kept else [])
    assert [c["link"] for c in _citations(events)] == ([link] if kept else [])
    assert (CITED in _text(events)) is kept


def test_a_citations_locator_numbers_are_read_by_the_card_detector_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _terms(monkeypatch, "redact", "falcon")
    # A page, an offset a phone number's digits would match as text, and a card number.
    locator = {"page": 3, "offset": 1767225600123, "ref": 4111111111111111}
    alone, _ = _answer(monkeypatch, tools_answer=_hit(locator=locator), enabled=False)
    assert [c.origin for c in alone.citations] == [locator], "unscreened, it shows the card"
    answer, events = _answer(monkeypatch, tools_answer=_hit(locator=locator))
    shown = {**locator, "ref": "[removed: card]"}
    assert [c.origin for c in answer.citations] == [c["origin"] for c in _citations(events)]
    assert [c.origin for c in answer.citations] == [shown]


def test_an_answers_namespace_holding_a_term_is_masked_in_all_but_its_echo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _terms(monkeypatch, "redact", "acme")
    coverage = {
        "complete": False,
        "legs": [
            {
                "leg": "knowledge",
                "state": "partial",
                "reason": "fanout_limit",
                "namespaces": [NAMESPACE],
            }
        ],
        "sources": [{"name": "acme-wiki", "kind": "wiki", "state": "behind"}],
        "summary": "",
    }

    def tools_answer(name: str, arguments: dict[str, Any]) -> Any:
        found: Any = _hit()(name, arguments)
        if found.get("results"):
            found["coverage"] = coverage
        return found

    alone, _ = _answer(monkeypatch, tools_answer=tools_answer, enabled=False)
    assert alone.citations and alone.coverage is not None
    assert "acme-wiki" in alone.coverage.summary, "unscreened, the summary names the source"
    answer, events = _answer(monkeypatch, tools_answer=tools_answer)
    assert answer.citations == [] and _citations(events) == []
    assert "".join(answer.text) == "Deploys freeze on Fridays."
    assert answer.coverage is not None
    assert answer.coverage.legs[0].namespaces == ["[removed: term]-handbook"]
    assert [s.name for s in answer.coverage.sources] == ["[removed: term]-wiki"]
    assert "acme" not in answer.coverage.summary
    # The echo a host checks against the namespaces it asked for is not screened.
    cited = next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations")
    assert cited.pop("namespaces_read") == [NAMESPACE]
    assert "acme" not in json.dumps(cited)


def test_a_coverage_link_or_ref_is_read_as_an_address_and_masked_in_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _terms(monkeypatch, "redact", "falcon")
    page = "https://wiki.example.com/pages/viewpage?pageId=2345678901"
    coverage = {
        "complete": False,
        "connect_to_read": [
            {"name": "wiki", "namespace": NAMESPACE, "link": page},
            {"name": "tracker", "namespace": NAMESPACE, "link": "https://falcon.example.com/a"},
        ],
        "recheck_unavailable": ["wiki:2345678901", "falcon:7"],
        "summary": "",
    }

    def tools_answer(name: str, arguments: dict[str, Any]) -> Any:
        found: Any = _hit()(name, arguments)
        if found.get("results"):
            found["coverage"] = coverage
        return found

    answer, _ = _answer(monkeypatch, tools_answer=tools_answer)
    assert answer.coverage is not None
    assert [(n.name, n.link) for n in answer.coverage.connect_to_read] == [
        ("wiki", page),
        ("tracker", "https://[removed: term].example.com/a"),
    ]
    assert answer.coverage.recheck_unavailable == ["wiki:2345678901", "[removed: term]:7"]


# Two live calls, the first's rows holding the term; a chart of each, and a third past the
# answer's two, left out with its title.
TERM_ROWS = _live_call("c1", "T-1", [{"label": "falcon", "value": 1}])
OTHER_ROWS = _live_call("c2", "T-2", [{"label": "hawk", "value": 2}])
BAR = {"mark": "bar", "x": "label", "y": "value"}
CHART_CALLS = [
    (LIVE, {"calls": [{"op": STATUS, "params": {"ticket": t}} for t in ("T-1", "T-2")]}),
    (CHART_TOOL, {**BAR, "receipt": OTHER_ROWS["receipt"]["digest"], "title": "Hawk"}),
    (CHART_TOOL, {**BAR, "receipt": TERM_ROWS["receipt"]["digest"], "title": "Values"}),
    (CHART_TOOL, {**BAR, "receipt": TERM_ROWS["receipt"]["digest"], "title": "Falcon backlog"}),
]


def _live(name: str, arguments: dict[str, Any]) -> Any:
    if name == LIVE:
        return {"request_id": "r", "calls": [TERM_ROWS, OTHER_ROWS], "audience": GROUP}
    return _search(GROUP)(name, arguments)


@pytest.mark.parametrize("action", ["redact", "block"])
def test_a_chart_holding_a_term_is_left_out_and_a_dropped_charts_title_is_masked(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    _terms(monkeypatch, action, "falcon")
    alone, _ = _answer(
        monkeypatch, tools_answer=_live, calls=CHART_CALLS, enabled=False, reads=OFFERED
    )
    assert [c.title for c in alone.charts] == ["Hawk", "Values"]
    assert [d.title for d in alone.charts_dropped] == ["Falcon backlog"]
    answer, events = _answer(monkeypatch, tools_answer=_live, calls=CHART_CALLS, reads=OFFERED)
    charts = [e["chart"] for e in events if isinstance(e, dict) and e.get("object") == "loom.chart"]
    (checked,) = [e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations"]
    if action == "block":
        assert answer.charts == answer.charts_dropped == [] and charts == []
        assert checked["charts_dropped"] == []
    else:
        assert [c.title for c in answer.charts] == [c["title"] for c in charts] == ["Hawk"]
        assert checked["charts_dropped"] == [
            {"title": "[removed: term] backlog", "reason": "too_many_charts"},
            {"title": "Values", "reason": "screened"},
        ]
    assert "falcon" not in json.dumps(events).lower()


# A live call whose one value is a card number that passes the Luhn check, held as a number.
CARD_ROWS = _live_call("c3", "T-3", [{"label": "hawk", "value": 4111111111111111}])
# A live call of counts a phone number's digits would match as text: a timestamp in
# seconds, a byte count and a timestamp in milliseconds.
COUNT_ROWS = _live_call(
    "c4",
    "T-4",
    [
        {"label": "since", "value": 1767225600},
        {"label": "bytes", "value": 54975581388},
        {"label": "at", "value": 1767225600123},
    ],
)


def _charted(
    monkeypatch: pytest.MonkeyPatch, by_ticket: dict[str, dict[str, Any]]
) -> tuple[runtime.Answer, runtime.Answer, list[Any]]:
    """An answer charting the live call of each ticket of `by_ticket`, titled by the
    ticket, for the asker alone and for the group."""

    def live(name: str, arguments: dict[str, Any]) -> Any:
        if name == LIVE:
            return {"request_id": "r", "calls": list(by_ticket.values()), "audience": GROUP}
        return _search(GROUP)(name, arguments)

    calls = [
        (LIVE, {"calls": [{"op": STATUS, "params": {"ticket": t}} for t in by_ticket]}),
        *(
            (CHART_TOOL, {**BAR, "receipt": r["receipt"]["digest"], "title": t})
            for t, r in by_ticket.items()
        ),
    ]
    _terms(monkeypatch, "redact", "falcon")
    alone, _ = _answer(monkeypatch, tools_answer=live, calls=calls, enabled=False, reads=OFFERED)
    assert [c.title for c in alone.charts] == list(by_ticket)
    answer, events = _answer(monkeypatch, tools_answer=live, calls=calls, reads=OFFERED)
    return alone, answer, events


def test_a_chart_whose_numbers_hold_a_card_number_is_left_out_and_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alone, answer, events = _charted(monkeypatch, {"T-3": CARD_ROWS, "T-2": OTHER_ROWS})
    charts = [e["chart"] for e in events if isinstance(e, dict) and e.get("object") == "loom.chart"]
    # The other chart's numbers are unchanged by the screen, so it stays as it was.
    assert [c.title for c in answer.charts] == [c["title"] for c in charts] == ["T-2"]
    assert answer.charts[0] == alone.charts[1]
    (checked,) = [e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations"]
    assert checked["charts_dropped"] == [{"title": "T-3", "reason": "screened"}]


def test_a_chart_of_long_counts_is_kept_in_a_shared_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alone, answer, events = _charted(monkeypatch, {"T-4": COUNT_ROWS})
    assert answer.charts == alone.charts and answer.charts_dropped == []
    assert "[removed:" not in json.dumps(events)


def test_a_withheld_answers_ledger_row_keeps_what_it_searched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: dict[str, Any] = {}
    monkeypatch.setattr(
        ledger_facts, "record", lambda _work, _state, **facts: recorded.update(facts)
    )
    _terms(monkeypatch, "block")
    answer, _ = _answer(monkeypatch, calls=[(SEARCH, {"query": "deploy freeze"})])
    assert answer.screen_withheld == "block" and answer.searched == []
    assert recorded["searched"] == ["all sources"]
    assert recorded["coverage"] is None or "screen" not in recorded["coverage"].withheld


def test_a_screen_that_cannot_run_withholds(monkeypatch: pytest.MonkeyPatch) -> None:
    async def current_terms(org: str) -> Any:
        raise ConnectionError("down")

    monkeypatch.setattr(outbound_screen, "current_terms", current_terms)
    answer, events = _answer(monkeypatch)
    assert "".join(answer.text) == "" and _text(events) == ""
    assert answer.screen_withheld == "unavailable"
    assert _done(events)["screen_withheld"] == "unavailable"
    assert answer.coverage is not None and answer.coverage.withheld.get("screen") == 1


def test_an_answer_to_its_asker_alone_is_not_screened(monkeypatch: pytest.MonkeyPatch) -> None:
    _terms(monkeypatch, "block")
    answer, events = _answer(monkeypatch, audience="", tools_answer=_search(GROUP, echo=""))
    assert TERM in _text(events) and answer.screen_withheld == ""


def test_with_the_screen_off_a_shared_answer_streams_unscreened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _terms(monkeypatch, "block")
    answer, events = _answer(monkeypatch, enabled=False)
    assert TERM in _text(events) and answer.screen_withheld == ""


def test_a_corrected_answer_releases_only_its_corrected_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _terms(monkeypatch, "redact")
    outbound_screen.reset_for_tests()
    first = "Deploys freeze on Mondays [doc:handbook/unread.md]."
    answer, events = run_answer(
        monkeypatch,
        QUESTION,
        agent_model=ScriptedModel([Turn(first), Turn(ANSWER)]),
        tools_answer=_search(GROUP),
        answer_set=AnswerSet(NAMESPACE, (NAMESPACE,), audience=GROUP),
        answer_reach=reach.Reach(org=ORG, audience=reach.parse_audience(GROUP)),
        progress=True,
        options=AskOptions(citation_retry=True),
        outbound_screen_enabled=True,
    )
    retry = next(
        i
        for i, e in enumerate(events)
        if isinstance(e, dict) and e.get("object") == "loom.text_retry"
    )
    assert _text(events[:retry]) == ""
    sent = _text(events)
    assert "Mondays" not in sent and "unread.md" not in sent
    assert TERM not in sent and "[removed: term]" in sent
    assert "".join(answer.text) == sent
    assert [c["verified"] for c in _citations(events)] == [True]
