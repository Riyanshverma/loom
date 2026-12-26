"""An answer that goes beyond its asker hands its model no tool result holding an item its
destination may not read (`server.assistant.domain.sink`): the result is withheld whole,
the model reads how many of its items the destination may not read, the answer's coverage
counts them under `withheld.audience`, and a citation of a withheld item is not verified.
An item the read refined from `labelled` for the destination is withheld as `labelled`. A
content result that does not echo the destination is withheld too, and one that echoes it
with no label, as an op that labels no item answers, is read. A withheld result leaves the
model nothing to read on and widens no later search. A person audience is checked as the
answer's token spells it. An answer to its asker alone checks nothing."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.assistant.api.models import AskOptions
from server.assistant.app import runtime, tools
from server.assistant.app import sink as sink_app
from server.assistant.domain import sink
from server.assistant.domain.answer_set import AnswerSet
from server.assistant.domain.searched import coverage_union
from server.auth import reach
from server.core.errors import BackendUnavailableError
from server.core.ifc import (
    DEFAULT_LABEL,
    INTERNAL,
    ITEM_ACCESS,
    LABELLED,
    PERSONAL,
    PUBLIC,
    UNKNOWN,
    ResultItemLabel,
    result_label,
)
from server.core.read_envelope import LegCoverage, present_coverage
from tests.unit._assistant_script import (
    NAMESPACE,
    ORG,
    Labelled,
    ScriptedModel,
    ToolAnswer,
    Turn,
    run_answer,
    tool_call,
)
from tests.unit.test_assistant_citation_fields import CITED, HIT

SEARCH = "loom_knowledge_search"
GROUP = "group:g"
QUESTION = "When do deploys freeze?"
ANSWER = f"Deploys freeze on Fridays {CITED}."
# The destinations as the sink reads them, in the order of `ADMITS`'s columns.
DESTINATIONS = {
    name: sink_app.destination_of(reach.parse_audience(name))
    for name in ("public", "everyone", GROUP, "user:p")
}
# Whether each destination reads an item of a label: None where the item's namespace
# decides. A label a read for the destination gives (`group:g`, `user:p`) reaches it
# alone; another principal's, or a label this build does not know, reaches none.
ADMITS: dict[str, tuple[bool | None, ...]] = {
    PUBLIC: (True, True, True, True),
    INTERNAL: (False, True, True, True),
    DEFAULT_LABEL: (False, False, None, None),
    "restricted:x": (False, False, None, None),
    LABELLED: (False, False, False, False),
    PERSONAL: (False, False, False, False),
    ITEM_ACCESS: (False, False, False, False),
    UNKNOWN: (False, False, False, False),
    GROUP: (False, False, True, False),
    "user:p": (False, False, False, True),
    "group:h": (False, False, False, False),
    "secret": (False, False, False, False),
    "": (False, False, False, False),
}


def _item(label: str, namespace: str = NAMESPACE, ref: str = "kb://a.md") -> ResultItemLabel:
    return ResultItemLabel(
        ref=ref,
        namespace=namespace,
        source_class="imported",
        audience_label=label,
        machine_authored=False,
    )


@pytest.mark.parametrize(("label", "admits"), ADMITS.items(), ids=[k or "none" for k in ADMITS])
def test_a_label_reaches_a_destination_by_a_closed_order(
    label: str, admits: tuple[bool | None, ...]
) -> None:
    assert tuple(sink.label_admits(label, d) for d in DESTINATIONS.values()) == admits


def test_a_content_result_read_for_another_audience_is_withheld_whole() -> None:
    group = DESTINATIONS[GROUP]
    two = result_label([_item(PUBLIC), _item(PUBLIC, ref="kb://b.md")], 1)
    # Every item it serves, labelled or not, and at least one.
    assert sink.check(two, None, group, content_op=True) == sink.SinkCheck(3, (sink.NO_ECHO,))
    assert sink.check(two, "group:h", group, content_op=True).withheld == 3
    assert sink.check(None, None, group, content_op=True) == sink.SinkCheck(1, (sink.NO_ECHO,))
    # Read for it, each labelled item decides, and an item with no label was read under
    # the token's audience.
    assert sink.check(two, GROUP, group, content_op=True) == sink.ADMITTED
    assert sink.check(None, GROUP, group, content_op=True) == sink.ADMITTED
    # An op that answers no content echoes nothing: its labelled items decide alone.
    personal = result_label([_item(PERSONAL)], 0)
    assert sink.check(personal, None, group, content_op=False) == sink.SinkCheck(1, (PERSONAL,))


def test_an_item_whose_namespace_decides_reaches_a_group_only_where_it_reads() -> None:
    group = DESTINATIONS[GROUP]
    ifc = result_label(
        [
            _item(DEFAULT_LABEL, "docs-a"),
            _item("restricted:docs-b", "docs-b"),
            _item(DEFAULT_LABEL, "docs-a", ref="kb://b.md"),
            _item(INTERNAL, "docs-c"),
        ],
        0,
    )
    assert sink.pending(ifc, group) == ["docs-a", "docs-b"]
    assert sink.pending(ifc, DESTINATIONS["everyone"]) == []
    both = frozenset({"docs-a", "docs-b"})
    assert sink.check(ifc, GROUP, group, content_op=True, allowed=both) == sink.ADMITTED
    one = frozenset({"docs-a"})
    assert sink.check(ifc, GROUP, group, content_op=True, allowed=one) == sink.SinkCheck(
        1, ("restricted",)
    )
    assert sink.check(ifc, GROUP, group, content_op=True) == sink.SinkCheck(
        3, (DEFAULT_LABEL, "restricted", DEFAULT_LABEL)
    )


def test_an_item_the_read_refined_from_labelled_reads_labelled() -> None:
    """The read names a labelled row by the audience the gate read its target for, not by
    every namespace of the row's label, which `_meta.ifc` does not carry."""
    group = DESTINATIONS[GROUP]
    ifc = result_label(
        [
            _item(GROUP, "docs-a"),
            _item(GROUP, "docs-b", ref="kb://b.md"),
            _item(INTERNAL, "docs-a"),
        ],
        0,
    )
    assert sink.check(ifc, GROUP, group, content_op=True) == sink.ADMITTED
    refined = sink.check(ifc, GROUP, group, content_op=True, labelled={"docs-a"})
    assert refined == sink.SinkCheck(1, (LABELLED,))
    # An item that names no namespace may be any of the read's.
    unnamed = result_label([_item(GROUP, "")], 0)
    assert sink.check(unnamed, GROUP, group, content_op=True, labelled={"docs-a"}).withheld == 1
    assert sink.check(unnamed, GROUP, group, content_op=True) == sink.ADMITTED
    # For everyone a refined label reads `internal`, the destination's own target.
    everyone = DESTINATIONS["everyone"]
    internal = result_label([_item(INTERNAL, "docs-a")], 0)
    assert sink.check(internal, "everyone", everyone, content_op=True, labelled={"docs-a"}) == (
        sink.SinkCheck(1, (LABELLED,))
    )


