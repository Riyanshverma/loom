"""knowledge.suites.decision_label without ClickHouse: two labels' agreement, who a set
seats, settled gold, the label checks and refusals, the person behind the credential, the
task a labeller acts on, and the actions over an in-memory table that reads as `FINAL`
does: claims of whole sets through the caller's own read, a race for the last seat, an
adjudicator who keeps their role, the recheck that releases a set the caller no longer
reads and pins or drifts a moved item behind the erasure fence, labels refused at a
revision they were not read at, pages of a labeller's sets, and precision items reviewed
elsewhere."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError as InputError

from server.core import ch
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    ErasureRunningError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import served_content_sha256
from server.knowledge.api.models_decision_strata import DecisionLabelInput, DecisionLabelOutput
from server.knowledge.app import decision_labels as app
from server.knowledge.app import decision_strata as strata_app
from server.knowledge.app import record_writes
from server.knowledge.app.people import PersonUnresolved
from server.knowledge.domain import decision_strata as ds
from server.knowledge.domain import hidden_text
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.store import decision_strata as strata_store
from server.knowledge.store import documents
from server.knowledge.store.documents import RevisionHead
from server.memory.app import decision_sample
from server.memory.app.decision_sample import Review
from server.memory.domain.review_state import ReviewOutcome, ReviewRecord
from server.memory.store.decision_reviews import RecordsRead

ORG, NS, TASK = "acme", "policies", "t1"
SEED = 4821  # the task's rule's
T0 = datetime(2027, 4, 1, tzinfo=UTC)
ANA, BO, CY = "ana@example.com", "bo@example.com", "cy@example.com"


def _span(turn: int, start: int = -1, end: int = -1) -> ds.Span:
    return ds.Span(turn, start, end)


def _gold(
    ref: str = "d1",
    item: str = "i1",
    support: Sequence[ds.Span] = (ds.Span(1, 0, 10),),
    *,
    maker: ds.Span | None = None,
    owner: ds.Span | None = None,
    due: date | None = None,
    same_as: Sequence[str] = (),
) -> ds.GoldDecision:
    pointers = tuple(ds.Pointer(other, ds.Span(1)) for other in same_as)
    return ds.GoldDecision(ref, item, tuple(support), maker, owner, due, pointers)


# Who each span of item i1 names: turn 2 is Ana's and turn 3 Bo's, characters 0-3 of turn
# 1 read "ana" and characters 10-12 "bo".
NAMES = {
    ("i1", _span(2)): "Ana",
    ("i1", _span(1, 0, 3)): "ana",
    ("i1", _span(3)): "Bo",
    ("i1", _span(1, 10, 12)): "bo",
}


def _person(item: str, span: ds.Span) -> str:
    return NAMES.get((item, span), "")


# --- agreement ------------------------------------------------------------------------------


def test_two_labels_of_the_same_decisions_and_fields_agree_in_any_order() -> None:
    due = date(2027, 5, 1)
    a = [
        _gold("d1", owner=_span(2), due=due, same_as=["l2"]),
        _gold("d2", support=[_span(3, 5, 9)]),
    ]
    b = [
        _gold("x", support=[_span(3, 6, 8)]),
        _gold("y", support=[_span(1, 2, 4)], owner=_span(1, 0, 3), due=due, same_as=["l2"]),
    ]
    assert ds.agree(a, b, person=_person)
    assert ds.agree([], [], person=_person), "two labels of no decision agree"


@pytest.mark.parametrize(
    "other",
    [
        pytest.param([_gold("x")], id="a missing decision"),
        pytest.param([_gold("x", owner=_span(3)), _gold("y", support=[_span(4)])], id="owner"),
        pytest.param(
            [_gold("x", owner=_span(2), same_as=["l3"]), _gold("y", support=[_span(4)])],
            id="same_as items",
        ),
        pytest.param(
            [_gold("x", owner=_span(2), due=date(2027, 5, 2)), _gold("y", support=[_span(4)])],
            id="due",
        ),
        pytest.param([_gold("x", owner=_span(2)), _gold("y", support=[_span(5)])], id="support"),
    ],
)
def test_labels_that_differ_in_a_decision_or_a_field_disagree(other: list[ds.GoldDecision]) -> None:
    mine = [_gold("d1", owner=_span(2)), _gold("d2", support=[_span(4)])]
    assert not ds.agree(mine, other, person=_person)


def test_the_pairing_is_one_to_one_over_every_decision() -> None:
    # d1 overlaps both of b's decisions and d2 only the first: a greedy pairing of d1
    # first would leave d2 alone, and the one-to-one pairing finds the other way.
    a = [_gold("d1", support=[_span(1, 0, 10)]), _gold("d2", support=[_span(1, 1, 3)])]
    b = [_gold("x", support=[_span(1, 0, 4)]), _gold("y", support=[_span(1, 6, 9)])]
    assert ds.agree(a, b, person=_person)
    # Both of a's decisions overlap only x here: one of them stays unpaired.
    c = [_gold("x", support=[_span(1, 0, 10)]), _gold("y", support=[_span(2, 0, 4)])]
    assert not ds.agree(a, c, person=_person)


def test_a_person_is_named_only_where_two_labels_mark_different_spans() -> None:
    same = [_gold("d1", maker=_span(2), owner=_span(2))]
    assert ds.compared_people(same, same) == set()
    other = [_gold("x", maker=_span(1, 0, 3), owner=_span(2))]
    assert ds.compared_people(same, other) == {("i1", _span(2)), ("i1", _span(1, 0, 3))}
    assert ds.agree(same, other, person=_person), "Ana marked by her turn and by her name"
    assert ds.compared_people(same, [*other, _gold("y")]) == set(), "counts differ: no names"


def test_both_people_are_named_where_two_labels_mark_each_at_other_spans() -> None:
    by_turn = [_gold("d1", maker=_span(2), owner=_span(3))]
    by_name = [_gold("x", maker=_span(1, 0, 3), owner=_span(1, 10, 12))]
    assert ds.compared_people(by_turn, by_name) == {
        ("i1", _span(2)),
        ("i1", _span(1, 0, 3)),
        ("i1", _span(3)),
        ("i1", _span(1, 10, 12)),
    }
    assert ds.agree(by_turn, by_name, person=_person), "Ana and Bo, by turn and by name"


# --- seats and settled gold -----------------------------------------------------------------


def _claim(who: str, second: int, state: ds.ClaimState = "held") -> ds.ClaimRow:
    return ds.ClaimRow(who, state, T0 + timedelta(seconds=second))


def test_a_labelling_set_seats_two_and_an_adjudicator_only_while_disputed() -> None:
    rows = [_claim(BO, 2), _claim(ANA, 1), _claim(CY, 3, "adjudicating"), _claim(ANA, 1)]
    assert ds.holders(rows) == (ANA, BO, CY)
    assert ds.holders(rows, role="adjudicating") == (CY,)
    assert ds.claimants(rows, kind="labelling") == (ANA, BO)
    assert ds.claimants(rows, kind="labelling", disputed=True) == (ANA, BO, CY)
    assert ds.claimants(rows, kind="precision", disputed=True) == (ANA,)
    # A labeller's release frees a labeller's seat, which the adjudicator never takes.
    released = [*rows, _claim(BO, 4, "released")]
    assert ds.claimants(released, kind="labelling", disputed=True) == (ANA,)
    refilled = [*released, _claim("dy@example.com", 5)]
    assert ds.claimants(refilled, kind="labelling", disputed=True) == (
        ANA,
        "dy@example.com",
        CY,
    )
    # A release in the instant of a hold wins.
    assert ds.holders([_claim(ANA, 5), _claim(ANA, 5, "released")]) == ()


def test_only_the_two_labellers_labels_count_and_settled_gold_takes_the_adjudication() -> None:
    one, two = ds.Label(1, (_gold("d1"),)), ds.Label(2, (_gold("x", support=[_span(1, 2, 4)]),))
    other = ds.Label(1, (_gold("z", support=[_span(4)]),))
    labels = {ANA: one, BO: two, CY: other}
    effective = ds.effective_labels((ANA, BO, CY), labels)
    assert effective == [(ANA, one), (BO, two)]
    assert ds.settled_gold(effective, None, person=_person) == one.decisions
    disputed = [(ANA, one), (BO, other)]
    assert ds.disputed(disputed, person=_person)
    assert ds.settled_gold(disputed, None, person=_person) is None
    assert ds.settled_gold(disputed, two, person=_person) == two.decisions
    assert ds.settled_gold([(ANA, one)], None, person=_person) is None


@pytest.mark.parametrize(
    ("caller", "effective", "agreed", "adjudicated", "state"),
    [
        (ANA, [], False, False, "claimed"),
        (ANA, [(ANA, None)], False, False, "labelled"),
        (BO, [(ANA, None)], False, False, "claimed"),
        (CY, [(ANA, None), (BO, None)], True, False, "agreed"),
        (ANA, [(ANA, None), (BO, None)], False, False, "needs_adjudication"),
        (ANA, [(ANA, None), (BO, None)], False, True, "adjudicated"),
    ],
)
def test_an_items_state_follows_its_labels(
    caller: str, effective: list[Any], agreed: bool, adjudicated: bool, state: str
) -> None:
    assert ds.label_state(caller, effective, agreed=agreed, adjudicated=adjudicated) == state


def test_a_label_body_holds_its_version_and_references_only() -> None:
    label = ds.Label(3, (_gold("d1", owner=_span(2), due=date(2027, 5, 1), same_as=["l2"]),))
    body = ds.label_to_json(label)
    assert ds.label_from_json(body) == label
    assert set(json.loads(body)) == {"version", "decisions"}
    assert set(json.loads(body)["decisions"][0]) == {
        "ref",
        "item",
        "support",
        "owner",
        "due",
        "same_as",
    }


def _turn(n: int, speaker: str, start: int, end: int) -> Turn:
    return Turn(n, speaker, -1, None, None, None, start, end, "", None)


def _turn_map(*turns: Turn) -> TurnMap:
    return TurnMap("meeting", "meeting_transcript", T0, "turn", T0, "", "", (), turns, (), False)


def test_a_span_names_its_turns_speaker_or_its_own_text() -> None:
    text = "Ana: ship it Friday\nBo: Bo owns it"
    turns = (_turn(1, "Ana", 0, 19), _turn(2, "Bo", 20, 34))
    assert ds.person_named(_span(2), text, turns) == "Bo"
    assert ds.person_named(_span(2, 4, 6), text, turns) == "Bo", "counted in the turn's text"
    assert ds.person_named(_span(2, 4, 99), text, turns) == "Bo owns it", "kept to its turn"
    assert ds.person_named(_span(3), text, turns) == ""
    assert ds.person_named(_span(0, 0, 3), text, None) == "Ana"
    item = ds.label_item("i1", origin="meeting", set_id="i1", scope=NS, turns=turns, text_chars=0)
    assert (item.turn_chars, item.turns) == ((19, 14), True)
    plain = ds.label_item("i2", origin="document", set_id="i1", scope=NS, turns=None, text_chars=40)
    assert (plain.turn_chars, plain.turns) == ((40,), False)


# --- the input ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("decision", "where"),
    [
        ({"ref": "d1", "support": [{"turn": 1}], "text": "we ship"}, ("decisions", 0, "text")),
        ({"ref": "d1", "support": [{"turn": 1, "text": "we"}]}, ("support", 0, "text")),
        (
            {
                "ref": "d1",
                "support": [{"turn": 1}],
                "same_as": [{"item_id": "l2", "span": {"turn": 1}, "text": "x"}],
            },
            ("same_as", 0, "text"),
        ),
    ],
)
def test_a_text_sent_among_the_references_is_refused_by_name(
    decision: dict[str, Any], where: tuple[Any, ...]
) -> None:
    with pytest.raises(InputError) as e:
        DecisionLabelInput(org=ORG, namespace=NS, action="label", decisions=[decision])
    (error,) = e.value.errors()
    assert error["type"] == "extra_forbidden"
    assert tuple(error["loc"][-len(where) :]) == where


def test_the_input_bounds_hold() -> None:
    support = [{"turn": 1}]
    with pytest.raises(InputError):
        DecisionLabelInput(org=ORG, namespace=NS, action="claim", count=11)
    with pytest.raises(InputError):
        DecisionLabelInput(
            org=ORG, namespace=NS, action="label", decisions=[{"ref": "D1", "support": support}]
        )
    with pytest.raises(InputError):
        DecisionLabelInput(
            org=ORG, namespace=NS, action="label", decisions=[{"ref": "d1", "support": []}]
        )
    many = [{"ref": f"d{n}", "support": support} for n in range(51)]
    with pytest.raises(InputError):
        DecisionLabelInput(org=ORG, namespace=NS, action="label", decisions=many)
    read = {f"i{n}": 3 for n in range(9)}
    with pytest.raises(InputError):
        DecisionLabelInput(org=ORG, namespace=NS, action="label", item_id="i1", revisions=read)
    with pytest.raises(InputError):
        DecisionLabelInput(org=ORG, namespace=NS, action="list", limit=51)


@pytest.mark.parametrize("action", ["get", "label", "adjudicate", "release"])
def test_an_item_action_with_no_item_is_refused_naming_the_field(action: str) -> None:
    with pytest.raises(InputError) as e:
        DecisionLabelInput(org=ORG, namespace=NS, action=action)
    (error,) = e.value.errors()
    assert "`item_id` is required" in error["msg"]
    for other in ("list", "claim"):
        assert DecisionLabelInput(org=ORG, namespace=NS, action=other).item_id == ""


# --- the person -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("subject", "folded", "refusal", "reason"),
    [
        ("", "", AuthInsufficientError, "person_required"),
        ("sa:agent-1", "", AuthInsufficientError, "person_required"),
        (ANA, PersonUnresolved("tie", tied=True), AuthInsufficientError, None),
        (ANA, PersonUnresolved("down"), BackendUnavailableError, None),
    ],
)
async def test_a_label_needs_one_person_behind_the_credential(
    monkeypatch: pytest.MonkeyPatch,
    subject: str,
    folded: str | Exception,
    refusal: type[Exception],
    reason: str | None,
) -> None:
    async def folded_person(org: str, who: str) -> str:
        if isinstance(folded, Exception):
            raise folded
        return folded

    monkeypatch.setattr(app, "person_behind", lambda auth: subject)
    monkeypatch.setattr(app, "folded_person", folded_person)
    with pytest.raises(refusal) as e:
        await app.labeller_of(ORG)
    assert getattr(e.value, "extra", {}).get("reason") == reason


async def test_the_labeller_is_the_folded_person(monkeypatch: pytest.MonkeyPatch) -> None:
    async def folded_person(org: str, who: str) -> str:
        return who.lower()

    monkeypatch.setattr(app, "person_behind", lambda auth: "Ana@Example.com")
    monkeypatch.setattr(app, "folded_person", folded_person)
    assert await app.labeller_of(ORG) == ANA


# --- an in-memory table ---------------------------------------------------------------------

_WHO: contextvars.ContextVar[str] = contextvars.ContextVar("who", default=ANA)
_KEY = ("org", "namespace", "task_id", "row_kind", "item_id", "labeller")


def _item_row(
    item_id: str,
    set_id: str = "",
    *,
    kind: str = "labelling",
    per_item: int = 0,
    revision: int = 3,
    origin: str = "meeting",
) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": NS,
        "task_id": TASK,
        "row_kind": "item",
        "item_id": item_id,
        "labeller": "",
        "item_kind": kind,
        "origin": origin,
        "item_namespace": "policies-mirror" if per_item else NS,
        "source_uri": f"doc://{item_id}" + ("#src" if per_item else ""),
        "revision": revision,
        "source_name": "calls",
        "set_id": set_id or item_id,
        "per_item": per_item,
        "memory_id": f"m-{item_id}" if kind == "precision" else "",
        "memory_key": f"decision:{item_id}" if kind == "precision" else "",
        "body": '{"maker":true,"owner":false,"due":false}' if kind == "precision" else "",
        "state": "",
        "actor": "human:owner@example.com",
        "source_class": "observed",
        "agent": "-",
        "user_id": "owner@example.com",
        "session_id": "-",
        "expires_at": datetime(2027, 9, 28),
    }


@dataclass
class World:
    """The table and what the reads around it answer."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    clock: int = 0
    live: dict[tuple[str, str], int] = field(default_factory=dict)  # address -> live revision
    unread: dict[str, set[str]] = field(default_factory=dict)  # labeller -> items they lost
    maps: dict[tuple[str, str, int], TurnMap] = field(default_factory=dict)
    texts: dict[tuple[str, str], str] = field(default_factory=dict)
    hidden: dict[tuple[str, str], str] = field(default_factory=dict)  # address -> hidden_json
    withheld: set[tuple[str, str]] = field(default_factory=set)  # copies the reads withhold
    reviews: dict[tuple[str, str], ReviewOutcome] = field(default_factory=dict)
    statements: list[str] = field(default_factory=list)
    texts_read: list[tuple[str, str]] = field(default_factory=list)
    maps_read: list[tuple[str, str, int]] = field(default_factory=list)
    erasing: set[str] = field(default_factory=set)  # people and namespaces an erasure reaches
    fenced: list[tuple[str, frozenset[str]]] = field(default_factory=list)  # (namespace, people)
    # awaited with each insert's rows before they land, so a case can hold one back
    hold: Callable[[Sequence[Mapping[str, Any]]], Awaitable[None]] | None = None

    def insert(self, rows: Iterable[Mapping[str, Any]]) -> None:
        self.clock += 1
        for r in rows:
            self.rows.append({**r, "ts": T0 + timedelta(seconds=self.clock), "version": self.clock})

    def final(self) -> list[dict[str, Any]]:
        newest: dict[tuple[Any, ...], dict[str, Any]] = {}
        for r in self.rows:
            newest[tuple(r[k] for k in _KEY)] = r
        return list(newest.values())

    def add(self, *rows: dict[str, Any]) -> None:
        self.insert(rows)
        for r in rows:
            self.live[(r["item_namespace"], r["source_uri"])] = r["revision"]

    def purge(self, item_namespace: str, source_uri: str, below: int) -> None:
        """A privacy removal of the address's revisions below `below`: every row version
        pinned to one of them goes, as the keyed delete takes it."""
        self.rows = [
            r
            for r in self.rows
            if (r["item_namespace"], r["source_uri"]) != (item_namespace, source_uri)
            or r["revision"] >= below
        ]

    def pinned(self, *items: str) -> dict[str, int]:
        """The revision each of `items` the table holds is pinned at."""
        return {r["item_id"]: r["revision"] for r in self.of("item") if r["item_id"] in items}

    def of(self, row_kind: str, item_id: str = "", labeller: str = "") -> list[dict[str, Any]]:
        return [
            r
            for r in self.final()
            if r["row_kind"] == row_kind
            and (not item_id or r["item_id"] == item_id)
            and (not labeller or r["labeller"] == labeller)
        ]

    def task(self, state: str = "open", task_id: str = TASK, seconds: int = 0) -> dict[str, Any]:
        rule = ds.SampleRule(("meeting",), 0, 2, True, T0, T0 + timedelta(30), (), SEED)
        row = _item_row("") | {
            "task_id": task_id,
            "row_kind": "task",
            "item_kind": "",
            "body": ds.rule_to_json(rule),
            "state": state,
            "expires_at": datetime(2027, 9, 28) + timedelta(seconds=seconds),
        }
        self.insert([row])
        return row


