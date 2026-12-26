"""knowledge.suites.decision_sample action=report without ClickHouse: the figures of each
half and their gate, quote offsets made relative to a turn, the people a settlement or a
figure names, the stored body, and the report over an in-memory task that reads as
`FINAL` does: reviews scored per origin and per source, labelled documents scored
against their settled gold, one report row written, answered as written and read back by
a later `get`, the head, text and edge reads bound a form field of addresses at a time, and
the gauge probe of the reports below the gate with its runbook's query."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch_params
from server.core.decision_origins import RELEASED_DEFAULT_ORIGINS
from server.knowledge.api.models_decision_strata import (
    DecisionSampleInput,
    OriginFigures,
    SourceFigures,
)
from server.knowledge.app import decision_strata as app
from server.knowledge.domain import decision_strata as ds
from server.knowledge.domain import hidden_text
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.store.documents import RevisionHead
from server.memory.app import decision_sample
from server.memory.app.decision_sample import MinedOn, Review
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.domain.review_state import ReviewOutcome, ReviewRecord
from server.memory.store import decision_sample as sample_store
from server.observability import otel_probes
from tests.unit.ch_fake import RecordingCH

ORG, NS, TASK = "acme", "policies", "t1"
T0 = datetime(2027, 4, 1, tzinfo=UTC)
ANA, BO, CY = "ana@example.com", "bo@example.com", "cy@example.com"


def _reviewed(
    outcome: ReviewOutcome = "correct",
    *,
    origin: str = "meeting",
    source: str = "calls",
    stated: Iterable[str] = (),
    corrected: Iterable[str] = (),
) -> ds.Reviewed:
    return ds.Reviewed(origin, source, outcome, frozenset(stated), frozenset(corrected))


def _counts(figs: Mapping[str, ds.Figure]) -> dict[str, tuple[int, int, str]]:
    return {k: (f.hits, f.n, f.state) for k, f in figs.items()}


def _nothing() -> dict[str, dict[str, ds.Figure]]:
    return {o: {k: ds.figure(k, 0, 0) for k in ds.FIGURE_KEYS} for o in ds.STRATUM_ORIGINS}


# --- the precision half ---------------------------------------------------------------------


def test_precision_counts_the_reviewed_decisions_and_the_people_a_review_can_correct() -> None:
    reviewed = [
        _reviewed(stated={"owner", "maker"}),
        _reviewed(stated={"owner"}, corrected={"owner"}),
        _reviewed("wrong", stated={"owner"}),  # a wrong decision says nothing of its people
        _reviewed("pending", stated={"owner"}),  # nor does one nobody reviewed
        _reviewed(origin="chat", source="chat-room"),
        _reviewed(origin="elsewhere"),  # no origin of the stratum
    ]
    figs = ds.precision_figures(reviewed, checked={"owner"})
    assert list(figs) == list(ds.STRATUM_ORIGINS)
    assert list(figs["meeting"]) == list(ds.REVIEWED_KEYS)
    meeting = {k: (f.hits, f.n) for k, f in figs["meeting"].items()}
    assert meeting == {
        "decision_precision": (2, 3),
        "maker_precision": (0, 0),  # outside `checked`: no review can correct it
        "owner_precision": (1, 2),
        "due_precision": (0, 0),
    }
    assert (figs["chat"]["decision_precision"].hits, figs["chat"]["decision_precision"].n) == (
        1,
        1,
    )
    unchecked = ds.precision_figures(reviewed, checked=decision_sample.CHECKED_PEOPLE)
    assert all(unchecked[o][k].n == 0 for o in unchecked for k in ds.PEOPLE_PRECISION.values())


def test_a_figure_over_fewer_than_the_alert_minimum_reads_too_few_and_raises_nothing() -> None:
    few = [_reviewed("wrong")] * (ds.ALERT_MIN_N - 1)
    figs = ds.report_figures(
        few, _nothing(), _nothing(), ("meeting", "chat"), checked=ds.PEOPLE_PRECISION
    )
    assert list(figs) == ["meeting", "chat"]
    assert list(figs["meeting"]) == list(ds.FIGURE_KEYS)
    assert figs["meeting"]["decision_precision"].n == ds.ALERT_MIN_N - 1
    # Recall over no gold reads too_few as well, never fail: a fresh task raises nothing.
    assert {f.state for o in figs.values() for f in o.values()} == {"too_few"}
    assert ds.below_gate(figs) == []


def test_a_people_figure_no_review_can_correct_reads_not_measured_and_never_fails() -> None:
    reviewed = [_reviewed(stated={"maker", "owner"}, corrected={"maker", "owner"})] * 30
    figs = ds.report_figures(reviewed, _nothing(), _nothing(), ("meeting",), checked={"owner"})
    meeting = _counts(figs["meeting"])
    assert meeting["owner_precision"] == (0, 30, "fail")
    assert meeting["maker_precision"] == meeting["due_precision"] == (0, 0, "not_measured")
    assert ds.below_gate(figs) == ["meeting"]
    # `decision.review` corrects no people field yet: however many reviews come in, every
    # people figure reads not_measured, never too_few, and none fails.
    today = ds.report_figures(
        reviewed, _nothing(), _nothing(), ("meeting",), checked=decision_sample.CHECKED_PEOPLE
    )
    assert {k: today["meeting"][k].state for k in ds.PEOPLE_PRECISION.values()} == dict.fromkeys(
        ds.PEOPLE_PRECISION.values(), "not_measured"
    )
    assert ds.below_gate(today) == []


def test_each_figure_comes_from_the_half_that_measures_it() -> None:
    reviewed = [_reviewed()] * 24 + [_reviewed("wrong")] * 6 + [_reviewed(origin="chat")] * 30
    labelled, lineage = _nothing(), _nothing()
    labelled["meeting"]["decision_recall"] = ds.figure("decision_recall", 20, 40)
    labelled["meeting"]["lineage_recall"] = ds.figure("lineage_recall", 40, 40)  # not taken
    lineage["chat"]["lineage_precision"] = ds.figure("lineage_precision", 30, 30)
    lineage["chat"]["decision_recall"] = ds.figure("decision_recall", 0, 40)  # not taken
    figs = ds.report_figures(reviewed, labelled, lineage, ("meeting", "chat"), checked=())
    assert _counts(figs["meeting"])["decision_precision"] == (24, 30, "fail")
    assert _counts(figs["meeting"])["decision_recall"] == (20, 40, "fail")
    assert _counts(figs["meeting"])["lineage_recall"] == (0, 0, "too_few")
    assert _counts(figs["chat"])["decision_precision"] == (30, 30, "pass")
    assert _counts(figs["chat"])["lineage_precision"] == (30, 30, "pass")
    assert _counts(figs["chat"])["decision_recall"] == (0, 0, "too_few")
    assert ds.below_gate(figs) == ["meeting"]


def test_source_figures_count_each_source_apart() -> None:
    reviewed = [_reviewed()] * 30 + [_reviewed("pending")] + [_reviewed(source="wiki")]
    recalled = [("wiki", True), ("wiki", False), ("calls", True)]
    figs = ds.source_figures(reviewed, recalled)
    assert list(figs) == ["calls", "wiki"]
    assert _counts(figs["calls"]) == {
        "decision_precision": (30, 30, "pass"),
        "decision_recall": (1, 1, "too_few"),
    }
    assert _counts(figs["wiki"]) == {
        "decision_precision": (1, 1, "too_few"),
        "decision_recall": (1, 2, "too_few"),
    }
    assert ds.source_figures([_reviewed("pending")], []) == {}


def test_a_correction_changes_the_people_fields_on_the_way_to_the_current_content() -> None:
    def correct(review_id: str, before: str, after: str, *fields: str) -> ReviewRecord:
        return ReviewRecord(
            review_id, "m1", "correct", "decision.review", f"human:{ANA}", T0, False,
            before, after, fields,
        )  # fmt: skip

    records = [
        correct("r1", "a", "b", "owner", "outcome"),
        correct("r2", "b", "c", "due"),
        correct("r3", "a", "x", "decision_maker"),  # a correction the content moved past
    ]
    assert decision_sample.corrected_people(records, current_sha256="c") == {"owner", "due"}
    assert decision_sample.corrected_people(records, current_sha256="b") == {"owner"}
    assert decision_sample.corrected_people(records, current_sha256="a") == frozenset()


# --- quotes and people ----------------------------------------------------------------------


def _turn(n: int, speaker: str, start: int, end: int) -> Turn:
    return Turn(n, speaker, -1, None, None, None, start, end, "", None)


def _turn_map(*turns: Turn) -> TurnMap:
    return TurnMap("meeting", "meeting_transcript", T0, "turn", T0, "", "", (), turns, (), False)


# Three turns of a meeting: the third holds two consecutive cues of one speaker.
TURNS = (_turn(1, "Ana", 0, 15), _turn(2, "Bo", 15, 35), _turn(3, "Ana", 35, 80))


def test_a_quotes_offsets_count_in_the_turn_that_holds_its_start() -> None:
    # Both cues of turn 3 in one quote: one span of the turn, as a label marks it.
    assert ds.revision_span(TURNS, 41, 75) == ds.Span(3, 6, 40)
    assert ds.revision_span(TURNS, 15, 20) == ds.Span(2, 0, 5)
    assert ds.revision_span(TURNS, 70, 120) == ds.Span(3, 35, 45), "clipped at its turn's end"
    assert ds.revision_span(None, 12, 30) == ds.Span(0, 12, 30), "a document's whole text"
    gapped = (_turn(1, "Ana", 0, 10), _turn(2, "Bo", 20, 30))
    assert ds.revision_span(gapped, 12, 18) is None, "no turn holds its start"
    assert ds.revision_span(TURNS, 90, 95) is None
    assert ds.revision_span(TURNS, 5, 5) is None
    assert ds.revision_span(None, -1, 4) is None


SUPPORT = ds.Span(3, 0, 20)


def _gold(
    ref: str,
    item: str = "m1",
    support: ds.Span = SUPPORT,
    *,
    maker: ds.Span | None = None,
    owner: ds.Span | None = None,
) -> ds.GoldDecision:
    return ds.GoldDecision(ref, item, (support,), maker, owner)


def _claim(who: str, second: int, state: ds.ClaimState = "held") -> ds.ClaimRow:
    return ds.ClaimRow(who, state, T0 + timedelta(seconds=second))


def test_labels_marking_both_people_by_other_spans_are_asked_every_name_and_settle() -> None:
    # Ana, the decision maker, named by her turn and by her name; Bo, the owner, likewise.
    mine = [_gold("d1", maker=ds.Span(1), owner=ds.Span(2))]
    theirs = [_gold("x", maker=ds.Span(3, 0, 3), owner=ds.Span(2, 0, 2))]
    names = {
        ("m1", ds.Span(1)): "Ana",
        ("m1", ds.Span(3, 0, 3)): "ana",
        ("m1", ds.Span(2)): "Bo",
        ("m1", ds.Span(2, 0, 2)): "Bo",
    }
    # The owners are asked as well as the makers: the stub that records the spans names
    # everyone alike, so the check after the makers' is reached.
    assert ds.compared_people(mine, theirs) == set(names)
    claims = [_claim(ANA, 0), _claim(BO, 1)]
    labels = {"m1": {ANA: ds.Label(1, tuple(mine)), BO: ds.Label(1, tuple(theirs))}}
    assert ds.settling_people(claims, labels) == set(names)

    def person(item: str, span: ds.Span) -> str:
        return names.get((item, span), "")

    assert ds.settled_set(claims, labels, {}, person=person) == {"m1": tuple(mine)}


def test_a_disputed_set_settles_by_its_third_and_leaves_the_rest_unsettled() -> None:
    claims = [_claim(ANA, 0), _claim(BO, 1), _claim(CY, 2, "adjudicating")]
    labels = {
        "m1": {ANA: ds.Label(1, (_gold("d1"),)), BO: ds.Label(1, ())},
        "m2": {ANA: ds.Label(1, (_gold("d2", "m2"),)), BO: ds.Label(1, (_gold("y", "m2"),))},
        "m3": {ANA: ds.Label(1, (_gold("d3", "m3"),))},  # one label: not settled
    }
    adjudicated = (_gold("z", "m1"),)
    adjudications = {"m1": {CY: ds.Label(1, adjudicated)}}
    # Only the items with two labels or the third's adjudication can settle.
    assert ds.settling_items(claims, labels, adjudications) == {"m1", "m2"}
    settled = ds.settled_set(claims, labels, adjudications, person=lambda i, s: "")
    assert settled == {"m1": adjudicated, "m2": labels["m2"][ANA].decisions}
    # Without the dispute the third holds no seat, and their adjudication counts nothing.
    calm = {k: v for k, v in labels.items() if k != "m1"}
    assert ds.settled_set(claims, calm, adjudications, person=lambda i, s: "") == {
        "m2": labels["m2"][ANA].decisions
    }


def test_the_people_recall_names_are_the_owners_of_paired_decisions_stating_one() -> None:
    item = ds.label_item("m1", origin="meeting", set_id="m1", scope=NS, turns=TURNS, text_chars=0)
    items = {"m1": item}
    gold = [
        _gold("d1", maker=ds.Span(3, 0, 3), owner=ds.Span(2, 0, 2)),
        _gold("d2", ds.Span(1, 0, 5), owner=ds.Span(1)),
    ]
    mined = [
        ds.MinedDecision("k1", "meeting", (("m1", ds.Span(3, 2, 9)),), maker="Ana", owner="Bo"),
        ds.MinedDecision("k2", "meeting", (("m1", ds.Span(1, 0, 3)),)),  # states no owner
    ]
    m = ds.match(items, gold, mined, unchecked=())
    # The maker feeds only a precision figure, which the report takes from the reviews.
    assert ds.recall_people(gold, mined, m) == {("m1", ds.Span(2, 0, 2))}


def test_an_item_that_moved_drifts_under_a_holders_label_and_is_pinned_again_without() -> None:
    s = ds.SetRows("m1", "labelling", items={"m1": _row("item", "m1"), "m2": _row("item", "m2")})
    s.claims = [_claim(ANA, 0)]
    s.labels["m1"][ANA] = ds.Label(1, (_gold("d1"),))
    s.marked["m1"].append((ANA, 3))
    s.labels["m2"][BO] = ds.Label(1, (_gold("d2", "m2"),))  # BO holds no claim
    s.marked["m2"].append((BO, 3))
    assert (s.moved("m1", 4), s.moved("m2", 4)) == ("drifted", "pinned_again")
    assert (s.moved("m1", 3), s.moved("m2", 2)) == ("", "")
    # A holder's label read at another revision than the pinned one drifts it in place.
    s.marked["m2"].append((ANA, 2))
    assert s.moved("m2", 3) == "drifted"
    s.items["m1"]["state"] = "drifted"
    assert s.moved("m1", 5) == ""


# --- the stored body ------------------------------------------------------------------------


def test_a_report_body_holds_every_figure_and_reads_back_as_the_wire_models() -> None:
    figs = ds.report_figures([_reviewed()] * 30, _nothing(), _nothing(), ("meeting",), checked=())
    by_source = ds.source_figures([_reviewed()] * 30, [("calls", False)])
    body = json.loads(ds.report_to_json(figs, by_source, ds.below_gate(figs)))
    assert set(body) == {"figures", "by_source", "below"} and body["below"] == []
    meeting = OriginFigures.model_validate(body["figures"]["meeting"])
    assert meeting.decision_precision.state == "pass"
    assert (meeting.decision_precision.hits, meeting.decision_precision.n) == (30, 30)
    assert meeting.decision_precision.ci_low is not None
    assert meeting.decision_precision.ci_low < 1.0 == meeting.decision_precision.ci_high
    assert (meeting.owner_recall.value, meeting.owner_recall.ci_low) == (None, None)
    calls = SourceFigures.model_validate(body["by_source"]["calls"])
    assert (calls.decision_recall.hits, calls.decision_recall.n) == (0, 1)


# --- the report over a task -----------------------------------------------------------------

RULE = ds.SampleRule(
    origins=("meeting", "chat", "document"),
    precision_per_origin=40,
    documents_per_origin=5,
    linked=False,
    since=datetime(2027, 1, 1, tzinfo=UTC),
    until=datetime(2027, 3, 31, tzinfo=UTC),
    sources=(),
    seed=7,
)
TASK_ROW = {
    "task_id": TASK,
    "row_kind": "task",
    "state": "open",
    "body": ds.rule_to_json(RULE),
    "expires_at": datetime(2027, 9, 28),
}


def _input(action: str, **fields: Any) -> DecisionSampleInput:
    return DecisionSampleInput(org=ORG, namespace=NS, action=action, **fields)


def _row(row_kind: str, item_id: str, **fields: Any) -> dict[str, Any]:
    return {
        "task_id": TASK,
        "row_kind": row_kind,
        "item_id": item_id,
        "labeller": "",
        "item_kind": "labelling",
        "origin": "meeting",
        "item_namespace": NS,
        "source_uri": f"doc://{item_id}",
        "revision": 3,
        "source_name": "calls",
        "set_id": item_id,
        "per_item": 0,
        "memory_id": "",
        "memory_key": "",
        "body": "",
        "state": "",
        "ts": T0,
    } | fields


def _precision(n: int, origin: str, source: str, **fields: Any) -> dict[str, Any]:
    memory_id = f"{origin}-{n:02d}"
    return _row(
        "item",
        f"p-{memory_id}",
        item_kind="precision",
        origin=origin,
        source_name=source,
        set_id=f"p-{memory_id}",
        memory_id=memory_id,
        memory_key=f"decision:{memory_id}",
        body=json.dumps({"maker": True, "owner": False, "due": False}),
        **fields,
    )


def _labelled(
    item: Mapping[str, Any], golds: Mapping[str, Sequence[ds.GoldDecision]]
) -> list[dict[str, Any]]:
    """The claim and label rows of each labeller on an item, each copying its address."""
    rows = []
    for second, (who, decisions) in enumerate(golds.items()):
        mark = {**item, "labeller": who, "state": "", "ts": T0 + timedelta(seconds=second)}
        rows.append(mark | {"row_kind": "claim", "state": "held"})
        body = ds.label_to_json(ds.Label(1, tuple(decisions)))
        rows.append(mark | {"row_kind": "label", "body": body})
    return rows


GONE = RevisionHead(0, 0, 0)


@dataclass
class World:
    rows: list[dict[str, Any]] = field(default_factory=list)
    live: dict[tuple[str, str], RevisionHead] = field(default_factory=dict)
    reviews: dict[tuple[str, str], Review] = field(default_factory=dict)
    maps: dict[tuple[str, str, int], TurnMap] = field(default_factory=dict)
    maps_read: list[tuple[str, str, int]] = field(default_factory=list)
    heads_read: list[str] = field(default_factory=list)
    mined: list[MinedOn] = field(default_factory=list)
    inserted: list[dict[str, Any]] = field(default_factory=list)
    mined_asked: list[tuple[list[str], list[tuple[str, str, int]]]] = field(default_factory=list)
    texts_read: list[list[str]] = field(default_factory=list)
    texts: dict[tuple[str, str], str] = field(default_factory=dict)  # address -> stored text
    hidden: dict[tuple[str, str], str] = field(default_factory=dict)  # address -> hidden_json
    # address -> the revision the text read finds, when a revision landed after the heads
    text_revision: dict[tuple[str, str], int] = field(default_factory=dict)
    hidden_read: list[list[str]] = field(default_factory=list)
    sets_read: int = 0
    progress_read: int = 0
    reports_read: int = 0
    fleet: int = 0

    def add(self, *rows: dict[str, Any], revision: int | None = 3) -> None:
        """Add rows; an item's document is live at `revision` (None: gone)."""
        self.rows += rows
        for r in rows:
            if r["row_kind"] == "item" and revision is not None:
                self.live[(r["item_namespace"], r["source_uri"])] = RevisionHead(revision, 1, 100)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def require_fleet() -> None:
        w.fleet += 1

    async def latest_task(org: str, ns: str) -> dict[str, Any] | None:
        return dict(TASK_ROW) if (org, ns) == (ORG, NS) else None

    async def task(org: str, ns: str, task_id: str) -> dict[str, Any] | None:
        return await latest_task(org, ns) if task_id == TASK else None

    async def task_sets(org: str, ns: str, task_id: str) -> list[dict[str, Any]]:
        assert (org, ns, task_id) == (ORG, NS, TASK)
        w.sets_read += 1
        return [dict(r) for r in w.rows]

    async def insert_rows(rows: Sequence[dict[str, Any]]) -> None:
        w.inserted += [dict(r) for r in rows]

    async def stored_report(org: str, ns: str, task_id: str) -> dict[str, Any] | None:
        w.reports_read += 1
        reports = [r for r in w.inserted if r["row_kind"] == "report"]
        return {"body": reports[-1]["body"], "ts": reports[-1]["ts"]} if reports else None

    async def progress(org: str, ns: str, task_id: str) -> list[dict[str, Any]]:
        assert (org, ns, task_id) == (ORG, NS, TASK)
        w.progress_read += 1
        return [{k: v for k, v in r.items() if k != "body"} for r in w.rows]

    async def revision_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, RevisionHead]:
        w.heads_read.append(ns)
        return {u: w.live[(ns, u)] for u in uris if (ns, u) in w.live}

    async def reviews(org: str, refs: Iterable[tuple[str, str]]) -> dict[Any, Review]:
        return {ref: w.reviews.get(ref, Review("pending")) for ref in refs}

    async def turn_maps_many(org: str, keys: Sequence[tuple[str, str, int]]) -> dict[Any, TurnMap]:
        w.maps_read += keys
        return {k: w.maps[k] for k in keys if k in w.maps}

    async def get_many_by_uris(org: str, ns: str, uris: list[str]) -> list[Any]:
        w.texts_read.append(uris)
        return [
            SimpleNamespace(
                source_uri=u,
                revision=w.text_revision.get((ns, u), w.live.get((ns, u), GONE).revision),
                content=w.texts[(ns, u)],
                hidden_json=w.hidden.get((ns, u), ""),
                hidden_visible=[],
            )
            for u in uris
            if (ns, u) in w.texts
        ]

    async def head_columns(
        org: str, ns: str, uris: list[str], columns: Sequence[str], *, deleted: bool
    ) -> dict[str, dict[str, Any]]:
        assert set(columns) == {"revision", "hidden_json"} and not deleted, "no text is read"
        w.hidden_read.append(uris)
        return {
            u: {"revision": w.live[(ns, u)].revision, "hidden_json": w.hidden.get((ns, u), "")}
            for u in uris
            if (ns, u) in w.live
        }

    async def mined_on_items(
        org: str, namespaces: Sequence[str], items: Sequence[tuple[str, str, int]]
    ) -> list[MinedOn]:
        w.mined_asked.append((list(namespaces), sorted(items)))
        return [d for d in w.mined if d.namespace in namespaces]

    monkeypatch.setattr(app, "require_fleet", require_fleet)
    monkeypatch.setattr(app, "naive_utc_now_ms", lambda: T0.replace(tzinfo=None))
    for name, fake in (
        ("latest_task", latest_task),
        ("task", task),
        ("task_sets", task_sets),
        ("insert_rows", insert_rows),
        ("stored_report", stored_report),
        ("progress", progress),
    ):
        monkeypatch.setattr(app.store, name, fake)
    monkeypatch.setattr(app.documents, "revision_heads", revision_heads)
    monkeypatch.setattr(app.documents, "get_many_by_uris", get_many_by_uris)
    monkeypatch.setattr(app.documents, "head_columns", head_columns)
    monkeypatch.setattr(app, "turn_maps_many", turn_maps_many)
    monkeypatch.setattr(app.decision_sample, "reviews", reviews)
    monkeypatch.setattr(app.decision_sample, "mined_on_items", mined_on_items)
    return w