@pytest.mark.parametrize(
    ("label", "counted"),
    [
        (PERSONAL, PERSONAL),
        ("restricted:docs-b", "restricted"),
        ("group:eng", "group"),
        ("user:dana@example.com", "user"),
        ("secret:x", "other"),
        ("secret", "other"),
    ],
)
def test_a_withheld_label_is_counted_without_a_name(label: str, counted: str) -> None:
    assert sink.metric_label(label) == counted


def _search(
    label: str | None, *, echo: str = GROUP, refined: frozenset[str] = frozenset()
) -> ToolAnswer:
    """Each document search answers the deploy hit, labelled `label` (no label for None)
    and echoing `echo` ('' for none), its read having refined `refined` from `labelled`;
    any other read answers nothing, echoing `echo`."""

    def answer(name: str, _arguments: dict[str, Any]) -> dict[str, Any] | Labelled:
        result: dict[str, Any] = {
            "results": [{**HIT, "namespace": NAMESPACE}] if name == SEARCH else []
        }
        if echo:
            result["audience"] = echo
        if name != SEARCH or label is None:
            return result
        ifc = result_label([_item(label, ref=HIT["source_uri"])], 0)
        return Labelled(result, ifc, refined)

    return answer


# A citation of an item the model never read stays unverified: the model plays no
# correction turn.
NO_RETRY = AskOptions(citation_retry=False)


def _answer(
    monkeypatch: pytest.MonkeyPatch,
    tools_answer: ToolAnswer,
    audience: str | reach.Audience = GROUP,
) -> tuple[runtime.Answer, list[Any], ScriptedModel, list[tuple[str, ...]]]:
    """The answer to `QUESTION` going to `audience` ('' for the asker alone), its events,
    its model, and the labels of each result withheld for the audience."""
    counted: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        sink_app.metrics, "record_assistant_sink_withheld", lambda labels: counted.append(labels)
    )
    to = reach.parse_audience(audience) if isinstance(audience, str) else audience
    scripted = ScriptedModel([Turn(ANSWER)])
    answer, events = run_answer(
        monkeypatch,
        QUESTION,
        agent_model=scripted,
        tools_answer=tools_answer,
        answer_set=AnswerSet(NAMESPACE, (NAMESPACE,), audience=to.echo() or ""),
        answer_reach=reach.Reach(org=ORG, audience=to) if to.kind != "self" else None,
        options=NO_RETRY,
    )
    return answer, events, scripted, counted