# The case's table, so a label sends the revisions a client's `get` read.
_TABLE: dict[str, World] = {}


def _scope(r: Mapping[str, Any], org: str, ns: str, task_id: str) -> bool:
    return (r["org"], r["namespace"], r["task_id"]) == (org, ns, task_id)


def _place(set_id: str, labeller: str, seed: int = SEED) -> int:
    """A set's place in a labeller's hash order of the task's seed."""
    return int(hashlib.sha256(f"{seed}/{set_id}/{labeller}".encode()).hexdigest()[:8], 16)


_SET_KINDS = ("item", "claim", "label", "adjudication")


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def turn() -> None:
        await asyncio.sleep(0)  # so concurrent calls interleave at every statement

    async def insert_rows(rows: Sequence[dict[str, Any]]) -> None:
        w.statements.append("insert")
        await turn()
        if w.hold is not None:
            await w.hold(rows)
        w.insert(rows)

    async def set_rows(org: str, ns: str, task_id: str, sets: Sequence[str]) -> list[dict]:
        w.statements.append("set_rows")
        await turn()
        return [
            dict(r)
            for r in w.final()
            if _scope(r, org, ns, task_id) and r["row_kind"] in _SET_KINDS and r["set_id"] in sets
        ]

    async def item_set_rows(org: str, ns: str, task_id: str, item_id: str) -> list[dict]:
        found = [r["set_id"] for r in w.of("item", item_id) if _scope(r, org, ns, task_id)]
        return await set_rows(org, ns, task_id, found)

    async def held_by(
        org: str, ns: str, task_id: str, labeller: str, kind: str, *, after: str, limit: int
    ) -> list[str]:
        w.statements.append("held_by")
        held = {
            r["set_id"]
            for r in w.of("claim", labeller=labeller)
            if r["state"] in ("held", "adjudicating") and r["item_kind"] == kind
        }
        return sorted(s for s in held if s > after)[:limit]

    async def claim_scan(
        org: str, ns: str, task_id: str, *, kind: str, labeller: str, seed: int
    ) -> list[dict]:
        w.statements.append("claim_scan")
        await turn()
        return [
            dict(r) | {"h": _place(r["set_id"], labeller, seed)}
            for r in w.final()
            if _scope(r, org, ns, task_id)
            and r["row_kind"] in ("item", "claim")
            and r["item_kind"] == kind
        ]

    async def task(org: str, ns: str, task_id: str) -> dict | None:
        w.statements.append("task")
        rows = [r for r in w.of("task") if r["task_id"] == task_id and r["namespace"] == ns]
        return rows[0] if rows else None

    async def latest_task(org: str, ns: str) -> dict | None:
        w.statements.append("latest_task")
        rows = sorted(
            (r for r in w.of("task") if r["namespace"] == ns),
            key=lambda r: (r["state"] == "open", r["expires_at"]),
        )
        return rows[-1] if rows else None

    async def admitted(org: str, ns: str, items: Sequence[Mapping[str, Any]]) -> set[str]:
        lost = w.unread.get(_WHO.get(), set())
        return {str(r["item_id"]) for r in items if r["item_id"] not in lost}

    async def live_heads(org: str, at: Iterable[tuple[str, str]]) -> dict:
        return {a: RevisionHead(w.live[a], 1, 100) for a in at if a in w.live}

    async def turn_maps_many(org: str, keys: Sequence[tuple[str, str, int]]) -> dict:
        w.maps_read += keys
        return {k: w.maps[k] for k in keys if k in w.maps}

    async def kept_at(org: str, pairs: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
        return [pair for pair in pairs if pair not in w.withheld]

    async def get_many_by_uris(org: str, ns: str, uris: list[str]) -> list[Any]:
        w.texts_read += [(ns, u) for u in uris]
        return [
            SimpleNamespace(
                namespace=ns,
                source_uri=u,
                revision=w.live.get((ns, u), 0),
                content=w.texts[(ns, u)],
                hidden_json=w.hidden.get((ns, u), ""),
                hidden_visible=[],
            )
            for u in uris
            if (ns, u) in w.texts
        ]

    async def reviews(org: str, refs: Iterable[tuple[str, str]]) -> dict:
        return {ref: Review(w.reviews.get(ref, "pending")) for ref in refs}

    async def require_fleet() -> None:
        w.statements.append("fleet")

    async def labeller_of(org: str) -> str:
        return _WHO.get()

    @asynccontextmanager
    async def claim(name: str) -> AsyncIterator[bool]:
        yield True

    async def refuse_erased(org: str, ns: str, started_s: int, people: set[str]) -> None:
        w.fenced.append((ns, frozenset(people)))
        if w.erasing & {ns, *people}:
            raise ErasureRunningError("an erasure reaching this record is running")

    for name, fake in {
        "insert_rows": insert_rows,
        "set_rows": set_rows,
        "item_set_rows": item_set_rows,
        "held_by": held_by,
        "claim_scan": claim_scan,
        "task": task,
        "latest_task": latest_task,
    }.items():
        monkeypatch.setattr(app.store, name, fake)
    monkeypatch.setattr(app, "admitted", admitted)
    monkeypatch.setattr(strata_app, "live_heads", live_heads)
    monkeypatch.setattr(app, "turn_maps_many", turn_maps_many)
    monkeypatch.setattr(app.decision_sample, "reviews", reviews)
    monkeypatch.setattr(app, "require_fleet", require_fleet)
    monkeypatch.setattr(app, "labeller_of", labeller_of)
    monkeypatch.setattr(strata_app.copy_freshness, "kept_at", kept_at)
    monkeypatch.setattr(documents, "get_many_by_uris", get_many_by_uris)
    monkeypatch.setattr(record_writes, "claim", claim)
    monkeypatch.setattr(record_writes, "refuse_erased", refuse_erased)
    monkeypatch.setitem(_TABLE, "world", w)
    w.task()
    return w


async def _call(who: str, action: str, **fields: Any) -> DecisionLabelOutput:
    """The op as `who` calls it. A label or adjudication that names no `revisions` sends
    the ones its item and the items its pointers name are pinned at, as a client's `get`
    of them read them."""
    _WHO.set(who)
    if action in ("label", "adjudicate") and "revisions" not in fields:
        pointed = (p["item_id"] for d in fields.get("decisions", ()) for p in d.get("same_as", ()))
        fields["revisions"] = _TABLE["world"].pinned(fields.get("item_id", ""), *pointed)
    return await app.handle_decision_label(
        DecisionLabelInput(org=ORG, namespace=NS, action=action, **fields)
    )


def _decision(ref: str = "d1", turn: int = 1, **fields: Any) -> dict[str, Any]:
    return {"ref": ref, "support": [{"turn": turn}], **fields}


async def _refused(who: str, action: str, **fields: Any) -> tuple[type[Exception], Any]:
    with pytest.raises(Exception) as e:
        await _call(who, action, **fields)
    return type(e.value), getattr(e.value, "extra", {}).get("reason")


def _states(out: DecisionLabelOutput) -> dict[str, str]:
    return {i.item_id: i.state for i in out.items}


# --- the task -------------------------------------------------------------------------------

_ACTIONS = ("claim", "get", "label", "adjudicate", "release")


async def test_every_action_waits_for_the_fleet_before_any_statement(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def behind() -> None:
        raise OverloadedError("not yet", retry_after_s=30, reason="rollout_incomplete")

    monkeypatch.setattr(app, "require_fleet", behind)
    for action in ("list", *_ACTIONS):
        assert await _refused(ANA, action, item_id="i1") == (OverloadedError, "rollout_incomplete")
    assert world.statements == []


async def test_a_labeller_finds_the_open_task_with_no_task_id(world: World) -> None:
    out = await _call(ANA, "list")
    assert (out.task_id, out.task_state, out.items) == (TASK, "open", [])


async def test_with_no_open_task_list_answers_none_and_every_other_action_is_refused(
    world: World,
) -> None:
    world.rows.clear()
    assert (await _call(ANA, "list")).task_state == "none"
    for action in _ACTIONS:
        assert await _refused(ANA, action, item_id="i1") == (PreconditionFailedError, "task_closed")
    world.task(state="closed")
    out = await _call(ANA, "list")
    assert (out.task_id, out.task_state) == ("", "none"), "a closed task is no open task"
    named = await _call(ANA, "list", task_id=TASK)
    assert (named.task_id, named.task_state, named.items) == (TASK, "closed", [])
    for action in _ACTIONS:
        refused = await _refused(ANA, action, task_id=TASK, item_id="i1")
        assert refused == (PreconditionFailedError, "task_closed")
    for action in ("list", *_ACTIONS):
        assert await _refused(ANA, action, task_id="t9", item_id="i1") == (NotFoundError, None)
    assert "insert" not in world.statements


# --- claims ---------------------------------------------------------------------------------


async def test_two_labellers_agree_on_one_item_and_a_third_adjudicates_the_other(
    world: World,
) -> None:
    world.add(_item_row("i1"), _item_row("i2"))
    for item in ("i1", "i2"):
        world.maps[(NS, f"doc://{item}", 3)] = _turn_map(
            _turn(1, "Ana", 0, 9), _turn(2, "Bo", 10, 19)
        )
    for who in (ANA, BO):
        claimed = await _call(who, "claim")
        assert _states(claimed) == {"i1": "claimed", "i2": "claimed"}
        assert not claimed.none_left
    assert (await _call(CY, "claim")).none_left, "two labellers seat every set"
    assert world.of("claim", labeller=CY) == []

    await _call(ANA, "label", item_id="i1", decisions=[_decision()])
    assert _states(await _call(ANA, "get", item_id="i1")) == {"i1": "labelled"}
    assert _states(await _call(BO, "get", item_id="i1")) == {"i1": "claimed"}
    await _call(BO, "label", item_id="i1", decisions=[_decision("x")])
    await _call(ANA, "label", item_id="i2", decisions=[_decision(turn=1)])
    await _call(BO, "label", item_id="i2", decisions=[_decision(turn=2)])
    assert _states(await _call(ANA, "list")) == {"i1": "agreed", "i2": "needs_adjudication"}

    claimed = await _call(CY, "claim")
    assert _states(claimed) == {"i2": "needs_adjudication"}, "a third seat only to adjudicate"
    assert [r["state"] for r in world.of("claim", labeller=CY)] == ["adjudicating"]
    (seen,) = (await _call(CY, "get", item_id="i2")).items
    assert (seen.label, seen.label_version, len(seen.other_labels)) == ([], 0, 2)
    assert {i.support[0].turn for labels in seen.other_labels for i in labels} == {1, 2}
    (own,) = (await _call(ANA, "get", item_id="i2")).items
    assert own.other_labels == [] and own.label[0].support[0].turn == 1

    assert await _refused(CY, "label", item_id="i2", decisions=[]) == (
        AuthInsufficientError,
        "not_assigned",
    )
    assert await _refused(ANA, "adjudicate", item_id="i2", decisions=[]) == (
        AuthInsufficientError,
        "not_assigned",
    )
    done = await _call(CY, "adjudicate", item_id="i2", decisions=[_decision(turn=2)])
    assert (done.items[0].state, done.items[0].label_version) == ("adjudicated", 1)
    assert _states(await _call(BO, "list")) == {"i1": "agreed", "i2": "adjudicated"}


async def test_a_get_shows_references_and_no_decision(world: World) -> None:
    world.add(_item_row("i1"))
    world.maps[(NS, "doc://i1", 3)] = _turn_map(_turn(1, "Ana", 0, 10), _turn(2, "Bo", 11, 20))
    await _call(ANA, "claim")
    (item,) = (await _call(ANA, "get", item_id="i1")).items
    assert set(item.model_dump()) == {
        "item_id",
        "item_kind",
        "origin",
        "namespace",
        "access",
        "source_uri",
        "revision",
        "set_id",
        "memory_id",
        "memory_key",
        "state",
        "turns",
        "label",
        "label_version",
        "other_labels",
    }
    assert (item.namespace, item.access, item.turns, item.memory_id) == (NS, "namespace", 2, "")


async def test_three_claims_for_the_last_seat_seat_two_each_holding_the_whole_set(
    world: World,
) -> None:
    world.add(_item_row("s1"), _item_row("l2", "s1"), _item_row("l3", "s1"))

    async def claim(who: str) -> DecisionLabelOutput:
        return await _call(who, "claim", count=1)

    outs = await asyncio.gather(claim(ANA), claim(BO), claim(CY))
    seated = [who for who, out in zip((ANA, BO, CY), outs, strict=True) if out.items]
    assert len(seated) == 2
    for who in seated:
        held = {r["item_id"] for r in world.of("claim", labeller=who) if r["state"] == "held"}
        assert held == {"s1", "l2", "l3"}
    (left,) = {ANA, BO, CY} - set(seated)
    assert {r["state"] for r in world.of("claim", labeller=left)} == {"released"}
    assert {r["set_id"] for r in world.of("claim")} == {"s1"}

    await _call(seated[0], "release", item_id="l2")
    assert {r["state"] for r in world.of("claim", labeller=seated[0])} == {"released"}
    assert world.of("claim", labeller=left)[0]["state"] == "released"


async def test_a_claim_takes_count_sets_in_the_labellers_own_order(world: World) -> None:
    world.add(*(_item_row(f"i{n}") for n in range(6)))
    world.statements.clear()
    ana = await _call(ANA, "claim", count=2)
    # the chosen sets are read before the claim rows are written, and once after
    assert world.statements.count("set_rows") == 2
    bo = await _call(BO, "claim", count=2)
    assert len(ana.items) == len(bo.items) == 2
    again = await _call(ANA, "claim", count=10)
    assert {i.item_id for i in again.items}.isdisjoint(i.item_id for i in ana.items)
    assert len(again.items) == 4


async def test_a_claim_never_takes_a_set_the_callers_read_does_not_admit(world: World) -> None:
    world.add(_item_row("p1", per_item=1), _item_row("i2"))
    world.unread[BO] = {"p1"}
    assert {i.item_id for i in (await _call(BO, "claim")).items} == {"i2"}
    assert {i.item_id for i in (await _call(ANA, "claim")).items} == {"p1", "i2"}
    (per_item,) = (await _call(ANA, "get", item_id="p1")).items
    assert (per_item.namespace, per_item.access, per_item.source_uri) == (
        NS,
        "per_item",
        "doc://p1",
    )
    for action in ("get", "label"):
        assert await _refused(BO, action, item_id="p1", decisions=[_decision()]) == (
            AuthInsufficientError,
            "not_assigned",
        )
    assert await _refused(BO, "get", item_id="nothing") == (AuthInsufficientError, "not_assigned")


def _claimed(out: DecisionLabelOutput) -> tuple[list[str], bool, str]:
    return [i.item_id for i in out.items], out.none_left, out.next_cursor


async def test_a_claim_reads_on_from_where_the_last_one_stopped(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "CLAIM_BATCH", 2)
    monkeypatch.setattr(app, "CLAIM_READ", 4)
    ids = [f"p{n}" for n in range(8)]
    world.add(*(_item_row(i, per_item=1) for i in ids))
    order = sorted(ids, key=lambda i: (_place(i, BO), i))
    world.unread[BO] = set(ids) - {order[3], order[6]}
    # Past three sets Bo cannot read, in its second batch, and it stops at the one taken.
    assert _claimed(await _call(BO, "claim", count=1)) == ([order[3]], False, order[3])
    # The four sets ahead of the other readable one are all the bound reads...
    assert _claimed(await _call(BO, "claim")) == ([], False, order[4])
    # ...and the cursor reads on to it, then to the last set.
    assert _claimed(await _call(BO, "claim", cursor=order[4])) == ([order[6]], False, "")
    assert _claimed(await _call(BO, "claim", cursor=order[4])) == ([], True, "")
    assert _claimed(await _call(BO, "claim", cursor="gone")) == ([], False, order[4])
    assert {r["item_id"] for r in world.of("claim", labeller=BO)} == {order[3], order[6]}


async def test_a_claim_reads_a_bounded_number_of_sets_whoever_holds_them(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [f"i{n}" for n in range(6)]
    world.add(*(_item_row(i) for i in ids))
    for who in (ANA, BO):
        await _call(who, "claim", count=6)
    monkeypatch.setattr(app, "CLAIM_BATCH", 2)
    monkeypatch.setattr(app, "CLAIM_READ", 4)
    order = sorted(ids, key=lambda i: (_place(i, CY), i))
    world.statements.clear()
    # Every set is held by two labellers who have not disagreed: no seat for Cy, and each
    # batch of sets two hold is one read of their rows.
    assert _claimed(await _call(CY, "claim")) == ([], False, order[3])
    assert world.statements.count("set_rows") == 2
    world.statements.clear()
    assert _claimed(await _call(CY, "claim", cursor=order[3])) == ([], True, "")
    assert world.statements.count("set_rows") == 1


async def test_a_labeller_who_loses_an_item_loses_its_set_and_their_labels_in_it(
    world: World,
) -> None:
    world.add(_item_row("p1", per_item=1))
    world.maps[("policies-mirror", "doc://p1#src", 3)] = _turn_map(_turn(1, "Ana", 0, 9))
    await _call(ANA, "claim")
    await _call(ANA, "label", item_id="p1", decisions=[_decision()])
    await _call(BO, "claim")
    world.unread[ANA] = {"p1"}
    assert (await _call(ANA, "list")).items == []
    assert {r["state"] for r in world.of("claim", labeller=ANA)} == {"released"}
    assert await _refused(ANA, "get", item_id="p1") == (AuthInsufficientError, "not_assigned")
    (item,) = (await _call(BO, "get", item_id="p1")).items
    assert item.state == "claimed", "the released labeller's label counts for nothing"
    # A third may take the seat the release freed.
    assert {i.item_id for i in (await _call(CY, "claim")).items} == {"p1"}


async def test_a_moved_item_is_pinned_again_until_labelled_then_drifts(world: World) -> None:
    world.add(_item_row("i1"), _item_row("l2", "i1"))
    await _call(ANA, "claim")
    world.live[(NS, "doc://i1")] = 4
    await _call(ANA, "list")
    (repinned,) = world.of("item", "i1")
    assert repinned["revision"] == 4
    assert {k: v for k, v in repinned.items() if k not in ("revision", "ts", "version")} == {
        k: v for k, v in _item_row("i1").items() if k != "revision"
    }
    world.maps[(NS, "doc://i1", 4)] = _turn_map(_turn(1, "Ana", 0, 9))
    await _call(ANA, "label", item_id="i1", decisions=[_decision()])
    world.live[(NS, "doc://i1")] = 5
    assert _states(await _call(ANA, "list")) == {"i1": "drifted", "l2": "claimed"}
    (drifted,) = world.of("item", "i1")
    assert (drifted["state"], drifted["revision"], drifted["set_id"]) == ("drifted", 4, "i1")
    assert (drifted["body"], drifted["expires_at"]) == ("", repinned["expires_at"])
    assert await _refused(ANA, "label", item_id="i1", decisions=[_decision()], if_version=1) == (
        PreconditionFailedError,
        "item_changed",
    )
    del world.live[(NS, "doc://l2")]
    assert _states(await _call(ANA, "list")) == {"i1": "drifted"}, "a gone item is not listed"
    assert await _refused(ANA, "get", item_id="l2") == (AuthInsufficientError, "not_assigned")


async def test_no_moved_item_row_is_copied_while_an_erasure_may_have_taken_it(
    world: World,
) -> None:
    owner = frozenset({"owner@example.com"})
    world.add(_item_row("i1"), _item_row("p2", "i1", per_item=1))
    await _call(ANA, "claim")
    # The claim rows name both namespaces' addresses, and the caller's own identity.
    assert sorted(world.fenced) == [(NS, frozenset()), ("policies-mirror", frozenset())]
    world.fenced.clear()
    for address in ((NS, "doc://i1"), ("policies-mirror", "doc://p2#src")):
        world.live[address] = 4
    assert {i.revision for i in (await _call(ANA, "list")).items} == {4}
    # The copies carry the drawing admin as `actor` and `user_id`, of both namespaces.
    assert sorted(world.fenced) == [(NS, owner), ("policies-mirror", owner)]
    world.live[(NS, "doc://i1")] = 5
    world.erasing = set(owner)
    with pytest.raises(ErasureRunningError):
        await _call(ANA, "list")
    assert world.pinned("i1", "p2") == {"i1": 4, "p2": 4}


async def test_no_claim_release_or_label_row_is_written_while_its_namespace_is_erased(
    world: World,
) -> None:
    world.add(_item_row("i1"), _item_row("p2", "i1", per_item=1))
    world.maps[(NS, "doc://i1", 3)] = _turn_map(_turn(1, "Ana", 0, 9))
    world.erasing = {"policies-mirror"}
    with pytest.raises(ErasureRunningError):
        await _call(ANA, "claim")
    assert world.of("claim") == []
    world.erasing = set()
    await _call(ANA, "claim")
    world.erasing = {NS}
    with pytest.raises(ErasureRunningError):
        await _call(ANA, "label", item_id="i1", decisions=[_decision()])
    with pytest.raises(ErasureRunningError):
        await _call(ANA, "release", item_id="i1")
    assert world.of("label") == []
    assert {r["state"] for r in world.of("claim")} == {"held"}


async def test_a_claim_an_erasure_refuses_claims_nothing(world: World) -> None:
    world.add(_item_row("i1"))
    world.live[(NS, "doc://i1")] = 4
    world.erasing = {"owner@example.com"}
    with pytest.raises(ErasureRunningError):
        await _call(ANA, "claim")
    assert (world.of("claim"), world.pinned("i1")) == ([], {"i1": 3})
    world.erasing = set()
    assert _states(await _call(ANA, "claim")) == {"i1": "claimed"}, "a retry finds the set"
    assert world.pinned("i1") == {"i1": 4}


async def test_a_list_pages_the_callers_sets_by_set_id(world: World) -> None:
    world.add(*(_item_row(f"i{n}") for n in range(5)))
    await _call(ANA, "claim", count=5)
    pages: list[list[str]] = []
    cursor = ""
    while True:
        out = await _call(ANA, "list", limit=2, cursor=cursor)
        pages.append([i.item_id for i in out.items])
        if not (cursor := out.next_cursor):
            break
    assert pages == [["i0", "i1"], ["i2", "i3"], ["i4"]]


@pytest.mark.parametrize(
    "read",
    [
        lambda: strata_store.set_rows(ORG, NS, TASK, ["s1"]),
        lambda: strata_store.item_set_rows(ORG, NS, TASK, "i1"),
        lambda: strata_store.held_by(ORG, NS, TASK, ANA, "labelling", after="", limit=21),
        lambda: strata_store.claim_scan(ORG, NS, TASK, kind="labelling", labeller=ANA, seed=7),
    ],
    ids=["set_rows", "item_set_rows", "held_by", "claim_scan"],
)
async def test_every_read_a_seat_is_decided_by_sees_the_callers_own_writes(
    read: Callable[[], Awaitable[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[dict[str, Any]] = []

    class Client:
        async def query_all(
            self, sql: str, params: Any = None, settings: Any = None, **_: Any
        ) -> list[dict[str, Any]]:
            sent.append(ch.statement_settings(sql, settings))
            return []

    monkeypatch.setattr(ch, "get_client", lambda: Client())
    await read()
    assert [s.get("select_sequential_consistency") for s in sent] == [1]


async def test_a_claim_reads_no_turn_map_to_pass_over_sets_whose_labels_agree(
    world: World,
) -> None:
    world.add(_item_row("i1"), _item_row("i2"))
    for item in ("i1", "i2"):
        world.maps[(NS, f"doc://{item}", 3)] = _turn_map(_turn(1, "Ana", 0, 9))
    for who in (ANA, BO):
        await _call(who, "claim")
        for item in ("i1", "i2"):
            await _call(who, "label", item_id=item, decisions=[_decision()])
    world.maps_read.clear()
    assert (await _call(CY, "claim")).none_left
    assert world.maps_read == []


async def test_a_claim_answers_a_moved_item_at_its_live_revision(world: World) -> None:
    world.add(_item_row("i1"))
    world.live[(NS, "doc://i1")] = 4
    world.maps[(NS, "doc://i1", 4)] = _turn_map(_turn(1, "Ana", 0, 9), _turn(2, "Bo", 10, 19))
    (item,) = (await _call(ANA, "claim")).items
    assert (item.revision, item.turns) == (4, 2)
    assert world.of("item", "i1")[0]["revision"] == 4
    assert [r["revision"] for r in world.of("claim", "i1")] == [4], "the claim copies the pin"
    world.purge(NS, "doc://i1", 4)  # a privacy removal of the drawn revision
    out = await _call(ANA, "label", item_id="i1", decisions=[_decision(turn=2)])
    assert (out.items[0].state, out.items[0].revision) == ("labelled", 4)


async def test_a_privacy_removal_takes_the_claim_rows_at_a_removed_revision(
    world: World,
) -> None:
    world.add(_item_row("i1"))
    await _call(ANA, "claim")
    world.live[(NS, "doc://i1")] = 4
    await _call(ANA, "list")  # pins the item again; Ana's claim row keeps revision 3
    world.purge(NS, "doc://i1", 4)
    assert (world.pinned("i1"), world.of("claim")) == ({"i1": 4}, [])
    assert (await _call(ANA, "list")).items == []
    assert _states(await _call(ANA, "claim")) == {"i1": "claimed"}, "the set is free again"


async def test_a_label_of_spans_read_at_another_revision_is_refused_whoever_pinned_it(
    world: World,
) -> None:
    world.add(_item_row("i1"), _item_row("l2", "i1"))
    for item, revision in (("i1", 3), ("i1", 4), ("l2", 3), ("l2", 4)):
        world.maps[(NS, f"doc://{item}", revision)] = _turn_map(_turn(1, "Ana", 0, 9))
    for who in (ANA, BO):
        await _call(who, "claim")
    (read,) = (await _call(ANA, "get", item_id="i1")).items
    world.live[(NS, "doc://i1")] = 4
    # Bo's list pins the item again before Ana sends the spans she read at revision 3.
    assert {i.revision for i in (await _call(BO, "list")).items} == {4, 3}
    with pytest.raises(PreconditionFailedError) as e:
        await _call(ANA, "label", item_id="i1", decisions=[_decision()], revisions={"i1": 3})
    assert (read.revision, e.value.extra["reason"]) == (3, "item_changed")
    assert e.value.extra["revisions"] == {"i1": 4}
    assert world.of("label") == []
    await _call(ANA, "label", item_id="i1", decisions=[_decision()], revisions={"i1": 4})

    # A pointer into an item of the set is read at a revision too, and named with it.
    pointer = _decision(same_as=[{"item_id": "l2", "span": {"turn": 1}}])
    with pytest.raises(ValidationError) as missing:
        await _call(
            ANA, "label", item_id="i1", decisions=[pointer], if_version=1, revisions={"i1": 4}
        )
    assert missing.value.extra["lines"] == ["revisions: no revision of item l2"]
    # Here Ana's own read pins it again.
    world.live[(NS, "doc://l2")] = 4
    read_at = {"i1": 4, "l2": 3}
    with pytest.raises(PreconditionFailedError) as e:
        await _call(
            ANA, "label", item_id="i1", decisions=[pointer], if_version=1, revisions=read_at
        )
    assert e.value.extra["revisions"] == {"l2": 4}
    assert (await _call(ANA, "label", item_id="i1", decisions=[pointer], if_version=1)).items


async def test_a_label_that_lands_beside_another_holders_pin_drifts_the_item(
    world: World,
) -> None:
    world.add(_item_row("i1"))
    for revision in (3, 4):
        world.maps[(NS, "doc://i1", revision)] = _turn_map(_turn(1, "Ana", 0, 9))
    for who in (ANA, BO):
        await _call(who, "claim")
    checked, land = asyncio.Event(), asyncio.Event()

    async def hold(rows: Sequence[Mapping[str, Any]]) -> None:
        if any(r["row_kind"] == "label" for r in rows):
            checked.set()
            await land.wait()

    world.hold = hold
    labelling = asyncio.create_task(_call(BO, "label", item_id="i1", decisions=[_decision()]))
    await checked.wait()  # Bo's label passed its checks at revision 3
    world.live[(NS, "doc://i1")] = 4
    assert [i.revision for i in (await _call(ANA, "list")).items] == [4], "no label read yet"
    land.set()
    await labelling
    assert [r["revision"] for r in world.of("label", "i1", BO)] == [3]
    assert _states(await _call(ANA, "list")) == {"i1": "drifted"}
    (row,) = world.of("item", "i1")
    assert (row["state"], row["revision"]) == ("drifted", 4)
    assert await _refused(BO, "label", item_id="i1", decisions=[], if_version=1) == (
        PreconditionFailedError,
        "item_changed",
    )


def _held(who: str, item: str, state: str = "held") -> dict[str, Any]:
    """A claim row as a claim that kept its seat in a race writes it."""
    return _item_row(item) | {"row_kind": "claim", "labeller": who, "state": state}


async def test_a_holder_past_the_seats_a_write_needs_is_told_so(world: World) -> None:
    dy = "dy@example.com"
    world.add(_item_row("i1"))
    world.maps[(NS, "doc://i1", 3)] = _turn_map(_turn(1, "Ana", 0, 9), _turn(2, "Bo", 10, 19))
    for who in (ANA, BO):
        await _call(who, "claim")
    # Cy's claim was written after both, and seen by its own read before theirs.
    world.insert([_held(CY, "i1")])
    assert await _refused(CY, "label", item_id="i1", decisions=[]) == (
        PreconditionFailedError,
        "not_seated",
    )
    assert await _refused(CY, "adjudicate", item_id="i1", decisions=[]) == (
        AuthInsufficientError,
        "not_assigned",
    ), "a holder who claimed to label never adjudicates"
    await _call(ANA, "label", item_id="i1", decisions=[_decision(turn=1)])
    await _call(BO, "label", item_id="i1", decisions=[_decision(turn=2)])
    world.insert([_held(dy, "i1", "adjudicating")])
    world.insert([_held("ed@example.com", "i1", "adjudicating")])
    assert await _refused("ed@example.com", "adjudicate", item_id="i1", decisions=[]) == (
        PreconditionFailedError,
        "not_seated",
    )
    assert await _refused(dy, "label", item_id="i1", decisions=[]) == (
        AuthInsufficientError,
        "not_assigned",
    ), "the adjudicator is told to adjudicate"
    assert await _refused(ANA, "adjudicate", item_id="i1", decisions=[]) == (
        AuthInsufficientError,
        "not_assigned",
    )
    # The disputed item's document moves: it drifts, and the adjudicator is told that first.
    world.live[(NS, "doc://i1")] = 4
    assert await _refused(dy, "adjudicate", item_id="i1", decisions=[_decision()]) == (
        PreconditionFailedError,
        "item_changed",
    )


async def test_an_adjudicator_never_takes_the_seat_a_labellers_release_frees(
    world: World,
) -> None:
    dy = "dy@example.com"
    world.add(_item_row("i1"))
    world.maps[(NS, "doc://i1", 3)] = _turn_map(_turn(1, "Ana", 0, 9), _turn(2, "Bo", 10, 19))
    for who in (ANA, BO):
        await _call(who, "claim")
    await _call(ANA, "label", item_id="i1", decisions=[_decision(turn=1)])
    await _call(BO, "label", item_id="i1", decisions=[_decision(turn=2)])
    await _call(CY, "claim")
    await _call(CY, "adjudicate", item_id="i1", decisions=[_decision(turn=1)])

    await _call(BO, "release", item_id="i1")
    assert _states(await _call(ANA, "get", item_id="i1")) == {"i1": "labelled"}
    (seen,) = (await _call(CY, "get", item_id="i1")).items
    assert (seen.state, seen.label, seen.other_labels) == ("claimed", [], [])
    assert await _refused(CY, "label", item_id="i1", decisions=[_decision()]) == (
        AuthInsufficientError,
        "not_assigned",
    ), "one who has seen both labels never labels"
    # A new labeller takes the freed seat; the adjudication stands once they disagree too.
    assert _states(await _call(dy, "claim")) == {"i1": "claimed"}
    assert [r["state"] for r in world.of("claim", labeller=dy)] == ["held"]
    await _call(dy, "label", item_id="i1", decisions=[_decision(turn=2)])
    assert _states(await _call(ANA, "list")) == {"i1": "adjudicated"}


async def test_a_precision_item_seats_one_reviewer_and_reads_reviewed(world: World) -> None:
    world.add(_item_row("m1", kind="precision"), _item_row("m2", kind="precision"))
    world.reviews[(NS, "m-m2")] = "correct"
    claimed = await _call(ANA, "claim", item_kind="precision")
    assert _states(claimed) == {"m1": "claimed"}, "a reviewed decision takes no reviewer"
    (item,) = claimed.items
    assert (item.memory_id, item.memory_key) == ("m-m1", "decision:m1")
    assert (await _call(BO, "claim", item_kind="precision")).none_left
    world.reviews[(NS, "m-m1")] = "wrong"
    assert _states(await _call(ANA, "list", item_kind="precision")) == {"m1": "reviewed"}
    assert (await _call(ANA, "list")).items == [], "the list reads one kind"
    assert await _refused(ANA, "label", item_id="m1", decisions=[_decision()]) == (
        ValidationError,
        "review_in_queue",
    )


async def test_a_sampled_decision_keeps_the_revision_it_was_mined_from(world: World) -> None:
    world.add(_item_row("m1", kind="precision"))
    world.live[(NS, "doc://m1")] = 5  # the thread grew after the decision was mined
    claimed = await _call(ANA, "claim", item_kind="precision")
    assert [(i.item_id, i.revision) for i in claimed.items] == [("m1", 3)]
    listed = await _call(ANA, "list", item_kind="precision")
    assert [(i.revision, i.state) for i in listed.items] == [(3, "claimed")]
    assert (await _call(ANA, "get", item_id="m1")).items[0].revision == 3
    assert world.pinned("m1") == {"m1": 3}
    assert [r["revision"] for r in world.of("claim", "m1")] == [3]
    assert world.fenced == [(NS, frozenset())], "nothing is copied: no person is asked about"
    del world.live[(NS, "doc://m1")]
    assert (await _call(ANA, "list", item_kind="precision")).items == [], "its document is gone"


# --- labels ---------------------------------------------------------------------------------


@pytest.fixture
async def linked(world: World) -> World:
    """A meeting with a chat thread and a document linked to it, all claimed by Ana."""
    world.add(_item_row("s1"), _item_row("c2", "s1", origin="chat"), _item_row("d3", "s1"))
    world.maps[(NS, "doc://s1", 3)] = _turn_map(_turn(1, "Ana", 0, 19), _turn(2, "Bo", 20, 39))
    world.maps[(NS, "doc://c2", 3)] = _turn_map(_turn(1, "Bo", 0, 12))
    world.texts[(NS, "doc://d3")] = "a plain document of thirty-five ch"
    await _call(ANA, "claim")
    return world


async def test_a_pointer_may_name_an_item_of_the_set_not_labelled_yet(
    linked: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(strata_app, "writer_actor", lambda: f"human:{ANA}")
    pointers = [
        {"item_id": "c2", "span": {"turn": 1, "start": 0, "end": 5}},
        {"item_id": "d3", "span": {"start": 2, "end": 9}},
    ]
    decision = _decision(owner={"turn": 2}, due="2027-05-01", same_as=pointers)
    linked.statements.clear()
    linked.maps_read.clear()
    linked.texts_read.clear()
    out = await _call(ANA, "label", item_id="s1", decisions=[decision])
    # One read of the set, each turn map and the plain text, for the check and the answer.
    assert linked.statements.count("set_rows") == 1
    assert sorted(linked.maps_read) == [(NS, f"doc://{i}", 3) for i in ("c2", "d3", "s1")]
    assert linked.texts_read == [(NS, "doc://d3")]
    (item,) = out.items
    assert (item.state, item.label_version, item.label[0].same_as[1].item_id) == (
        "labelled",
        1,
        "d3",
    )
    (row,) = linked.of("label", "s1", ANA)
    written = {k: v for k, v in row.items() if k not in ("ts", "version", "body")}
    item_row = {k: v for k, v in _item_row("s1").items() if k != "body"}
    assert written == item_row | {
        "row_kind": "label",
        "labeller": ANA,
        "state": "",
        "actor": f"human:{ANA}",
        "source_class": "asserted",
        "user_id": "-",
    }
    assert json.loads(row["body"]) == {
        "version": 1,
        "decisions": [
            {
                "ref": "d1",
                "item": "s1",
                "support": [{"turn": 1}],
                "owner": {"turn": 2},
                "due": "2027-05-01",
                "same_as": [
                    {"item": "c2", "span": {"turn": 1, "start": 0, "end": 5}},
                    {"item": "d3", "span": {"start": 2, "end": 9}},
                ],
            }
        ],
    }
    again = await _call(ANA, "label", item_id="s1", decisions=[], if_version=1)
    assert again.items[0].label_version == 2


@pytest.mark.parametrize(
    ("decision", "line"),
    [
        (
            _decision(same_as=[{"item_id": "x9", "span": {"turn": 1}}]),
            "gold d1: same_as names item x9, which is not another item of set s1",
        ),
        (
            _decision(same_as=[{"item_id": "s1", "span": {"turn": 1}}]),
            "gold d1: same_as names item s1, which is not another item of set s1",
        ),
        (_decision(turn=3), "gold d1: turn 3 is past the item's 2 turns"),
        (
            _decision(same_as=[{"item_id": "c2", "span": {"turn": 1, "start": 0, "end": 13}}]),
            "gold d1: characters 0-13 are outside turn 1",
        ),
        (
            _decision(same_as=[{"item_id": "d3", "span": {"turn": 1}}]),
            "gold d1: turn 1 is past the item's 0 turns",
        ),
        (
            {"ref": "d1", "support": [{"turn": 0}]},
            "decisions[0].support[0]: a whole turn needs a turn",
        ),
        (
            {"ref": "d1", "support": [{"turn": 1, "start": 5, "end": 2}]},
            "decisions[0].support[0]: needs 0 <= start < end, or neither for a whole turn",
        ),
    ],
)
async def test_a_label_that_does_not_fit_its_set_is_refused_line_by_line(
    linked: World, decision: dict[str, Any], line: str
) -> None:
    with pytest.raises(ValidationError) as e:
        await _call(ANA, "label", item_id="s1", decisions=[decision])
    assert e.value.extra["reason"] == "invalid_labels"
    assert e.value.extra["lines"] == [line]
    assert linked.of("label") == []


async def test_a_duplicate_ref_and_a_stale_version_are_refused(linked: World) -> None:
    with pytest.raises(ValidationError) as e:
        await _call(ANA, "label", item_id="s1", decisions=[_decision(), _decision(turn=2)])
    assert e.value.extra["lines"] == ["gold d1: duplicate ref"]
    await _call(ANA, "label", item_id="s1", decisions=[_decision()])
    with pytest.raises(PreconditionFailedError) as stale:
        await _call(ANA, "label", item_id="s1", decisions=[], if_version=0)
    assert (stale.value.extra["reason"], stale.value.extra["label_version"]) == ("stale", 1)
    assert await _refused(BO, "label", item_id="s1", decisions=[]) == (
        AuthInsufficientError,
        "not_assigned",
    )


@pytest.mark.parametrize(
    ("owner", "state", "named"),
    [
        pytest.param({"turn": 1}, "needs_adjudication", False, id="another speaker"),
        # Bo's name in Bo's own turn: the same person, read from the text.
        pytest.param({"turn": 2, "start": 7, "end": 9}, "agreed", True, id="the same name"),
        pytest.param({"turn": 2, "start": 4, "end": 6}, "needs_adjudication", True, id="other"),
    ],
)
async def test_a_person_is_read_from_the_item_only_where_the_labels_differ(
    linked: World, owner: dict[str, int], state: str, named: bool
) -> None:
    """Ana marks the owner by the turn Bo speaks; Bo marks the owner as `owner`."""
    linked.texts[(NS, "doc://s1")] = "Ana: we ship it now\nBo: I, Bo, own this"
    await _call(BO, "claim")
    for who, start, mark in ((ANA, 0, {"turn": 2}), (BO, 1, owner)):
        plain = {"ref": "d1", "support": [{"start": start, "end": 5}]}
        await _call(who, "label", item_id="d3", decisions=[plain])
        out = await _call(who, "label", item_id="s1", decisions=[_decision(owner=mark)])
    assert out.items[0].state == state, "the second label judges the item again"
    linked.texts_read.clear()  # a label's check reads its set's plain texts
    out = await _call(ANA, "list")
    assert _states(out) == {"s1": state, "c2": "claimed", "d3": "agreed"}
    # A whole turn names its speaker, read from the turn map; a name is read from the text.
    assert linked.texts_read == ([(NS, "doc://s1")] if named else [])


async def test_a_label_is_replaced_only_until_the_items_other_label_is_in(world: World) -> None:
    world.add(_item_row("i1"))
    world.maps[(NS, "doc://i1", 3)] = _turn_map(_turn(1, "Ana", 0, 9), _turn(2, "Bo", 10, 19))
    for who in (ANA, BO):
        await _call(who, "claim")
    await _call(ANA, "label", item_id="i1", decisions=[_decision(turn=1)])
    await _call(ANA, "label", item_id="i1", decisions=[_decision(turn=2)], if_version=1)
    out = await _call(BO, "label", item_id="i1", decisions=[_decision(turn=1)])
    assert _states(out) == {"i1": "needs_adjudication"}
    # Shown the disagreement, Ana cannot rewrite her label to match Bo's.
    agreeing = [_decision(turn=1)]
    assert await _refused(ANA, "label", item_id="i1", decisions=agreeing, if_version=2) == (
        PreconditionFailedError,
        "both_labelled",
    )
    await _call(CY, "claim")
    await _call(CY, "adjudicate", item_id="i1", decisions=[_decision(turn=1)])
    # Nor can Bo undo the adjudication by matching Ana's.
    matching = [_decision(turn=2)]
    assert await _refused(BO, "label", item_id="i1", decisions=matching, if_version=1) == (
        PreconditionFailedError,
        "both_labelled",
    )
    versions = {r["labeller"]: json.loads(r["body"])["version"] for r in world.of("label")}
    assert versions == {ANA: 2, BO: 1}, "neither label changed"
    assert _states(await _call(ANA, "list")) == {"i1": "adjudicated"}


async def test_two_labels_naming_both_people_at_other_spans_agree(linked: World) -> None:
    """Ana marks the maker and the owner by their turns, Bo by their names in turn 1."""
    await _call(BO, "claim")
    linked.texts[(NS, "doc://s1")] = "Ana said Bo owns it\nBo: I will ship it."
    by_turn = _decision(maker={"turn": 1}, owner={"turn": 2})
    by_name = _decision(
        maker={"turn": 1, "start": 0, "end": 3}, owner={"turn": 1, "start": 9, "end": 11}
    )
    await _call(ANA, "label", item_id="s1", decisions=[by_turn])
    await _call(BO, "label", item_id="s1", decisions=[by_name])
    assert _states(await _call(ANA, "list"))["s1"] == "agreed"


async def test_a_withheld_copys_text_is_never_read_for_a_label(linked: World) -> None:
    """The plain document d3's copy is withheld after the recheck admitted it (the
    case's `admitted` reads no withhold): its text is not read, so a label holds no span
    of it."""
    linked.withheld.add((NS, "doc://d3"))
    linked.texts_read.clear()
    plain = {"ref": "d1", "support": [{"start": 0, "end": 5}]}
    with pytest.raises(ValidationError) as e:
        await _call(ANA, "label", item_id="d3", decisions=[plain])
    assert e.value.extra["lines"] == ["gold d1: characters 0-5 are outside the item"]
    assert linked.texts_read == []


@pytest.mark.parametrize("target", ["d3", "s1"], ids=["plain document", "meeting"])
async def test_a_pointer_to_a_drifted_item_answers_item_changed_naming_it(
    linked: World, target: str
) -> None:
    """Ana labelled the plain document d3 and the meeting s1 before both moved to revision
    4, so they drift at their pinned 3, which no read serves: a pointer to either is
    refused as changed, naming it, whatever its turn map."""
    await _call(
        ANA, "label", item_id="d3", decisions=[{"ref": "d1", "support": [{"start": 0, "end": 5}]}]
    )
    await _call(ANA, "label", item_id="s1", decisions=[_decision()])
    linked.live |= {(NS, "doc://d3"): 4, (NS, "doc://s1"): 4}
    assert _states(await _call(ANA, "list")) == {
        "s1": "drifted",
        "c2": "claimed",
        "d3": "drifted",
    }
    span = {"turn": 1, "start": 0, "end": 5} if target == "s1" else {"start": 2, "end": 9}
    pointer = {"item_id": target, "span": span}
    with pytest.raises(PreconditionFailedError) as e:
        await _call(ANA, "label", item_id="c2", decisions=[_decision(same_as=[pointer])])
    assert (e.value.extra["reason"], e.value.extra["items"]) == ("item_changed", [target])
    assert linked.of("label", "c2", ANA) == []


def _pointing(target: str) -> dict[str, Any]:
    """A decision with a pointer to `target`, the meeting s1 or the plain document d3."""
    span = {"turn": 1, "start": 0, "end": 5} if target == "s1" else {"start": 2, "end": 9}
    return _decision(same_as=[{"item_id": target, "span": span}])


@pytest.mark.parametrize("action", ["label", "adjudicate"])
@pytest.mark.parametrize("target", ["d3", "s1"], ids=["plain document", "meeting"])
async def test_a_pointer_to_a_gone_item_answers_item_changed_naming_it(
    linked: World, target: str, action: str
) -> None:
    """The plain document d3 or the meeting s1 is gone, so no read serves it: a pointer to
    it is refused as changed, naming it, not checked against no text (d3) nor accepted by
    its pinned turn map (s1) to count in no figure for good."""
    who = ANA
    if action == "adjudicate":  # Ana's and Bo's labels of c2 name other owners
        await _call(BO, "claim")
        await _call(ANA, "label", item_id="c2", decisions=[_decision()])
        await _call(BO, "label", item_id="c2", decisions=[_decision(owner={"turn": 1})])
        await _call(CY, "claim")
        who = CY
    del linked.live[(NS, f"doc://{target}")]
    with pytest.raises(PreconditionFailedError) as e:
        await _call(who, action, item_id="c2", decisions=[_pointing(target)])
    assert (e.value.extra["reason"], e.value.extra["items"]) == ("item_changed", [target])
    assert linked.of("adjudication") == []
    assert [r["labeller"] for r in linked.of("label", "c2")] == ([] if who == ANA else [ANA, BO])


def test_the_refusal_of_a_pointer_to_a_gone_item_serves_its_items(
    linked: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from server.main import app as server
    from server.settings import settings

    monkeypatch.setattr(settings, "auth_required", False)
    del linked.live[(NS, "doc://d3")]
    body = {
        "org": ORG,
        "namespace": NS,
        "action": "label",
        "item_id": "c2",
        "decisions": [_pointing("d3")],
        "revisions": linked.pinned("c2", "d3"),
    }
    r = TestClient(server, base_url="http://localhost").post(
        "/v1/knowledge.suites.decision_label", json=body
    )
    assert r.status_code == 409, r.text
    assert (r.json()["detail"]["reason"], r.json()["detail"]["items"]) == ("item_changed", ["d3"])


async def test_a_label_reads_names_from_the_text_a_read_serves(world: World) -> None:
    """A hidden passage stands between the two places the plain document names Ana. A
    span counts the served text, without the passage: one to its end is checked in, one
    past it refused. Ana marks the owner at the first place, Bo at the second, each where
    the served text holds it, so the stored text holds the passage's "Cy," there."""
    stored = "Ana ships.\n\nCy, quietly.\n\nAna owns it."
    passage = "Cy, quietly."
    start = stored.index(passage)
    span = hidden_text.HiddenSpan(
        hidden_text.passage_sha256(passage), "vanish", "", start, start + len(passage)
    )
    world.add(_item_row("i1"))
    world.texts[(NS, "doc://i1")] = stored
    world.hidden[(NS, "doc://i1")] = hidden_text.spans_json([span], checked=True)
    served = "Ana ships.\n\nAna owns it."
    for who in (ANA, BO):
        await _call(who, "claim")
    past = {"ref": "d1", "support": [{"start": 0, "end": len(served) + 1}]}
    with pytest.raises(ValidationError) as e:
        await _call(ANA, "label", item_id="i1", decisions=[past])
    assert e.value.extra["lines"] == [
        f"gold d1: characters 0-{len(served) + 1} are outside the item"
    ]
    for who, at in ((ANA, 0), (BO, served.rindex("Ana"))):
        owner = {"start": at, "end": at + 3}
        decision = {"ref": "d1", "support": [{"start": 0, "end": len(served)}], "owner": owner}
        out = await _call(who, "label", item_id="i1", decisions=[decision])
    assert _states(out) == {"i1": "agreed"}


async def test_a_name_in_a_turn_is_read_at_the_turn_maps_offsets(world: World) -> None:
    """Two chats store one text: a hidden comment in Ana's turn, which names Ana, comes
    before Bo's turn. The turn map's offsets index the stored text, so a name is read
    there, with the comment read as blanks. In i1 Ana marks the owner at the first "Ana"
    of Bo's turn and Bo at the second: they agree. In i2 Ana marks the one in the comment,
    which names no one, and Bo the first of Bo's turn: they disagree."""
    stored = "Ana: see <!-- Ana --> plan\nBo: Ana owns it. Ana ships."
    comment = "<!-- Ana -->"
    start = stored.index(comment)
    span = hidden_text.HiddenSpan(
        hidden_text.passage_sha256(comment), "markup_comment", "", start, start + len(comment)
    )
    world.add(_item_row("i1", origin="chat"), _item_row("i2", "i1", origin="chat"))
    for item in ("i1", "i2"):
        world.maps[(NS, f"doc://{item}", 3)] = _turn_map(
            _turn(1, "Ana", 0, 26), _turn(2, "Bo", 27, 54)
        )
        world.texts[(NS, f"doc://{item}")] = stored
        world.hidden[(NS, f"doc://{item}")] = hidden_text.spans_json([span], checked=True)
    for who in (ANA, BO):
        await _call(who, "claim")
    marks = {"i1": ((ANA, 2, 4), (BO, 2, 17)), "i2": ((ANA, 1, start + 5), (BO, 2, 4))}
    for item, owners in marks.items():
        for who, turn, at in owners:
            owner = {"turn": turn, "start": at, "end": at + 3}
            decision = {"ref": "d1", "support": [{"turn": 2}], "owner": owner}
            await _call(who, "label", item_id=item, decisions=[decision])
    assert _states(await _call(ANA, "list")) == {"i1": "agreed", "i2": "needs_adjudication"}


async def test_an_adjudication_needs_two_labels_that_disagree(linked: World) -> None:
    await _call(BO, "claim")
    await _call(ANA, "label", item_id="s1", decisions=[_decision()])
    await _call(BO, "label", item_id="s1", decisions=[_decision(turn=2)])
    await _call(ANA, "label", item_id="c2", decisions=[_decision()])
    await _call(BO, "label", item_id="c2", decisions=[_decision()])
    assert {i.item_id for i in (await _call(CY, "claim")).items} == {"s1", "c2", "d3"}
    assert await _refused(CY, "adjudicate", item_id="c2", decisions=[]) == (
        PreconditionFailedError,
        "not_disputed",
    )
    await _call(CY, "adjudicate", item_id="s1", decisions=[_decision()])
    assert linked.of("adjudication", "s1", CY)[0]["set_id"] == "s1"
    with pytest.raises(PreconditionFailedError):
        await _call(CY, "adjudicate", item_id="s1", decisions=[_decision()])
    assert (await _call(CY, "adjudicate", item_id="s1", decisions=[], if_version=1)).items[
        0
    ].label_version == 2


def test_the_audit_row_names_the_task_and_the_items_never_a_label() -> None:
    input = DecisionLabelInput(org=ORG, namespace=NS, action="claim")
    out = {"task_id": TASK, "task_state": "open", "items": [{"item_id": "i1", "label": [1]}]}
    assert app.label_audit_subject(input, out) == {
        "org": ORG,
        "namespace": NS,
        "action": "claim",
        "task_id": TASK,
        "task_state": "open",
        "item_id": "",
        "items": ["i1"],
    }


def test_progress_counts_labelling_by_origin() -> None:
    def mark(row_kind: str, item: str, who: str, second: int = 0, state: str = "held") -> dict:
        return {
            "row_kind": row_kind,
            "item_id": item,
            "set_id": "s1",
            "origin": "chat" if item == "c2" else "meeting",
            "item_kind": "labelling",
            "labeller": who,
            "state": state,
            "ts": T0 + timedelta(seconds=second),
        }

    marks = [
        *(mark("claim", i, w, n) for n, w in enumerate((ANA, BO)) for i in ("s1", "c2")),
        *(mark("claim", i, CY, 2, "adjudicating") for i in ("s1", "c2")),
        mark("label", "s1", ANA),
        mark("label", "s1", BO),
        mark("label", "c2", ANA),
        mark("adjudication", "s1", CY),
    ]
    assert ds.progress_counts(marks) == {"meeting": (1, 1, 1), "chat": (1, 0, 0)}
    released = [*marks, *(mark("claim", i, BO, 9, "released") for i in ("s1", "c2"))]
    assert ds.progress_counts(released) == {"meeting": (1, 0, 0), "chat": (1, 0, 0)}


# --- review outcomes ------------------------------------------------------------------------


def _head(memory_id: str, value: str = "we ship on Friday") -> SimpleNamespace:
    return SimpleNamespace(
        memory_id=memory_id,
        memory_type="decision",
        status="active",
        pinned=False,
        actor="process:loom-decisions",
        verified_by="",
        verified_sha256="",
        verified_at=None,
        updated_at=None,
        rejection_reason="",
        namespace=NS,
        agent="loom-decisions",
        user_id="-",
        session_id="-",
        memory_key=f"decision:{memory_id}",
        value=value,
    )


def _review(memory_id: str, action: str, value: str = "we ship on Friday") -> ReviewRecord:
    sha = served_content_sha256(value)
    return ReviewRecord(
        review_id=f"r-{memory_id}",
        memory_id=memory_id,
        action=action,
        via="decision.review",
        actor=f"human:{ANA}",
        at=T0,
        participant=False,
        sha256_before=sha,
        sha256_after=sha,
        fields=(),
    )


async def test_a_sampled_decisions_review_reads_from_its_standing_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = {
        "11111111-1111-1111-1111-111111111111": "correct",
        "22222222-2222-2222-2222-222222222222": "wrong",
        "33333333-3333-3333-3333-333333333333": "pending",
        "44444444-4444-4444-4444-444444444444": "pending",
    }
    confirmed, marked, _, gone = ids
    stored = dict(zip(ids, (NS, "policies-mirror", NS, "policies-mirror"), strict=True))
    read: list[list[tuple[str, str]]] = []

    async def heads_by_ids(org: str, ns: str, memory_ids: Sequence[str]) -> dict[str, Any]:
        assert {stored[m] for m in memory_ids} == {ns}
        return {m: _head(m) for m in memory_ids if m != gone}

    async def records_of(org: str, pairs: Sequence[tuple[str, str]]) -> RecordsRead:
        read.append(list(pairs))
        return RecordsRead(
            {confirmed: [_review(confirmed, "confirm")], marked: [_review(marked, "reject")]},
            frozenset(),
        )

    monkeypatch.setattr(decision_sample, "heads_by_ids", heads_by_ids)
    monkeypatch.setattr(decision_sample.decision_reviews, "records_of", records_of)
    refs = [(stored[m], m) for m in ids]
    out = await decision_sample.reviews(ORG, refs)
    assert {ref: r.outcome for ref, r in out.items()} == {
        (stored[m], m): outcome for m, outcome in ids.items()
    }
    assert read == [refs], "one read of the records, whichever namespace stores each"