async def test_a_fresh_task_reports_no_figure_against_the_gate_and_nothing_below(
    world: World,
) -> None:
    world.add(*(_precision(n, "meeting", "calls") for n in range(3)), _row("item", "m1"))
    before = await app.handle_decision_sample(_input("get"))
    assert (before.figures, before.below_gate, before.reported_at) == ({}, [], None)
    assert (world.progress_read, world.reports_read, world.heads_read) == (1, 1, [NS])

    out = await app.handle_decision_sample(_input("report"))
    assert world.fleet == 1
    # The get a report answers with counts from the rows and heads the report read, and
    # with the report row it wrote, not one read back.
    assert (world.sets_read, world.progress_read, world.heads_read) == (1, 1, [NS, NS])
    assert world.reports_read == 1
    assert list(out.figures) == list(RULE.origins)
    # No review corrects a people field yet: those figures are not measured, the rest too few.
    people = set(ds.PEOPLE_PRECISION.values())
    for figs in out.figures.values():
        assert {k: f["state"] for k, f in figs.model_dump().items()} == {
            k: "not_measured" if k in people else "too_few" for k in ds.FIGURE_KEYS
        }
    assert (out.below_gate, out.by_source) == ([], {})
    assert out.reported_at == T0
    assert out.origins["meeting"].precision_drawn == 3
    assert out.origins["meeting"].precision_reviewed == 0
    assert out.public_default_origins == list(RELEASED_DEFAULT_ORIGINS)
    [row] = world.inserted
    assert (row["row_kind"], row["item_id"], row["labeller"]) == ("report", "", "")
    assert (row["task_id"], row["expires_at"]) == (TASK, TASK_ROW["expires_at"])
    assert row["ts"] == T0.replace(tzinfo=None), "the answer gives the row's own time"