def _searches(answer: runtime.Answer) -> list[tools.Receipt]:
    assert answer.state is not None
    found = [r for r in answer.state.receipts if r.op == "knowledge.search"]
    assert found
    return found


def _read(scripted: ScriptedModel) -> str:
    """Every tool result the model's last request carried."""
    return "\n".join(str(m["content"]) for m in scripted.requests[-1] if m["role"] == "tool")


def _verified(answer: runtime.Answer) -> list[tuple[str, bool]]:
    return [(c.text, c.verified) for c in answer.citations]


def test_a_result_holding_an_item_the_group_may_not_read_never_reaches_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer, events, scripted, counted = _answer(monkeypatch, _search(PERSONAL))
    searches = _searches(answer)
    for receipt in searches:
        assert (receipt.withheld, receipt.result) == (1, tools.withheld_result(1))
    read = _read(scripted)
    assert json.dumps(tools.withheld_result(1)) in read and HIT["content"] not in read
    assert counted == [(PERSONAL,)] * len(searches)
    # Counted in the coverage, which the summary does not name for the audience.
    assert answer.coverage is not None and not answer.coverage.complete
    assert answer.coverage.withheld == {"audience": len(searches)}
    assert "Withheld" not in answer.coverage.summary
    # The model cites the item it never read: the citation is not verified.
    assert _verified(answer) == [(CITED, False)]
    assert answer.support == "unsupported"
    assert "error" not in events[-1]


def test_a_withheld_result_leaves_nothing_to_read_on_and_widens_no_later_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The withheld search's page and next call are held for no later call, and a wider
    search of the same query keeps every hit it finds: the model read none of the
    withheld search's hits."""
    hits = [{"source_uri": f"kb://acme/{i}.md", "chunk_idx": 0} for i in range(10)]

    def labelled(label: str, served: list[dict[str, Any]]) -> dict[str, Any]:
        return result_label([_item(label, ref=h["source_uri"]) for h in served], 0)

    async def request(self: tools.Tools, _name: str, args: dict[str, Any]) -> tools.LabelledReply:
        served = hits[: args.get("top_k", 5)]
        result = {"results": served, "audience": GROUP}
        if "top_k" in args:
            return result, labelled(PUBLIC, served)
        # The search at the default width serves personal items and names its next page.
        then = {"next": {"tool": SEARCH, "arguments": {"query": "q", "page": "p-1"}}}
        return {**result, "cut": then}, labelled(PERSONAL, served)

    monkeypatch.setattr(tools.Tools, "_request", request)
    native = tools.Tools(ORG, NAMESPACE, "t", "r", destination=reach.parse_audience(GROUP))

    async def searched() -> tuple[tools.CallRecord, tools.CallRecord]:
        first = await tool_call(native, SEARCH, {"query": "q"}, origin="model_tool")
        wider = {"query": "q", "top_k": 10}
        return first, await tool_call(native, SEARCH, wider, origin="model_tool")

    first, wider = asyncio.run(searched())
    assert first.receipt is not None and first.receipt.withheld == 5
    assert first.result == tools.withheld_result(5)
    assert (native.pages, native.handed) == ({}, set())
    assert wider.receipt is not None and wider.receipt.withheld == 0
    assert wider.result == {"results": hits, "audience": GROUP}


def test_a_labelled_row_the_read_refined_for_the_group_never_reaches_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The search read a derived shadow of the namespace for the group and named its row
    by the group: the sink holds it to the label set it cannot see, and withholds it."""
    refined = frozenset({NAMESPACE})
    answer, _, scripted, counted = _answer(monkeypatch, _search(GROUP, refined=refined))
    assert all(r.withheld == 1 for r in _searches(answer))
    assert HIT["content"] not in _read(scripted)
    assert counted and all(labels == (LABELLED,) for labels in counted)
    # The same label from a read that refined nothing from `labelled` is read.
    read, _, scripted, counted = _answer(monkeypatch, _search(GROUP))
    assert all(r.withheld == 0 for r in _searches(read))
    assert HIT["content"] in _read(scripted) and counted == []


def test_a_person_audience_is_checked_as_the_answer_token_spells_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Asked for a person by address, the answer's token names the login handle, which
    each content result read under it echoes and labels by."""
    addressed = reach.Audience("user", name="dana", sent="user:dana@example.com")
    destination = runtime._destination(reach.Reach(org=ORG, audience=addressed))
    assert destination.echo() == "user:dana" and destination.wire() == addressed.wire()
    answer, _, scripted, counted = _answer(
        monkeypatch, _search("user:dana", echo="user:dana"), audience=addressed
    )
    assert all(r.withheld == 0 for r in _searches(answer))
    assert HIT["content"] in _read(scripted) and counted == []
    assert _verified(answer) == [(CITED, True)]


