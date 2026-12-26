"""An answer's citations as numbers and source lines, its statements as sentences, and the
lines under it: what it could not back, where it stopped early, what an answer that found
nothing searched and did not, who maintains its sources, and the attachments it did not
read. The abstention and wrap-up lines are the dashboard's, case for case."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fake_loom import FakeLoom
from loom.assistant import AssistantCitation, AssistantCompletion, AssistantNotChecked
from loom.assistant import AssistantUsage as Usage
from loom_chat_app import sources
from loom_chat_app.config import UiConfig
from loom_chat_app.loom_client import AnswerResult, LoomClient
from loom_chat_app.renderer import compose, ir
from loom_chat_app.sources import Numbered

LINES = json.loads(
    (Path(__file__).parents[2] / "tests" / "fixtures" / "abstention_lines.json").read_text(
        encoding="utf-8"
    )
)
FREEZE = AssistantCitation(
    "doc",
    "[doc:deploys.md]",
    True,
    ref="deploys.md",
    title="Deploy handbook",
    link="https://wiki.example.com/deploys",
    date="2026-03-02T09:30:00+00:00",
)
CALENDAR = AssistantCitation("doc", "[doc:calendar.md]", True, ref="calendar.md")
GUESS = AssistantCitation("doc", "[doc:rumours.md]", False, reason="not_read")
UI = UiConfig()
DASHBOARD = UiConfig(
    dashboard_url="https://loom.example.com", docs_base_url="https://docs.example.com/loom"
)


def answer(**fields: Any) -> AnswerResult:
    return AnswerResult(
        **{"text": "", "run_id": "run-1", "outcome": "ok", "citations": ()} | fields
    )


def line(n: Numbered, ui: UiConfig = UI) -> list[ir.Context]:
    return sources.source_lines(n, ui=ui, run_id="run-1", home="handbook")


def texts(blocks: list[Any]) -> list[str]:
    return [ir.plain_blocks((b,)) for b in blocks]


def test_verified_markers_are_numbered_by_first_place() -> None:
    text = (
        "Freezes start Friday [doc:calendar.md] and last the weekend "
        "[doc:deploys.md] [doc:calendar.md]."
    )
    body, numbered = sources.number(text, [FREEZE, CALENDAR])
    assert body == "Freezes start Friday [1] and last the weekend [2] [1]."
    assert numbered == [Numbered(1, CALENDAR), Numbered(2, FREEZE)]


def test_an_unverified_marker_is_removed_and_never_numbered() -> None:
    assert sources.number("Freezes start Friday [doc:rumours.md].", [GUESS]) == (
        "Freezes start Friday.",
        [],
    )


def test_a_citation_the_answer_never_marks_is_not_numbered() -> None:
    assert sources.number("Freezes start Friday.", [FREEZE]) == ("Freezes start Friday.", [])


def test_two_markers_of_one_document_share_its_number_and_a_longer_marker_is_replaced_whole() -> (
    None
):
    section = AssistantCitation("doc", "[doc:deploys.md § Freeze]", True, ref="deploys.md")
    body, numbered = sources.number(
        "Fridays [doc:deploys.md § Freeze], weekends [doc:deploys.md].", [FREEZE, section]
    )
    assert body == "Fridays [1], weekends [1]."
    assert numbered == [Numbered(1, section)]


def _quoted(kind: str, marker: str, quote: str, **fields: Any) -> AssistantCitation:
    """A verified citation of `marker` that ends with `quote`."""
    return AssistantCitation(kind, f'{marker[:-1]} | "{quote}"]', True, quote=quote, **fields)


def test_two_quotes_of_one_memory_version_share_its_number_and_its_line_shows_the_version() -> None:
    first = _quoted(
        "memory", "[memory:freeze@alice@v3]", "Deploys freeze on Friday", ref="freeze@alice"
    )
    second = _quoted(
        "memory", "[memory:freeze@alice@v3]", "until Monday morning", ref="freeze@alice"
    )
    newer = AssistantCitation("memory", "[memory:freeze@alice@v4]", True, ref="freeze@alice")
    body, numbered = sources.number(
        f"Friday {first.text}, Monday {second.text}, now Sunday {newer.text}.",
        [first, second, newer],
    )
    assert body == "Friday [1], Monday [1], now Sunday [2]."
    assert numbered == [Numbered(1, first), Numbered(2, newer)]
    assert texts(line(numbered[0])) == ["[1] Memory freeze@alice, version 3"]


def test_two_quotes_of_one_live_call_share_its_number() -> None:
    first = _quoted("live", "[live:0123456789ab]", "INC-1 open since Monday", source="tickets")
    second = _quoted("live", "[live:0123456789ab]", "INC-2 open since Tuesday", source="tickets")
    other = AssistantCitation("live", "[live:ba9876543210]", True, source="tickets")
    body, numbered = sources.number(
        f"Two open {first.text} {second.text}, one closed {other.text}.", [first, second, other]
    )
    assert body == "Two open [1] [1], one closed [2]."
    assert [n.number for n in numbered] == [1, 2]


CHAT = AssistantCitation(
    "doc",
    "[doc:chat/design/1]",
    True,
    ref="chat/design/1",
    title="#design · thread",
    link="https://chat.example.com/archives/C1/p1",
    date="2026-03-03T23:30:00-02:00",
    discussion="chat",
    topic="#design",
    snippet="The  freeze\nmoves to Thursday.",
)


def test_a_document_and_a_chat_discussion_each_read_as_their_kind() -> None:
    text = "Freezes start Friday [doc:deploys.md], or Thursday [doc:chat/design/1]."
    body, numbered = sources.number(text, [FREEZE, CHAT])
    assert body == "Freezes start Friday [1], or Thursday [2]."
    [doc] = line(numbered[0])
    assert doc == ir.Context(
        (ir.Text("[1] "), ir.Link("Deploy handbook (Mar 2026)", "https://wiki.example.com/deploys"))
    )
    # The day is taken in UTC, and the snippet's white space collapsed.
    [chat] = line(numbered[1])
    assert texts([chat]) == [
        '[2] #design, 4 Mar 2026 — "The freeze moves to Thursday." '
        "(https://chat.example.com/archives/C1/p1)"
    ]


def test_two_markers_of_one_chat_discussion_give_one_line() -> None:
    again = AssistantCitation("doc", "[doc:chat/design/1 § reply]", True, ref="chat/design/1")
    body, numbered = sources.number(
        "A [doc:chat/design/1], B [doc:chat/design/1 § reply].", [CHAT, again]
    )
    assert body == "A [1], B [1]."
    assert [n.number for n in numbered] == [1]


def test_a_chat_discussion_without_a_topic_names_the_title_s_first_part() -> None:
    plain = AssistantCitation(
        "doc", "[doc:c]", True, ref="c", title="#deploys · Friday", discussion="chat", date="x"
    )
    assert texts(line(Numbered(1, plain))) == ["[1] #deploys"]


def test_a_document_with_no_link_links_to_the_library_or_says_it_has_none() -> None:
    linkless = AssistantCitation(
        "doc", "[doc:x]", True, ref="s3://b/notes & plans.md", namespace="team a", title="Notes"
    )
    [library] = line(Numbered(3, linkless), DASHBOARD)
    assert library.inlines[1] == ir.Link(
        "Notes",
        "https://loom.example.com/library?namespace=team+a&doc=s3%3A%2F%2Fb%2Fnotes+%26+plans.md",
    )
    assert texts(line(Numbered(3, linkless))) == ["[3] Notes (no link)"]
    # A link that is not http(s) is never one.
    odd = AssistantCitation("doc", "[doc:x]", True, ref="x", link="javascript:alert(1)")
    assert texts(line(Numbered(1, odd))) == ["[1] x (no link)"]


@pytest.mark.parametrize(
    ("citation", "ui", "shown"),
    [
        (
            AssistantCitation(
                "help",
                "[help:docs/guides/chat-app.md § Rendering]",
                True,
                ref="docs/guides/chat-app.md",
                anchor="rendering",
            ),
            DASHBOARD,
            "[1] Loom docs: docs/guides/chat-app.md "
            "(https://docs.example.com/loom/guides/chat-app/#rendering)",
        ),
        (
            AssistantCitation("help", "[help:docs/index.md]", True, ref="docs/index.md"),
            DASHBOARD,
            "[1] Loom docs: docs/index.md (https://docs.example.com/loom/)",
        ),
        (
            AssistantCitation("help", "[help:docs/index.md]", True, ref="docs/index.md"),
            UI,
            "[1] Loom docs: docs/index.md",
        ),
        (
            AssistantCitation(
                "help", "[help:docs/ops/reindex.md]", True, ref="docs/ops/reindex.md"
            ),
            DASHBOARD,
            "[1] Loom docs: docs/ops/reindex.md (https://docs.example.com/loom/ops/reindex/)",
        ),
        (
            AssistantCitation("help", "[help:docs/ops/index.md]", True, ref="docs/ops/index.md"),
            DASHBOARD,
            "[1] Loom docs: docs/ops/index.md (https://docs.example.com/loom/ops/)",
        ),
        (
            AssistantCitation("memory", "[memory:freeze@alice@v3]", True, ref="freeze@alice"),
            UI,
            "[1] Memory freeze@alice, version 3",
        ),
        (
            AssistantCitation("code", "[code:deploy/freeze.py:42]", True, ref="deploy/freeze.py"),
            UI,
            "[1] deploy/freeze.py:42",
        ),
        (
            AssistantCitation(
                "live",
                "[live:0123456789ab]",
                True,
                source="tickets",
                operation="handbook/tickets/open",
                operation_title="Open incidents",
                fetched_at="2026-03-03T09:30:00+00:00",
            ),
            UI,
            "[1] Open incidents on tickets, fetched 09:30 UTC 3 Mar 2026",
        ),
        (
            AssistantCitation(
                "live",
                "[live:0123456789ab]",
                True,
                source="tickets",
                operation="handbook/tickets/open",
            ),
            UI,
            "[1] handbook/tickets/open on tickets",
        ),
        (AssistantCitation("report", "[report:q3]", True), UI, "[1] [report:q3]"),
    ],
)
def test_each_kind_of_source_reads_its_own_line(
    citation: AssistantCitation, ui: UiConfig, shown: str
) -> None:
    assert texts(line(Numbered(1, citation), ui)) == [shown]


def test_months_come_from_a_fixed_table_in_utc() -> None:
    assert sources.month("2026-03-31T23:30:00-02:00") == "Apr 2026"
    assert sources.day("2026-12-01") == "1 Dec 2026"
    assert sources.month("last spring") == sources.day("") == ""


STATEMENT = "```sql\nSELECT count() FROM docs_oom\n```"
OOM = AssistantCitation(
    "sql",
    STATEMENT,
    True,
    doc_sets=({"name": "oom", "predicate": "out of memory", "documents": 12},),
)


def test_a_statement_reads_as_what_it_counted_and_its_line_names_its_set_and_run() -> None:
    text, numbered = sources.number(f"OOMs doubled [doc:deploys.md]:\n\n{STATEMENT}", [OOM, FREEZE])
    shown = sources.statements(text, numbered, show=False)
    assert shown == 'OOMs doubled [1]:\n\nCounted documents mentioning \\"out of memory\\" \\[2\\]'
    assert "SELECT" not in shown
    assert ir.plain_blocks(tuple(parse(shown))) == (
        'OOMs doubled [1]:\n\nCounted documents mentioning "out of memory" [2]'
    )
    assert texts(line(numbered[1])) == [
        '[2] Query over documents mentioning "out of memory" (12 matched; run run-1)'
    ]


def test_a_statement_over_no_set_reads_as_a_count_of_metadata() -> None:
    meta = AssistantCitation("sql", STATEMENT, True)
    text, numbered = sources.number(STATEMENT, [meta])
    assert ir.plain_blocks(tuple(parse(sources.statements(text, numbered, show=False)))) == (
        "Counted from the indexed documents' metadata [1]"
    )
    assert texts(line(numbered[0])) == [
        "[1] Query over the indexed documents' metadata (run run-1)"
    ]


def test_a_set_no_text_picks_reads_by_its_name() -> None:
    tagged = AssistantCitation(
        "sql", STATEMENT, True, doc_sets=({"name": "incidents", "documents": 4},)
    )
    text, numbered = sources.number(STATEMENT, [tagged])
    assert ir.plain_blocks(tuple(parse(sources.statements(text, numbered, show=False)))) == (
        "Counted documents of the set incidents [1]"
    )
    assert texts(line(numbered[0])) == [
        "[1] Query over the documents of the set incidents (4 matched; run run-1)"
    ]


def test_with_show_statements_the_statement_stays_with_a_comment_line_per_set() -> None:
    text, numbered = sources.number(STATEMENT, [OOM])
    assert sources.statements(text, numbered, show=True) == (
        '```sql\n-- [1] oom: documents mentioning "out of memory" (12 matched)\n'
        "SELECT count() FROM docs_oom\n```"
    )


def test_an_unverified_statement_is_replaced_by_a_line_saying_it_was_left_out() -> None:
    unchecked = AssistantCitation("sql", STATEMENT, False, reason="not run")
    body, numbered = sources.number(f"Signups rose 4%:\n{STATEMENT}\nSo far.", [unchecked])
    assert body == f"Signups rose 4%:\n{sources.UNCHECKED}\nSo far."
    assert numbered == []


def parse(text: str) -> list[ir.Block]:
    from loom_chat_app.renderer import markdown

    return markdown.parse(text, [])


@pytest.mark.parametrize(
    ("support", "numbered", "shown"),
    [
        ("supported", [Numbered(1, FREEZE)], []),
        ("unsupported", [], ["Some statements in this answer cite no source."]),
        (
            "unsupported",
            [Numbered(1, FREEZE)],
            ["Some statements are not backed by the cited sources."],
        ),
        ("unchecked", [], ["Sources not checked."]),
    ],
)
def test_each_support_value_gives_its_line(
    support: str, numbered: list[Numbered], shown: list[str]
) -> None:
    blocks = sources.support_blocks(answer(support=support), numbered, ui=UI, owner=None)
    assert texts(blocks) == shown


def scope(case: dict[str, Any], **fields: Any) -> AnswerResult:
    return answer(
        support="none",
        searched=tuple(case["scope"]["searched"]),
        coverage={"legs": case["scope"]["coverage"]},
        **fields,
    )


@pytest.mark.parametrize("case", LINES["cases"], ids=lambda c: str(c["id"]))
def test_an_answer_that_found_nothing_lists_the_dashboard_s_lines(case: dict[str, Any]) -> None:
    lines = case["lines"]
    expected = ([lines["searched"]] if lines["searched"] else []) + lines["not_searched"]
    assert texts(sources.support_blocks(scope(case), [], ui=UI, owner=None)) == expected


@pytest.mark.parametrize("case", LINES["wrap_up_cases"], ids=lambda c: str(c["id"]))
def test_an_answer_that_wrapped_up_reads_the_dashboard_s_line(case: dict[str, Any]) -> None:
    not_checked = tuple(AssistantNotChecked(n["op"], n["label"]) for n in case["not_checked"])
    wrapped = answer(support="supported", wrapped_up=case["wrapped_up"], not_checked=not_checked)
    expected = [case["line"]] if case["line"] else []
    assert texts(sources.support_blocks(wrapped, [], ui=UI, owner=None)) == expected


def test_an_answer_that_found_nothing_names_its_steward_and_where_to_get_help() -> None:
    [parity] = [c for c in LINES["cases"] if c["id"] == "parity"]
    helped = UiConfig(help_pointer="#help")
    found = sources.support_blocks(scope(parity), [], ui=helped, owner="owner@example.com")
    assert texts(found)[-2:] == ["Maintained by owner@example.com.", "For help: #help."]
    none = sources.support_blocks(scope(parity), [], ui=UI, owner="")
    assert texts(none)[-1] == "No one was notified."


DOC = Numbered(1, AssistantCitation("doc", "[doc:d]", True, ref="s3://b/d.md", namespace="team"))
FOUND = {"found": True, "item": {"steward": "group:ops", "responsible": "", "problem": None}}


async def owner(client: LoomClient, numbered: list[Numbered], **kw: Any) -> str:
    return await sources.owner_line(
        client,
        "member-1@example.com",
        numbered,
        org="acme",
        home="handbook",
        request_id="chat-1",
        **kw,
    )


async def test_the_owner_line_reads_the_first_document_s_steward_acting_for_the_asker(
    fake_loom: FakeLoom, loom_client: LoomClient
) -> None:
    fake_loom.stewards["document"] = {
        "found": True,
        "item": {"steward": "ada@example.com", "responsible": "ada@example.com"},
    }
    assert await owner(loom_client, [DOC]) == "ada@example.com"
    [(body, headers)] = fake_loom.stewardship_asked
    assert body | {"consumer": ""} == {
        "consumer": "",
        "org": "acme",
        "namespace": "team",
        "target_kind": "document",
        "target_key": "s3://b/d.md",
    }
    assert headers["X-Loom-On-Behalf-Of"] == "member-1@example.com"


async def test_with_no_document_steward_the_owner_line_reads_the_namespace_s(
    fake_loom: FakeLoom, loom_client: LoomClient
) -> None:
    fake_loom.stewards["namespace"] = FOUND
    assert await owner(loom_client, []) == "group ops"
    [(body, _)] = fake_loom.stewardship_asked
    assert (body["namespace"], body["target_kind"], body["target_key"]) == (
        "handbook",
        "namespace",
        "",
    )
    # A document with no steward of its own falls back to the namespace's.
    fake_loom.stewardship_asked.clear()
    assert await owner(loom_client, [DOC]) == "group ops"
    assert [b["target_kind"] for b, _ in fake_loom.stewardship_asked] == ["document", "namespace"]
    blocked = {"found": True, "item": {"steward": "ada@example.com", "problem": "inactive"}}
    fake_loom.stewards["document"] = fake_loom.stewards["namespace"] = blocked
    assert await owner(loom_client, [DOC]) == ""


async def test_a_failed_or_slow_steward_read_names_no_one(
    fake_loom: FakeLoom, loom_client: LoomClient
) -> None:
    fake_loom.stewards["namespace"] = FOUND
    fake_loom.stewardship_error = (403, {"code": "FORBIDDEN", "message": "no"})
    assert await owner(loom_client, []) == ""
    fake_loom.stewardship_error = None
    fake_loom.stewardship_delay_s = 0.5
    assert await owner(loom_client, [], timeout_s=0.1) == ""


def test_a_question_s_attachments_are_named_in_the_note() -> None:
    assert texts([sources.attachments_note(["notes.pdf", "chart.png"])]) == [
        "I can't read attachments (notes.pdf, chart.png); paste the text."
    ]
    many = sources.attachments_note([f"{'x' * 90}-{i}" for i in range(12)])
    assert many is not None and ir.plain_blocks((many,)).endswith(", and 2 more); paste the text.")
    assert ("x" * 81) not in ir.plain_blocks((many,))
    assert sources.attachments_note([]) is None


def test_the_cost_footer_says_the_time_and_the_cost_when_known() -> None:
    done = AssistantCompletion(
        0.01234, "reported", 4200, 0, Usage(), 1, 0, "run-1", "m", "chat-1", "ok"
    )
    assert texts([sources.cost_footer(answer(completion=done))]) == [
        "Answered in 4.2 s for $0.0123."
    ]
    unknown = AssistantCompletion(None, "unknown", 4200, 0, Usage(), 1, 0, "run-1", "m", "c", "ok")
    assert texts([sources.cost_footer(answer(completion=unknown))]) == [
        "Answered in 4.2 s; cost unknown."
    ]
    assert sources.cost_footer(answer()) is None


def test_the_tail_runs_support_sources_attachments_trailer_cost_and_buttons() -> None:
    done = AssistantCompletion(0.5, "reported", 1000, 0, Usage(), 1, 0, "run-1", "m", "c", "ok")
    text, numbered = sources.number("Freezes start Friday [doc:deploys.md].", [FREEZE])
    trailer = ir.Context((ir.Text("A chart was left out."),))
    actions = ir.Actions((ir.Button("feedback", "Helpful", "up"),))
    unchecked = answer(text=text, citations=(FREEZE,), support="unchecked", completion=done)
    ui = UiConfig(cost_footer=True)
    body, tail = compose.answer_document(
        unchecked,
        compose.parse(unchecked, text, ui),
        numbered,
        ui=ui,
        home="handbook",
        header=(ir.Paragraph((ir.Text("Asked earlier"),)),),
        files=["notes.pdf"],
        trailer=(trailer,),
        actions=actions,
    )
    assert body[0] == ir.Section(ir.HEADER_BLOCK, (ir.Paragraph((ir.Text("Asked earlier"),)),))
    assert texts(body[1:]) == ["Freezes start Friday [1]."]
    assert [type(b).__name__ for b in tail] == [
        "Context",
        "Section",
        "Context",
        "Context",
        "Context",
        "Actions",
    ]
    assert texts(tail[:1]) == ["Sources not checked."]
    assert tail[1] == ir.Section(
        ir.SOURCES_BLOCK,
        (
            ir.Context((ir.Text("Sources"),)),
            ir.Context(
                (
                    ir.Text("[1] "),
                    ir.Link("Deploy handbook (Mar 2026)", "https://wiki.example.com/deploys"),
                )
            ),
        ),
    )
    assert texts(tail[2:5]) == [
        "I can't read attachments (notes.pdf); paste the text.",
        "A chart was left out.",
        "Answered in 1.0 s for $0.5000.",
    ]
    assert tail[5] == actions