async def test_reviews_below_the_gate_raise_their_origin_and_write_only_the_report(
    world: World,
) -> None:
    meeting = [_precision(n, "meeting", "calls") for n in range(30)]
    chat = [_precision(n, "chat", "chat-room") for n in range(30)]
    gone = _precision(30, "meeting", "calls")
    world.add(*meeting, *chat)
    world.add(gone, revision=None)
    for r in meeting[:24] + chat:
        world.reviews[(NS, r["memory_id"])] = Review("correct")
    for r in [*meeting[24:], gone]:
        world.reviews[(NS, r["memory_id"])] = Review("wrong")

    out = await app.handle_decision_sample(_input("report"))
    # A review stands on the decision: the one whose document is gone still counts.
    assert out.figures["meeting"].decision_precision.n == 31
    assert out.figures["meeting"].decision_precision.hits == 24
    assert out.figures["meeting"].decision_precision.state == "fail"
    assert out.figures["chat"].decision_precision.state == "pass"
    # Each mined version stated its maker, which no review can correct: nothing counted.
    maker = out.figures["meeting"].maker_precision
    assert (maker.n, maker.state) == (0, "not_measured")
    assert out.below_gate == ["meeting"]
    assert out.by_source["calls"].decision_precision.state == "fail"
    assert out.by_source["chat-room"].decision_precision.state == "pass"
    assert out.origins["meeting"].precision_reviewed == 31
    assert out.origins["meeting"].left == 1
    assert [r["row_kind"] for r in world.inserted] == ["report"]
    assert json.loads(world.inserted[0]["body"])["below"] == ["meeting"]

    again = await app.handle_decision_sample(_input("get", task_id=TASK))
    assert again.figures == out.figures and again.by_source == out.by_source
    assert (again.below_gate, again.reported_at) == (out.below_gate, out.reported_at)
    assert len(world.inserted) == 1, "a get writes nothing"