def test_the_same_result_to_the_asker_alone_is_read_unchecked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer, _, scripted, counted = _answer(monkeypatch, _search(PERSONAL, echo=""), audience="")
    assert all(r.withheld == 0 and r.result["results"] for r in _searches(answer))
    assert HIT["content"] in _read(scripted) and counted == []
    assert answer.coverage is None or "audience" not in answer.coverage.withheld
    assert _verified(answer) == [(CITED, True)]


@pytest.mark.parametrize("reads", [True, False])
def test_a_members_item_reaches_the_group_only_in_a_namespace_it_reads(
    monkeypatch: pytest.MonkeyPatch, reads: bool
) -> None:
    asked: list[tuple[str, tuple[str, ...], str]] = []

    async def allows(org: str, namespaces: Any, audience: reach.Audience) -> frozenset[str]:
        asked.append((org, tuple(namespaces), audience.wire()))
        return frozenset(namespaces) if reads else frozenset()

    monkeypatch.setattr(reach, "audience_allows", allows)
    answer, _, _, _ = _answer(monkeypatch, _search(DEFAULT_LABEL))
    assert asked and set(asked) == {(ORG, (NAMESPACE,), GROUP)}
    assert all(r.withheld == (0 if reads else 1) for r in _searches(answer))
    assert _verified(answer) == [(CITED, reads)]


def test_an_audience_reach_that_cannot_be_read_ends_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unread(*_: Any) -> frozenset[str]:
        raise BackendUnavailableError(
            "the namespace directory could not be read; retry shortly",
            operation="audience",
            reason="audience_directory_unread",
            retryable=True,
        )

    monkeypatch.setattr(reach, "audience_allows", unread)
    answer, events, scripted, _ = _answer(monkeypatch, _search(DEFAULT_LABEL))
    assert events[-1]["error"]["reason"] == "tool_failed"
    assert scripted.requests == [] and "".join(answer.text) == ""


@pytest.mark.parametrize(("echo", "withheld"), [(GROUP, 0), ("", 1)])
def test_a_result_with_no_label_is_read_only_when_it_echoes_the_group(
    monkeypatch: pytest.MonkeyPatch, echo: str, withheld: int
) -> None:
    """An op that labels no item answers with the echo alone: its items were read under
    the token's audience. A content result without the echo was not read for it."""
    answer, _, scripted, counted = _answer(monkeypatch, _search(None, echo=echo))
    assert all(r.withheld == withheld for r in _searches(answer))
    assert (HIT["content"] in _read(scripted)) is not withheld
    assert all(labels == (sink.NO_ECHO,) for labels in counted) and bool(counted) is bool(withheld)


def _receipt(op: str, result: dict[str, Any]) -> Any:
    return SimpleNamespace(op=op, result=result, arguments={"query": "q"})


def test_the_coverage_counts_what_the_answer_withheld_for_its_audience() -> None:
    assert coverage_union([]) is None
    alone = coverage_union([], audience_withheld=2, narrowed=True)
    assert alone is not None and alone.withheld == {"audience": 2} and not alone.complete
    leg = LegCoverage(leg="knowledge", state="searched", hits=1)
    block = present_coverage([leg], empty=False, view="summary").model_dump(mode="json")
    searched = _receipt("knowledge.search", {"results": [], "coverage": block})
    whole = coverage_union([searched])
    assert whole is not None and whole.complete and whole.withheld == {}
    joined = coverage_union([searched], audience_withheld=1, narrowed=True)
    assert joined is not None and joined.withheld == {"audience": 1} and not joined.complete
    # The summary of an answer read for an audience names nothing it withheld for it.
    named = coverage_union([searched], audience_withheld=1)
    assert named is not None and "Withheld: 1 not readable by the audience." in named.summary
    assert "Withheld" not in joined.summary and "Withheld" not in alone.summary