async def test_recall_scores_quotes_placed_in_turns_against_the_settled_gold(
    world: World,
) -> None:
    # A meeting labelled alike by two labellers: d1 in turn 3, d2 in turn 2.
    gold = [_gold("d1", support=ds.Span(3, 5, 22)), _gold("d2", support=ds.Span(2, 4, 19))]
    m1 = _row("item", "m1")
    world.add(m1)
    world.rows += _labelled(m1, {ANA: gold, BO: gold})
    world.maps[(NS, "doc://m1", 3)] = _turn_map(*TURNS)
    # A document of its own source, labelled alike: one decision of its whole text.
    plain = [_gold("g1", "f1", ds.Span(0, 10, 30))]
    f1 = _row("item", "f1", origin="document", source_name="files")
    world.add(f1)
    world.rows += _labelled(f1, {ANA: plain, BO: plain})
    # A meeting that moved past its pinned revision under its labellers' labels, and one
    # marked drifted: neither is scored.
    m2, m3 = _row("item", "m2"), _row("item", "m3", state="drifted")
    world.add(m2, revision=4)
    world.add(m3)
    world.rows += _labelled(m2, {ANA: [_gold("e1", "m2")], BO: [_gold("e1", "m2")]})
    world.rows += _labelled(m3, {ANA: [_gold("e2", "m3")], BO: [_gold("e2", "m3")]})
    # A meeting one labeller labelled: it cannot settle, so its turn map is not read.
    m4 = _row("item", "m4")
    world.add(m4)
    world.rows += _labelled(m4, {ANA: [_gold("e3", "m4")]})
    world.maps[(NS, "doc://m4", 3)] = _turn_map(*TURNS)
    # The quotes count in the revision's whole text: 41-55 is 6-20 of turn 3.
    world.mined = [
        MinedOn(NS, "decision:k1", ((NS, "doc://m1", 41, 55),)),
        MinedOn(NS, "decision:k2", ((NS, "doc://m1", 90, 95),)),  # no turn holds it
        MinedOn(NS, "decision:k3", ((NS, "doc://f1", 12, 20),)),
    ]

    out = await app.handle_decision_sample(_input("report"))
    assert sorted(world.maps_read) == [(NS, "doc://f1", 3), (NS, "doc://m1", 3)]
    assert world.mined_asked == [([NS], [(NS, "doc://f1", 3), (NS, "doc://m1", 3)])]
    meeting, document = out.figures["meeting"], out.figures["document"]
    assert (meeting.decision_recall.hits, meeting.decision_recall.n) == (1, 2)
    assert (document.decision_recall.hits, document.decision_recall.n) == (1, 1)
    assert meeting.decision_recall.state == "too_few"
    # One item per set: no pair of items, no lineage figure.
    assert meeting.lineage_recall.n == meeting.lineage_precision.n == 0
    assert (
        out.by_source["calls"].decision_recall.hits,
        out.by_source["calls"].decision_recall.n,
    ) == (1, 2)
    assert out.by_source["files"].decision_recall.n == 1
    assert out.below_gate == []
    assert world.texts_read == [], "the labels agree on every span: no text is read"


def _hidden(text: str, passage: str, reason: str = hidden_text.COMMENT) -> str:
    """`hidden_json` of one passage of `text`."""
    start = text.index(passage)
    span = hidden_text.HiddenSpan(
        hidden_text.passage_sha256(passage), reason, "", start, start + len(passage)
    )
    return hidden_text.spans_json([span], checked=True)


def test_a_revision_hides_passages_when_a_read_leaves_one_out_whoever_shows_it() -> None:
    text = "Ana ships. <!-- draft --> Bo owns it."
    assert ds.hides_passages(_hidden(text, "<!-- draft -->"))
    assert ds.hides_passages(_hidden(text, "<!-- draft -->", hidden_text.HELD))
    # A hidden slide is served, labelled; no spans, or a value that holds none, hide none.
    assert not ds.hides_passages(_hidden(text, "<!-- draft -->", "hidden_slide"))
    assert not ds.hides_passages("")
    assert not ds.hides_passages("[]")
    assert not ds.hides_passages("{not json")


async def test_a_labelled_document_with_a_hidden_passage_counts_in_no_recall_figure(
    world: World,
) -> None:
    # Two documents of one source, each labelled alike with one decision of its whole
    # text. f2 holds an HTML comment: the miner stored its quotes without offsets, so no
    # mined decision quotes it, and its gold is left out rather than counted as missed.
    for item_id in ("f1", "f2"):
        row = _row("item", item_id, origin="document", source_name="files")
        gold = [_gold("g1", item_id, ds.Span(0, 0, 9))]
        world.add(row)
        world.rows += _labelled(row, {ANA: gold, BO: gold})
    world.hidden[(NS, "doc://f2")] = _hidden("Ana ships <!-- x --> it.", "<!-- x -->")
    world.mined = [MinedOn(NS, "decision:k1", ((NS, "doc://f1", 0, 9),))]

    out = await app.handle_decision_sample(_input("report"))
    recall = out.figures["document"].decision_recall
    files = out.by_source["files"].decision_recall
    assert (recall.hits, recall.n) == (files.hits, files.n) == (1, 1)
    assert world.hidden_read == [["doc://f1", "doc://f2"]]
    assert world.mined_asked == [([NS], [(NS, "doc://f1", 3)])]
    assert world.texts_read == [], "the labels agree on every span: no text is read"


async def test_owner_recall_reads_a_gold_owner_from_the_text_its_span_counts(
    world: World,
) -> None:
    # A document marks its owner by characters of its whole text, read in the text a read
    # serves; a meeting marks its owner by characters of turn 2, read at the turn map's
    # offsets in the stored text with any passage a read leaves out blanked.
    doc = "Ship it. Ana owns the rollout."
    at = doc.index("Ana")
    f1 = _row("item", "f1", origin="document", source_name="files")
    m1 = _row("item", "m1")
    golds = {
        f1["item_id"]: [_gold("g1", "f1", ds.Span(0, 0, 8), owner=ds.Span(0, at, at + 3))],
        m1["item_id"]: [_gold("g2", "m1", ds.Span(2, 0, 10), owner=ds.Span(2, 4, 6))],
    }
    for row in (f1, m1):
        world.add(row)
        world.rows += _labelled(row, {ANA: golds[row["item_id"]], BO: golds[row["item_id"]]})
    meeting = "Ana: we ship.\nBo: Bo owns the plan, Ana decides it."
    world.maps[(NS, "doc://m1", 3)] = _turn_map(_turn(1, "Ana", 0, 13), _turn(2, "Bo", 14, 50))
    world.texts |= {(NS, "doc://f1"): doc, (NS, "doc://m1"): meeting}
    world.mined = [
        MinedOn(NS, "decision:k1", ((NS, "doc://f1", 0, 8),), owner="Ana"),
        MinedOn(NS, "decision:k2", ((NS, "doc://m1", 14, 24),), owner="Bo"),
    ]

    out = await app.handle_decision_sample(_input("report"))
    for origin in ("document", "meeting"):
        owner = out.figures[origin].owner_recall
        assert (owner.hits, owner.n) == (1, 1), origin
    assert sorted(u for read in world.texts_read for u in read) == ["doc://f1", "doc://m1"]


def _joined_through_a(
    world: World, a_labels: Mapping[str, Sequence[ds.GoldDecision]] | None = None, **a: Any
) -> None:
    """A set of a1, a document; b1, a meeting; and c1, a chat. b1's and c1's gold point
    `same_as` to a1's, and one mined decision quotes all three; `a` sets a1's row, and
    `a_labels` its labels by labeller, by default two of one decision alike."""
    ad = [ds.GoldDecision("ad", "a1", (ds.Span(0, 0, 9),))]
    golds = {
        "b1": [
            ds.GoldDecision(
                "bd", "b1", (ds.Span(0, 0, 9),), same_as=(ds.Pointer("a1", ds.Span(0, 0, 9)),)
            )
        ],
        "c1": [
            ds.GoldDecision(
                "cd", "c1", (ds.Span(0, 0, 9),), same_as=(ds.Pointer("a1", ds.Span(0, 0, 9)),)
            )
        ],
    }
    revision = a.pop("revision", 3)
    rows = {
        "a1": _row("item", "a1", origin="document", source_name="files", set_id="a1", **a),
        "b1": _row("item", "b1", origin="meeting", set_id="a1"),
        "c1": _row("item", "c1", origin="chat", source_name="chat-room", set_id="a1"),
    }
    for item_id, row in rows.items():
        world.add(row, revision=revision if item_id == "a1" else 3)
        labels = {ANA: ad, BO: ad} if a_labels is None else a_labels
        world.rows += _labelled(
            row, labels if item_id == "a1" else dict.fromkeys((ANA, BO), golds[item_id])
        )
    quotes = tuple((NS, f"doc://{i}", 2, 6) for i in rows)
    world.mined = [MinedOn(NS, "decision:k1", quotes)]


@pytest.mark.parametrize(
    "a",
    [
        pytest.param({}, id="hidden"),
        pytest.param({"state": "drifted"}, id="drifted"),
        pytest.param({"revision": None}, id="gone"),
    ],
)
async def test_an_item_left_out_still_joins_the_items_its_gold_relates(
    world: World, a: dict[str, Any]
) -> None:
    # a1 counts in no figure, hidden, drifted or gone, but its settled gold still joins
    # b1's and c1's: the one mined decision pairs with both and joins them rightly.
    _joined_through_a(world, **a)
    world.hidden[(NS, "doc://a1")] = _hidden("Ship it <!-- x --> now.", "<!-- x -->")

    out = await app.handle_decision_sample(_input("report"))
    for origin in ("meeting", "chat"):
        figs = out.figures[origin]
        assert (figs.decision_recall.hits, figs.decision_recall.n) == (1, 1), origin
        assert (figs.lineage_precision.hits, figs.lineage_precision.n) == (1, 1), origin
        assert (figs.lineage_recall.hits, figs.lineage_recall.n) == (1, 1), origin
    document = out.figures["document"]
    assert document.decision_recall.n == document.lineage_recall.n == 0
    assert world.mined_asked == [([NS], [(NS, "doc://b1", 3), (NS, "doc://c1", 3)])]


@pytest.mark.parametrize("owner", ["", "Bo"], ids=["no owner", "an owner"])
async def test_a_set_with_an_unsettled_item_left_out_counts_in_no_lineage_figure(
    world: World, owner: str
) -> None:
    # a1, hidden, holds one label: it does not settle, so the set is not complete, and
    # whether b1's and c1's gold state one decision is not known: neither counts, rather
    # than the one mined decision pairing with b1's and reading c1's as missed. A mined
    # owner asks no name of the gold it pairs with, none of it counted.
    _joined_through_a(world, a_labels={ANA: [ds.GoldDecision("ad", "a1", (ds.Span(0, 0, 9),))]})
    world.hidden[(NS, "doc://a1")] = _hidden("Ship it <!-- x --> now.", "<!-- x -->")
    world.mined = [replace(d, owner=owner) for d in world.mined]

    out = await app.handle_decision_sample(_input("report"))
    for origin in ("meeting", "chat"):
        figs = out.figures[origin]
        assert figs.lineage_precision.n == figs.lineage_recall.n == 0, origin
        assert (figs.decision_recall.hits, figs.decision_recall.n) == (0, 0), origin
        assert figs.owner_recall.n == 0, origin
    assert world.texts_read == []


async def test_a_unit_of_counted_and_unknown_gold_counts_and_names_only_the_counted(
    world: World,
) -> None:
    # A set of a2, a meeting; b2, a chat with one label; and c2, a document. a2's gold
    # points to b2, still being labelled, and to c2's, so it is unknown while c2's counts,
    # and the two form one unit. A mined decision naming Ana its owner quotes a2 and c2:
    # it pairs with both, c2's gold is recalled with its owner, and a2's counts nowhere,
    # so its owner is never read.
    ad = ds.GoldDecision(
        "ad",
        "a2",
        (ds.Span(0, 0, 9),),
        owner=ds.Span(0, 0, 3),
        same_as=(ds.Pointer("b2", ds.Span(0, 0, 9)), ds.Pointer("c2", ds.Span(0, 0, 9))),
    )
    cd = ds.GoldDecision("cd", "c2", (ds.Span(0, 0, 9),), owner=ds.Span(0, 0, 3))
    bd = ds.GoldDecision("bd", "b2", (ds.Span(0, 0, 9),))
    rows = {
        "a2": _row("item", "a2", origin="meeting", set_id="a2"),
        "b2": _row("item", "b2", origin="chat", source_name="chat-room", set_id="a2"),
        "c2": _row("item", "c2", origin="document", source_name="files", set_id="a2"),
    }
    labels = {"a2": {ANA: [ad], BO: [ad]}, "b2": {ANA: [bd]}, "c2": {ANA: [cd], BO: [cd]}}
    for item_id, row in rows.items():
        world.add(row)
        world.rows += _labelled(row, labels[item_id])
    world.texts[(NS, "doc://a2")] = world.texts[(NS, "doc://c2")] = "Ana ships it."
    quotes = tuple((NS, f"doc://{i}", 2, 6) for i in ("a2", "c2"))
    world.mined = [MinedOn(NS, "decision:k1", quotes, owner="Ana")]

    out = await app.handle_decision_sample(_input("report"))
    document, meeting = out.figures["document"], out.figures["meeting"]
    assert (document.decision_recall.hits, document.decision_recall.n) == (1, 1)
    assert (document.owner_recall.hits, document.owner_recall.n) == (1, 1)
    assert (meeting.decision_recall.hits, meeting.decision_recall.n) == (0, 0)
    assert meeting.owner_recall.n == 0
    assert out.figures["chat"].decision_recall.n == 0
    assert [u for uris in world.texts_read for u in uris] == ["doc://c2"]


async def test_a_settled_item_with_no_item_row_counts_in_no_figure(world: World) -> None:
    # b3's labels agree, but its item row is gone, as a privacy removal leaves a set it
    # took one item of: its gold counts nowhere, and a3 and c3, the rest of its set, count
    # in every figure, c3's gold stating a3's.
    golds = {
        "a3": _gold("ad", "a3"),
        "b3": _gold("bd", "b3"),
        "c3": ds.GoldDecision("cd", "c3", (SUPPORT,), same_as=(ds.Pointer("a3", SUPPORT),)),
    }
    for item_id, gold in golds.items():
        row = _row("item", item_id, set_id="a3")
        if item_id != "b3":
            world.add(row)
        world.rows += _labelled(row, dict.fromkeys((ANA, BO), [gold]))

    meeting = (await app.handle_decision_sample(_input("report"))).figures["meeting"]
    assert (meeting.decision_recall.hits, meeting.decision_recall.n) == (0, 2)
    assert (meeting.lineage_recall.hits, meeting.lineage_recall.n) == (0, 1)


@pytest.mark.parametrize(
    ("a", "settles"),
    [
        pytest.param({}, True, id="hidden, read at its pinned revision"),
        pytest.param({"state": "drifted"}, False, id="drifted"),
        pytest.param({"revision": None}, False, id="gone"),
    ],
)
async def test_a_hub_whose_labels_mark_its_owner_apart_settles_only_by_reading_its_names(
    world: World, a: dict[str, Any], settles: bool
) -> None:
    # a1's two labels mark its owner at the two places its served text names Ana. A hidden
    # a1 is live at its pinned revision: its names are read and it settles, so b1 and c1
    # join through it. A drifted or gone one's are not read: it never settles, and b1's
    # and c1's gold, pointing to it, count in no figure.
    stored, passage = "Ana ships it. <!-- x --> Ana owns it.", "<!-- x -->"
    hidden = _hidden(stored, passage)
    served = hidden_text.served(stored, hidden).text
    at = served.rindex("Ana")
    labels = {
        who: [ds.GoldDecision("ad", "a1", (ds.Span(0, 0, 9),), owner=ds.Span(0, start, start + 3))]
        for who, start in ((ANA, 0), (BO, at))
    }
    _joined_through_a(world, a_labels=labels, **a)
    world.texts[(NS, "doc://a1")] = stored
    world.hidden[(NS, "doc://a1")] = hidden

    out = await app.handle_decision_sample(_input("report"))
    counted = (1, 1) if settles else (0, 0)
    for origin in ("meeting", "chat"):
        figs = out.figures[origin]
        assert (figs.decision_recall.hits, figs.decision_recall.n) == counted, origin
        assert (figs.lineage_recall.hits, figs.lineage_recall.n) == counted, origin
    read = [u for uris in world.texts_read for u in uris]
    assert read == (["doc://a1"] if settles else [])


async def test_a_text_read_at_another_revision_than_the_pinned_one_reads_as_none(
    world: World,
) -> None:
    # f2's document moved to revision 4 after the heads were read at its pinned 3.
    rows = [_row("item", i, origin="document") for i in ("f1", "f2")]
    world.add(*rows)
    world.texts |= {(NS, "doc://f1"): "Ana owns it.", (NS, "doc://f2"): "Bo owns it."}
    world.text_revision[(NS, "doc://f2")] = 4
    assert await app.item_texts(ORG, rows) == {
        (NS, "doc://f1"): ds.ItemText("Ana owns it.", "Ana owns it."),
        (NS, "doc://f2"): ds.NO_TEXT,
    }


async def test_a_mined_decision_quoting_two_sets_is_judged_within_each_apart(
    world: World,
) -> None:
    # Two sets of two linked documents each, every item labelled alike, each set's pair
    # stating one decision; one mined decision quotes all four documents.
    for set_id, (a, b) in {"s1": ("a1", "a2"), "s2": ("b1", "b2")}.items():
        golds = {
            a: [
                ds.GoldDecision(
                    f"{a}d", a, (ds.Span(0, 0, 9),), same_as=(ds.Pointer(b, ds.Span(0, 0, 9)),)
                )
            ],
            b: [ds.GoldDecision(f"{b}d", b, (ds.Span(0, 0, 9),))],
        }
        for item_id, decisions in golds.items():
            item = _row("item", item_id, origin="document", set_id=set_id)
            world.add(item)
            world.rows += _labelled(item, {ANA: decisions, BO: decisions})
    quotes = tuple((NS, f"doc://{i}", 2, 6) for i in ("a1", "a2", "b1", "b2"))
    world.mined = [MinedOn(NS, "decision:k1", quotes)]

    out = await app.handle_decision_sample(_input("report"))
    document = out.figures["document"]
    # Each set's part of the decision pairs with that set's gold decision, so all four
    # gold decisions are found; each set's pair is joined and right, and the pairs across
    # sets are never judged.
    assert (document.decision_recall.hits, document.decision_recall.n) == (4, 4)
    assert (document.lineage_precision.hits, document.lineage_precision.n) == (2, 2)
    assert (document.lineage_recall.hits, document.lineage_recall.n) == (2, 2)


async def test_a_per_item_document_counts_the_decision_mined_in_its_mirror(world: World) -> None:
    # The extractor stores a document's decisions in the document's own namespace: for a
    # per-item document, its mirror.
    mirror, uri = "policies-mirror", "doc://c1#src"
    item = _row(
        "item", "c1", origin="document", source_name="mirrored",
        item_namespace=mirror, source_uri=uri, per_item=1,
    )  # fmt: skip
    world.add(item)
    golds = [ds.GoldDecision("d1", "c1", (ds.Span(0, 0, 9),))]
    world.rows += _labelled(item, {ANA: golds, BO: golds})
    world.mined = [MinedOn(mirror, "decision:k1", ((mirror, uri, 2, 6),))]

    out = await app.handle_decision_sample(_input("report"))
    assert world.mined_asked == [([NS, mirror], [(mirror, uri, 3)])]
    recall = out.figures["document"].decision_recall
    assert (recall.hits, recall.n) == (1, 1)
    answer = out.model_dump_json()
    assert mirror not in answer and uri not in answer


async def test_the_head_and_text_reads_bind_a_form_field_of_addresses_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 2,500 sampled decisions of one namespace, each first said in a document of its own,
    # render past one form field as one list of addresses; another namespace is read apart.
    items = [
        _precision(n, "meeting", "calls", source_uri=f"https://docs.example.com/m/{n:05d}/notes")
        for n in range(2_500)
    ]
    items.append(_row("item", "x1", item_namespace="policies-mirror"))
    uris = sorted(r["source_uri"] for r in items[:-1])
    assert not ch_params.fits(uris)
    asked: list[tuple[str, list[str]]] = []

    async def revision_heads(org: str, ns: str, uris: list[str]) -> dict[str, RevisionHead]:
        asked.append((ns, uris))
        return {u: RevisionHead(3, 1, 100) for u in uris}

    async def get_many_by_uris(org: str, ns: str, uris: list[str]) -> list[Any]:
        asked.append((ns, uris))
        return [
            SimpleNamespace(
                source_uri=u, revision=3, content="text", hidden_json="", hidden_visible=[]
            )
            for u in uris
        ]

    monkeypatch.setattr(app.documents, "revision_heads", revision_heads)
    monkeypatch.setattr(app.documents, "get_many_by_uris", get_many_by_uris)
    for read in (app.item_heads, app.item_texts):
        asked.clear()
        assert (await read(ORG, items)).keys() == {ds.item_address(r) for r in items}
        assert len([ns for ns, _ in asked if ns == NS]) > 1
        assert all(ch_params.fits(part) for _, part in asked)
        assert [u for ns, part in asked if ns == NS for u in part] == uris
        assert [part for ns, part in asked if ns != NS] == [["doc://x1"]]

    # The report's hidden-passage read of 2,500 labelled documents binds alike, beside
    # the heads of every item.
    labelled = [{**r, "item_kind": "labelling"} for r in items[:-1]]
    columns: list[tuple[str, list[str]]] = []

    async def head_columns(
        org: str, ns: str, uris: list[str], cols: Sequence[str], *, deleted: bool
    ) -> dict[str, dict[str, Any]]:
        columns.append((ns, uris))
        return {u: {"revision": 3, "hidden_json": ""} for u in uris}

    monkeypatch.setattr(app.documents, "head_columns", head_columns)
    asked.clear()
    heads, hidden = await app.heads_and_hidden(ORG, [*labelled, items[-1]])
    assert heads.keys() == {ds.item_address(r) for r in items} and hidden == set()
    assert len(columns) > 1 and all(ch_params.fits(part) for _, part in columns)
    assert [u for ns, part in columns if ns == NS for u in part] == uris
    assert [part for ns, part in columns if ns != NS] == [["doc://x1"]]


async def test_a_hidden_passage_leaves_out_only_an_item_at_its_pinned_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each labelled document is pinned at revision 3. Its head (`revision_heads`) and its
    # hidden-passage columns (`head_columns`) are read beside each other; w1's copy is
    # withheld, and p1 is a precision item.
    comment = _hidden("Ship it <!-- x --> now.", "<!-- x -->")
    heads = {"at3": 3, "clean": 3, "past": 4, "past_clean": 4, "landed": 3, "p1": 3}
    columns = {
        "at3": (3, comment),
        "clean": (3, ""),
        "past": (4, comment),
        "past_clean": (4, ""),
        "landed": (4, ""),  # a revision landed between the two reads
    }
    asked: dict[str, list[str]] = {"heads": [], "columns": []}

    async def kept_at(org: str, pairs: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
        return [p for p in pairs if p != (NS, "doc://w1")]

    async def revision_heads(org: str, ns: str, uris: list[str]) -> dict[str, RevisionHead]:
        asked["heads"] += uris
        return {u: RevisionHead(heads[u[6:]], 1, 100) for u in uris if u[6:] in heads}

    async def head_columns(
        org: str, ns: str, uris: list[str], cols: Sequence[str], *, deleted: bool
    ) -> dict[str, dict[str, Any]]:
        asked["columns"] += uris
        return {
            u: {"revision": columns[u[6:]][0], "hidden_json": columns[u[6:]][1]}
            for u in uris
            if u[6:] in columns
        }

    monkeypatch.setattr(app.copy_freshness, "kept_at", kept_at)
    monkeypatch.setattr(app.documents, "revision_heads", revision_heads)
    monkeypatch.setattr(app.documents, "head_columns", head_columns)
    labelled = [_row("item", i) for i in (*columns, "w1")]
    _, hidden = await app.heads_and_hidden(ORG, [*labelled, _precision(1, "meeting", "calls")])
    assert hidden == {(NS, "doc://at3"), (NS, "doc://landed")}
    assert "doc://w1" not in asked["heads"] + asked["columns"], "a withheld copy is not read"
    assert sorted(asked["columns"]) == sorted(f"doc://{i}" for i in columns)


async def test_a_reports_names_are_read_from_the_text_a_read_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A document and a chat each hold a hidden passage, and a third document's copy is
    # withheld. A span of the whole text counts the served text, a span in a turn the
    # stored text with the passage blanked, and the withheld copy is not read.
    def hidden(text: str, passage: str, reason: str) -> str:
        start = text.index(passage)
        span = hidden_text.HiddenSpan(
            hidden_text.passage_sha256(passage), reason, "", start, start + len(passage)
        )
        return hidden_text.spans_json([span], checked=True)

    plain = "Ana ships.\n\nCy, quietly.\n\nAna owns it."
    chat = "Ana: see <!-- draft --> plan\nBo: Ana owns it."
    docs = {
        "doc://f1": (plain, hidden(plain, "Cy, quietly.", "vanish")),
        "doc://c1": (chat, hidden(chat, "<!-- draft -->", "markup_comment")),
        "doc://w1": ("Wes owns it.", ""),
    }
    read: list[str] = []

    async def kept_at(org: str, pairs: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
        return [pair for pair in pairs if pair != (NS, "doc://w1")]

    async def get_many_by_uris(org: str, ns: str, uris: list[str]) -> list[Any]:
        read.extend(uris)
        return [
            SimpleNamespace(
                source_uri=u,
                revision=3,
                content=docs[u][0],
                hidden_json=docs[u][1],
                hidden_visible=[],
            )
            for u in uris
        ]

    monkeypatch.setattr(app.copy_freshness, "kept_at", kept_at)
    monkeypatch.setattr(app.documents, "get_many_by_uris", get_many_by_uris)
    names = app._Names(ORG, {i: _row("item", i) for i in ("f1", "c1", "w1")})
    names.maps = {"c1": _turn_map(_turn(1, "Ana", 0, 28), _turn(2, "Bo", 29, 45))}
    at = len("Ana ships.\n\n")  # the second "Ana" of the served text, "Cy," stored
    asked = [
        ("f1", ds.Span(0, at, at + 3)),
        ("c1", ds.Span(1, 9, 23)),  # the hidden comment
        ("c1", ds.Span(2, 4, 7)),
        ("w1", ds.Span(0, 0, 3)),
    ]
    await names.read(asked)
    assert sorted(read) == ["doc://c1", "doc://f1"], "a withheld copy is not read"
    assert [names(i, span) for i, span in asked] == ["Ana", " " * 14, "Ana", ""]


async def test_a_report_waits_for_the_fleet_before_reading_or_writing_the_tasks_rows(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def behind() -> None:
        raise RuntimeError("rollout_incomplete")

    monkeypatch.setattr(app, "require_fleet", behind)
    world.add(_precision(0, "meeting", "calls"))
    with pytest.raises(RuntimeError):
        await app.handle_decision_sample(_input("report"))
    assert (world.sets_read, world.heads_read, world.mined_asked, world.inserted) == (0, [], [], [])


async def test_with_no_task_a_report_answers_none(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def latest_task(org: str, ns: str) -> None:
        return None

    monkeypatch.setattr(app.store, "latest_task", latest_task)
    out = await app.handle_decision_sample(_input("report"))
    assert (out.state, out.figures, world.inserted) == ("none", {}, [])
    assert out.public_default_origins == list(RELEASED_DEFAULT_ORIGINS)


# --- the mined decisions on labelled documents ----------------------------------------------


async def test_mined_decisions_on_items_keep_located_quotes_and_stated_people(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quotes = [{"text": "we ship", "char_start": 4, "char_end": 11}, {"text": "later"}]
    edges = [
        {"namespace": NS, "memory_key": "decision:k1", "doc_namespace": NS,
         "source_uri": "doc://m1", "quotes": json.dumps(quotes)},
        {"namespace": NS, "memory_key": "decision:k2", "doc_namespace": NS,
         "source_uri": "doc://m1", "quotes": json.dumps([{"text": "no offsets"}])},
    ]  # fmt: skip
    record = {"owner": "Bo", "owner_basis": "stated", "decision_maker": "Ana",
              "decision_maker_basis": "asserted", "due": "2027-05-01", "due_basis": "field"}  # fmt: skip
    asked: list[Any] = []

    async def edges_on_items(
        org: str, namespaces: Sequence[str], items: Sequence[Any]
    ) -> list[Any]:
        asked.append((list(namespaces), list(items)))
        return edges

    async def active_decision_records(org: str, ns: str, keys: list[str]) -> list[Any]:
        return [
            SimpleNamespace(
                memory_key=k, record_json=json.dumps(record), identity=(EXTRACTOR_AGENT, "-", "-")
            )
            for k in keys
        ]

    monkeypatch.setattr(decision_sample, "edges_on_items", edges_on_items)
    monkeypatch.setattr(decision_sample.records, "active_decision_records", active_decision_records)
    found = await decision_sample.mined_on_items(ORG, [NS], [(NS, "doc://m1", 3)])
    assert asked == [([NS], [(NS, "doc://m1", 3)])]
    [k1] = found
    assert (k1.namespace, k1.memory_key, k1.quotes) == (
        NS,
        "decision:k1",
        ((NS, "doc://m1", 4, 11),),
    )
    # Asserted is not stated: the maker is left out.
    assert (k1.maker, k1.owner, str(k1.due)) == ("", "Bo", "2027-05-01")


async def test_the_edge_read_binds_a_form_field_of_items_at_a_time() -> None:
    # 2,500 labelled documents render past one form field as one list of items.
    items = [(NS, f"https://docs.example.com/m/{n:05d}/notes", 3) for n in range(2_500)]
    assert not ch_params.fits(items)

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"source_uri": uri} for _, uri, _ in params["items"]]

    ch = RecordingCH().on("FROM loom.decision_sources", answer)
    rows = await sample_store.edges_on_items(ORG, [NS], items, ch=ch)
    assert len(ch.calls) > 1
    assert all(ch_params.fits(c.params["items"]) for c in ch.calls)
    assert [i for c in ch.calls for i in c.params["items"]] == items
    assert [r["source_uri"] for r in rows] == [uri for _, uri, _ in items]


# --- the gauge ------------------------------------------------------------------------------


def test_the_probe_counts_namespaces_below_the_gate_per_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, Any]] = []

    class _Client:
        def query(self, sql: str, parameters: Any = None, **_: Any) -> SimpleNamespace:
            sent.append((sql, parameters))
            return SimpleNamespace(result_rows=[("meeting", 2)])

    monkeypatch.setattr(otel_probes, "_probe_client", _Client)
    got = otel_probes._probe_decision_strata()
    assert got == {
        "decision_strata_below_gate": [
            (2.0 if o == "meeting" else 0.0, {"origin": o}) for o in ds.STRATUM_ORIGINS
        ]
    }
    [(sql, parameters)] = sent
    assert parameters == {"origins": list(ds.STRATUM_ORIGINS)}
    assert otel_probes.DECISION_STRATA_BELOW in sql


def test_the_runbooks_first_query_is_the_listing_the_probe_counts() -> None:
    page = (Path(__file__).parents[2] / "docs" / "operations" / "alerts.md").read_text()
    section = page.split("\n## LoomDecisionQualityBelowGate\n", 1)[1]
    first = section.split("```sql", 1)[1].split("```", 1)[0]
    assert otel_probes.DECISION_STRATA_BELOW.strip() in first
