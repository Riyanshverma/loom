"""knowledge.suites.decision_label: the labellers of a namespace's deployment decision
stratum (docs/features/memory/decision-strata.md).

A namespace writer labels the sampled items of the namespace's open task. A claim takes a
whole set at once, every item of it, and only a set whose every item the caller's own read
admits: an item of the namespace by the op's role, a per-item item by the checked list
read every knowledge read runs. No call reads another person's access. A labelling set
seats two labellers, and a third only while one of its items has two labels that
disagree, to adjudicate it; a precision item (a mined decision, reviewed with
`decision.review`) seats one reviewer. A holder keeps the role they claimed with: one who
claimed a set to adjudicate has seen both labels, and never takes a labeller's seat that
a release frees. Each labeller meets the sets in their own order, and a claim reads at
most `CLAIM_READ` of them and answers where it stopped, so the next claim reads on from
there. Seats go in claim order, and a claim reads the set's claims again after writing
its own, so two claims racing for the last seat never seat both. A seat goes by when its
claim row was written, which can be before it is seen: a claim can lose its seat to a
racing one written first and seen later, and a label or adjudication by a holder outside
the seats it needs answers `not_seated`. A label is replaced only until the item's other
label is in; from then on only the adjudicator settles the item, so no labeller rewrites
theirs to match a verdict they were shown.

Every action but `release` reads the caller's sets again before it answers: a set with
an item the caller's read no longer admits is released whole, which voids the caller's
labels in it; a sampled document that moved past its pinned revision is pinned again
while no one labelled it, and reads `drifted` once someone did, as does one a holder
labelled at another revision than its pinned one (a label written while another call
pinned it again). A sampled decision keeps the revision it was mined from. Those rows
copy the item row, with the identity of the admin who drew it; a claim writes them with
its claim rows, which copy the revision it pinned. A claim row keeps that revision when a
later read pins its item again, so a partial privacy removal of the revision takes it.
Every row an action writes names its item's address, so none is written while an
erasure that may have taken a row it names runs (`_insert`). A label or adjudication
names the revision it read each item at; one of an item now pinned at another, whoever
pinned it again, answers `item_changed`, as does one pointing to a drifted or gone item.
An item the caller holds no claim on, or no longer reads, answers `not_assigned`, so the
refusal says nothing of its access list. A label holds spans, pointers and dates, never
an item's words.

Every action waits until every live process runs `DECISION_STRATA_MIGRATION`, since each
can write through that recheck.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from itertools import batched
from typing import Any, Final

from server.auth.context import current_auth
from server.auth.own_namespace import person_behind
from server.core.errors import (
    AuthInsufficientError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_decision_strata import (
    DecisionLabelInput,
    DecisionLabelOutput,
    GoldDecisionIn,
    LabelItemOut,
    PointerIn,
    SpanIn,
)
from server.knowledge.app import record_writes
from server.knowledge.app.decision_strata import (
    admitted,
    item_heads,
    item_out,
    item_texts,
    require_fleet,
    review_ref,
    written_by,
)
from server.knowledge.app.people import PersonUnresolved, folded_person
from server.knowledge.domain import decision_strata as ds
from server.knowledge.domain.discussion import TurnMap
from server.knowledge.store import decision_strata as store
from server.knowledge.store.discussion_turns import turn_maps_many
from server.knowledge.store.documents import RevisionHead
from server.memory.app import decision_sample
from server.memory.app.decision_sample import Review
from server.memory.domain.trust import subject_of

# not a setting: the sets a claim may take that it reads at a time, and at most in all
# before it answers where it stopped
CLAIM_BATCH: Final = 64
CLAIM_READ: Final = 256


def _not_assigned(message: str = "you hold no claim on this item") -> AuthInsufficientError:
    return AuthInsufficientError(message, reason="not_assigned")


def _not_seated() -> PreconditionFailedError:
    return PreconditionFailedError(
        "earlier claims hold this set's seats, and a third seat adjudicates only while an"
        " item's two labels disagree: release the set to give it back",
        reason="not_seated",
    )


# --- who and which task ---------------------------------------------------------------------


async def labeller_of(org: str) -> str:
    """The person the credential stands for, folded onto one spelling, never the body's.
    403 `person_required` with no person behind it; a directory that ties it to two
    accounts refuses it (403), and one that cannot be read answers 503, as a knowledge
    report's writer is resolved: a label is never stored under a spelling that stops
    matching once it folds."""
    subject = person_behind(current_auth())
    try:
        person = await folded_person(org, subject) if subject else ""
    except PersonUnresolved as e:
        raise e.refusal("a label") from e
    if not person:
        raise AuthInsufficientError(
            "labelling needs a person: sign in, or call with a personal token",
            reason="person_required",
        )
    return person


def _task_closed(task_id: str) -> PreconditionFailedError:
    return PreconditionFailedError(
        "no decision sample task is open here; an admin draws one",
        reason="task_closed",
        task_id=task_id,
    )


async def _task(input: DecisionLabelInput) -> dict[str, Any] | None:
    """The task acted on: the named one, else the namespace's open one. None only for a
    `list` that names no task while none is open. A named task of another namespace, or
    of none, is missing (404); any other action without an open task, or naming a
    closed one, answers 409 `task_closed`."""
    if input.task_id:
        row = await store.task(input.org, input.namespace, input.task_id)
        if row is None:
            raise NotFoundError("no decision sample task with this id in the namespace")
    else:
        row = await store.latest_task(input.org, input.namespace)
        if row is not None and row["state"] != "open":
            row = None
        if row is None and input.action == "list":
            return None
    if row is None or (row["state"] != "open" and input.action != "list"):
        raise _task_closed(row["task_id"] if row is not None else "")
    return row


@dataclass(frozen=True, slots=True)
class _Call:
    input: DecisionLabelInput
    labeller: str
    task: Mapping[str, Any]
    started_s: int  # when the call began, for the erasure fence of the rows it copies

    @property
    def org(self) -> str:
        return self.input.org

    @property
    def namespace(self) -> str:
        return self.input.namespace

    @property
    def task_id(self) -> str:
        return str(self.task["task_id"])

    def answer(
        self, items: Sequence[LabelItemOut] = (), *, none_left: bool = False, next_cursor: str = ""
    ) -> DecisionLabelOutput:
        return DecisionLabelOutput(
            task_id=self.task_id,
            task_state=self.task["state"],
            items=list(items),
            none_left=none_left,
            next_cursor=next_cursor,
        )


async def handle_decision_label(input: DecisionLabelInput) -> DecisionLabelOutput:
    started_s = int(time.time())
    await require_fleet()
    labeller = await labeller_of(input.org)
    task = await _task(input)
    if task is None:
        return DecisionLabelOutput(task_state="none")
    call = _Call(input, labeller, task, started_s)
    if task["state"] != "open":  # a `list` of a closed task
        return call.answer()
    return await _ACTIONS[input.action](call)


def label_audit_subject(input: DecisionLabelInput, response: dict[str, Any]) -> dict[str, Any]:
    """What the audit row records: the action, the task and its state, and the items acted
    on by id, never a label."""
    items = response.get("items") or []
    return {
        "org": input.org,
        "namespace": input.namespace,
        "action": input.action,
        "task_id": str(response.get("task_id") or ""),
        "task_state": str(response.get("task_state") or ""),
        "item_id": input.item_id,
        "items": [str(i.get("item_id") or "") for i in items] if input.action == "claim" else [],
    }


# --- a set's rows ---------------------------------------------------------------------------


def _all_items(sets: Iterable[ds.SetRows]) -> list[dict[str, Any]]:
    return [row for s in sets for row in s.items.values()]


def _copied(call: _Call, row: Mapping[str, Any], **changes: Any) -> dict[str, Any]:
    """A row that replaces item row `row`: every column of it, then `changes`."""
    return {k: row[k] for k in store.COLUMNS} | {
        "org": call.org,
        "namespace": call.namespace,
        **changes,
    }


def _marked(call: _Call, row: Mapping[str, Any], row_kind: str, **columns: Any) -> dict[str, Any]:
    """A claim, label or adjudication row of the caller on item row `row`, with the item's
    address and set."""
    return {k: row[k] for k in store.ITEM_COLUMNS} | {
        "org": call.org,
        "namespace": call.namespace,
        "row_kind": row_kind,
        "labeller": call.labeller,
        "body": "",
        "state": "",
        **written_by(default="asserted"),  # a person's own statement
        **columns,
    }


def _claims(call: _Call, rows: Iterable[Mapping[str, Any]], state: str) -> list[dict[str, Any]]:
    """One claim row per item row, every item of a set in one insert, so the caller's rows
    in a set share a state."""
    return [_marked(call, row, "claim", state=state) for row in rows]


def _moved(
    call: _Call, sets: Mapping[str, ds.SetRows], heads: Mapping[ds.Address, RevisionHead]
) -> list[dict[str, Any]]:
    """The rows for the sampled documents of `sets` that moved from under their pinned
    revision (`SetRows.moved`): pinned again while no holder labelled it, `drifted` once
    one did. Each row copies the item row, which takes the change in place too."""
    writes: list[dict[str, Any]] = []
    for s in sets.values():
        for item_id, row in s.items.items():
            head = heads.get(ds.item_address(row))
            live = head.revision if head is not None else 0
            changes: dict[str, Any]
            match s.moved(item_id, live):
                case "drifted":
                    changes = {"state": "drifted"}
                case "pinned_again":
                    changes = {"revision": live}
                case _:
                    continue
            writes.append(_copied(call, row, **changes))
            row.update(changes)
    return writes


async def _insert(call: _Call, rows: Sequence[dict[str, Any]]) -> None:
    """Insert `rows` unless an erasure that may have taken a row they name is unfinished,
    or has finished since the call began: one of the task's namespace or of an item's
    namespace, whose address every row copies, or of the admin who drew the items, whose
    `actor` and `user_id` a copied item row carries. A row written after such an
    erasure's step ran would bring an erased row back."""
    people = {
        who
        for r in rows
        if r["row_kind"] == "item"
        for who in (str(r["user_id"]), subject_of(str(r["actor"])))
    }
    namespaces = {call.namespace} | {str(r["item_namespace"]) for r in rows}
    await asyncio.gather(
        *(
            record_writes.refuse_erased(call.org, ns, call.started_s, people)
            for ns in sorted(namespaces)
        )
    )
    await store.insert_rows(rows)


async def _recheck(call: _Call, sets: dict[str, ds.SetRows]) -> dict[ds.Address, RevisionHead]:
    """Read the caller's `sets` again against their read and the live documents: release a
    set with an item the caller's read no longer admits (dropped from `sets`), and pin
    again or drift each item that moved (`_moved`). The releases are written first, so a
    refusal of the moved items' rows, which copy the drawing admin too, never keeps a set
    the caller lost. Answers the live heads."""
    shown = await admitted(call.org, call.namespace, _all_items(sets.values()))
    lost = [s for s in sets.values() if not shown.issuperset(s.items)]
    for s in lost:
        del sets[s.set_id]
    heads = await item_heads(call.org, _all_items(sets.values()))
    if lost:
        await _insert(call, _claims(call, _all_items(lost), "released"))
    if moved := _moved(call, sets, heads):
        await _insert(call, moved)
    return heads


# --- what the rows say ----------------------------------------------------------------------


_Pair = list[tuple[str, ds.Label]]  # an item's two labels, by its set's two labellers


def _pairs(s: ds.SetRows) -> dict[str, _Pair]:
    """The set's undrifted items with a label by each of its two labellers, and those
    labels."""
    if s.kind != "labelling":
        return {}
    seated = ds.claimants(s.claims, kind=s.kind)
    pairs: dict[str, _Pair] = {}
    for item_id, row in s.items.items():
        effective = ds.effective_labels(seated, s.labels.get(item_id, {}))
        if len(effective) == 2 and row["state"] != "drifted":
            pairs[item_id] = effective
    return pairs


def _asked(pairs: Iterable[_Pair]) -> set[tuple[str, ds.Span]]:
    """The `(item, span)`s whose person comparing each pair's two labels reads."""
    return {
        named for (_, a), (_, b) in pairs for named in ds.compared_people(a.decisions, b.decisions)
    }


def _named(
    items: Mapping[str, Mapping[str, Any]],
    maps: Mapping[ds.Address, TurnMap],
    texts: Mapping[ds.Address, ds.ItemText],
) -> Callable[[str, ds.Span], str]:
    """Who a span of one of `items` names, by its turn map at the pinned revision and its
    text."""

    def person(item: str, span: ds.Span) -> str:
        address = ds.item_address(items[item])
        text = texts.get(address, ds.NO_TEXT).of(span)
        return ds.person_named(span, text, ds.turns_of(maps.get(address)))

    return person


@dataclass(slots=True)
class _Standing:
    """What some sets' rows say now: the turn maps and texts read for them, each
    precision item's review, and whether each item's two labels disagree."""

    maps: dict[ds.Address, TurnMap]
    texts: dict[ds.Address, ds.ItemText]
    reviews: dict[tuple[str, str], Review]
    disputes: dict[str, bool]  # item id -> its two labels disagree

    def turn_map(self, row: Mapping[str, Any]) -> TurnMap | None:
        return self.maps.get(ds.item_address(row))

    def disputed(self, s: ds.SetRows) -> bool:
        """One of the set's items has two labels that disagree."""
        return any(self.disputes.get(i) for i in s.items)

    def seated(self, s: ds.SetRows) -> tuple[str, ...]:
        return ds.claimants(s.claims, kind=s.kind, disputed=self.disputed(s))

    def adjudication(self, s: ds.SetRows, item_id: str) -> ds.Label | None:
        """The item's adjudication by the set's seated third, if any."""
        seated = self.seated(s)
        if len(seated) < 3:
            return None
        return s.adjudications.get(item_id, {}).get(seated[2])

    async def read_texts(self, org: str, rows: Iterable[Mapping[str, Any]]) -> None:
        """Read the text of each row's document at its pinned revision that is not read
        yet: none for a document gone, a copy withheld, or one now at another revision."""
        self.texts |= await item_texts(
            org, (r for r in rows if ds.item_address(r) not in self.texts)
        )

    async def judge(self, org: str, s: ds.SetRows, item_id: str) -> None:
        """Whether the item's two labels disagree, again after one of them changed,
        reading only the texts its names need that are not read yet; the turn maps are
        every item's, as `_standing` read them."""
        pair = _pairs(s).get(item_id)
        if pair is None:
            self.disputes.pop(item_id, None)
            return
        asked = _asked([pair])
        await self.read_texts(org, (s.items[i] for i, span in asked if not span.whole_turn))
        self.disputes[item_id] = ds.disputed(pair, person=_named(s.items, self.maps, self.texts))


async def _standing(
    call: _Call, sets: Mapping[str, ds.SetRows], *, turns: bool = True
) -> _Standing:
    """Read what `sets` need: the names a comparison of two labels needs, the reviews of
    their precision items, and with `turns` every item's turn map at its pinned revision,
    for an answer's turn counts and a label's spans; without, only the maps a name is
    read from. A name is read only where two labellers marked a person at different
    spans."""
    items = {item_id: row for s in sets.values() for item_id, row in s.items.items()}
    pairs = {item_id: pair for s in sets.values() for item_id, pair in _pairs(s).items()}
    asked = _asked(pairs.values())
    mapped = items.keys() if turns else {i for i, span in asked if span.turn}
    precision = [review_ref(r) for r in items.values() if r["item_kind"] == "precision"]
    maps_by_key, texts, reviews = await asyncio.gather(
        turn_maps_many(
            call.org, [(*ds.item_address(items[i]), int(items[i]["revision"])) for i in mapped]
        ),
        item_texts(call.org, (items[i] for i, span in asked if not span.whole_turn)),
        decision_sample.reviews(call.org, precision),
    )
    maps = {(ns, uri): tm for (ns, uri, _), tm in maps_by_key.items()}
    person = _named(items, maps, texts)
    disputes = {item_id: ds.disputed(pair, person=person) for item_id, pair in pairs.items()}
    return _Standing(maps, texts, reviews, disputes)


def _span_in(span: ds.Span) -> SpanIn:
    return SpanIn(turn=span.turn, start=span.start, end=span.end)


def _wire(decisions: Iterable[ds.GoldDecision]) -> list[GoldDecisionIn]:
    return [
        GoldDecisionIn(
            ref=g.ref,
            support=[_span_in(s) for s in g.support],
            maker=_span_in(g.maker) if g.maker is not None else None,
            owner=_span_in(g.owner) if g.owner is not None else None,
            due=g.due,
            same_as=[PointerIn(item_id=p.item, span=_span_in(p.span)) for p in g.same_as],
        )
        for g in decisions
    ]


def _item(
    call: _Call, s: ds.SetRows, row: Mapping[str, Any], standing: _Standing, *, detail: bool
) -> LabelItemOut:
    """Item `row` as the caller sees it; with `detail`, their label (or, for the set's
    seated third, the item's adjudication) and, to that third while the item needs
    adjudication, both labels."""
    item_id = str(row["item_id"])
    tm = standing.turn_map(row)
    out = LabelItemOut(
        **item_out(call.namespace, row).model_dump(),
        state="claimed",
        turns=len(tm.turns) if tm is not None else 0,
    )
    if s.kind == "precision":
        review = standing.reviews.get(review_ref(row))
        out.state = "reviewed" if review is not None and review.outcome != "pending" else "claimed"
        return out
    seated = standing.seated(s)
    effective = ds.effective_labels(seated, s.labels.get(item_id, {}))
    adjudication = standing.adjudication(s, item_id)
    adjudicator = len(seated) == 3 and seated[2] == call.labeller
    out.state = (
        "drifted"
        if row["state"] == "drifted"
        else ds.label_state(
            call.labeller,
            effective,
            agreed=standing.disputes.get(item_id) is False,
            adjudicated=adjudication is not None,
        )
    )
    own = adjudication if adjudicator else s.labels.get(item_id, {}).get(call.labeller)
    out.label_version = own.version if own is not None else 0
    if detail:
        out.label = _wire(own.decisions) if own is not None else []
        if adjudicator and standing.disputes.get(item_id):
            out.other_labels = [_wire(label.decisions) for _, label in effective]
    return out


def _items(
    call: _Call,
    sets: Iterable[ds.SetRows],
    standing: _Standing,
    heads: Mapping[ds.Address, RevisionHead],
    *,
    detail: str = "",
) -> list[LabelItemOut]:
    """Every live item of `sets`, set by set; `detail` names the item answered whole."""
    return [
        _item(call, s, row, standing, detail=row["item_id"] == detail)
        for s in sets
        for row in s.ordered()
        if ds.item_address(row) in heads and (not detail or row["item_id"] == detail)
    ]


# --- the actions ----------------------------------------------------------------------------


async def list_claims(call: _Call) -> DecisionLabelOutput:
    """A page of the caller's claimed sets of the kind, by set id, read again, by
    reference."""
    limit = call.input.limit
    held = await store.held_by(
        call.org,
        call.namespace,
        call.task_id,
        call.labeller,
        call.input.item_kind,
        after=call.input.cursor,
        limit=limit + 1,
    )
    page = held[:limit]
    sets = ds.set_rows(await store.set_rows(call.org, call.namespace, call.task_id, page))
    heads = await _recheck(call, sets)
    standing = await _standing(call, sets)
    items = _items(call, sorted(sets.values(), key=lambda s: s.set_id), standing, heads)
    return call.answer(items, next_cursor=page[-1] if len(held) > limit else "")


@dataclass(slots=True)
class _Scan:
    """A claim's view of the task's sets of one kind."""

    items: dict[str, list[dict[str, Any]]] = field(default_factory=lambda: defaultdict(list))
    claims: dict[str, list[ds.ClaimRow]] = field(default_factory=lambda: defaultdict(list))
    order: dict[str, int] = field(default_factory=dict)  # set -> its place in the hash order
    claimed: set[str] = field(default_factory=set)  # sets the caller ever claimed

    def holders(self, set_id: str, role: ds.ClaimState | None = None) -> tuple[str, ...]:
        return ds.holders(self.claims.get(set_id, ()), role=role)

    def role(self, set_id: str, kind: str) -> ds.ClaimState:
        """What a claim of the set holds it to do: adjudicate once two hold a labelling
        set to label it, else label it."""
        full = len(self.holders(set_id, "held")) >= ds.SEATS[kind]
        return "adjudicating" if full and kind == "labelling" else "held"


async def _scan(call: _Call) -> _Scan:
    seed = ds.rule_from_json(str(call.task["body"])).seed
    rows = await store.claim_scan(
        call.org,
        call.namespace,
        call.task_id,
        kind=call.input.item_kind,
        labeller=call.labeller,
        seed=seed,
    )
    out = _Scan()
    for r in rows:
        set_id = str(r["set_id"])
        if r["row_kind"] == "item":
            out.items[set_id].append(r)
            out.order[set_id] = int(r["h"])
        else:
            out.claims[set_id].append(ds.ClaimRow.of(r))
            if r["labeller"] == call.labeller:
                out.claimed.add(set_id)
    return out


async def _with_room(call: _Call, scan: _Scan, part: Sequence[str]) -> list[str]:
    """The sets of `part` with a seat for the caller, in order. A precision item has one
    while no one holds it and no person's review of its decision stands; a labelling set
    while fewer than two hold it to label it, or two do, one of its items needs
    adjudication and no one holds it to adjudicate."""
    if call.input.item_kind == "precision":
        free = [s for s in part if not scan.holders(s)]
        reviews = await decision_sample.reviews(
            call.org, [review_ref(r) for s in free for r in scan.items[s]]
        )
        return [
            s
            for s in free
            if all(reviews[review_ref(r)].outcome == "pending" for r in scan.items[s])
        ]
    full = [
        s
        for s in part
        if scan.role(s, "labelling") == "adjudicating" and not scan.holders(s, "adjudicating")
    ]
    disputed: set[str] = set()
    if full:
        sets = ds.set_rows(await store.set_rows(call.org, call.namespace, call.task_id, full))
        standing = await _standing(call, sets, turns=False)
        disputed = {s.set_id for s in sets.values() if standing.disputed(s)}
    return [s for s in part if scan.role(s, "labelling") == "held" or s in disputed]


def _eligible(call: _Call, scan: _Scan) -> list[str]:
    """The sets the caller may take, in their own hash order of the task's sets, past the
    set `cursor` names: sets they never claimed, with an undrifted item. A cursor that
    names no set of the kind reads from the first."""

    def place(s: str) -> tuple[int, str]:
        return scan.order[s], s

    after = place(call.input.cursor) if call.input.cursor in scan.order else (-1, "")
    return sorted(
        (
            s
            for s in scan.order
            if place(s) > after
            and s not in scan.claimed
            and any(r["state"] != "drifted" for r in scan.items[s])
        ),
        key=place,
    )


async def _choose(
    call: _Call, scan: _Scan
) -> tuple[list[str], dict[ds.Address, RevisionHead], str]:
    """Up to `count` of the sets the caller may take (`_eligible`) with a seat free, whose
    every item their read admits and one of which is live. The sets are read
    `CLAIM_BATCH` at a time, and at most `CLAIM_READ` of them, so the reads a claim makes
    are bounded whatever the task holds. With the live heads of the sets checked, and the
    set the claim stopped at: the last it took once it took `count`, else the last it
    read; '' once that is the last set the caller may take."""
    eligible = _eligible(call, scan)
    if not eligible:
        return [], {}, ""
    ahead = eligible[:CLAIM_READ]
    count = call.input.count
    chosen: list[str] = []
    heads: dict[ds.Address, RevisionHead] = {}
    for part in batched(ahead, CLAIM_BATCH):
        room = await _with_room(call, scan, part)
        rows = [r for s in room for r in scan.items[s]]
        found, shown = await asyncio.gather(
            item_heads(call.org, rows), admitted(call.org, call.namespace, rows)
        )
        heads |= found
        chosen += [
            s
            for s in room
            if all(r["item_id"] in shown for r in scan.items[s])
            and any(r["state"] != "drifted" and ds.item_address(r) in found for r in scan.items[s])
        ]
        if len(chosen) >= count:
            break
    stop = chosen[count - 1] if len(chosen) >= count else ahead[-1]
    return chosen[:count], heads, "" if stop == eligible[-1] else stop


async def claim(call: _Call) -> DecisionLabelOutput:
    """Seat the caller in up to `count` sets of the kind (`_choose`). The chosen sets are
    read whole and their moved items pinned again or drifted, as every recheck does,
    before any claim row is written: the claim rows copy the revision their item is
    pinned at, and an erasure that refuses those rows (`_insert`) refuses the claim with
    nothing written. Every item of a set is claimed in one insert with the copies, to
    label it or, once two hold it to label it, to adjudicate it; then the sets are read
    again, and a set where the write did not seat the caller is released whole.
    `next_cursor` names the set the claim stopped at, for the next claim to read on from;
    `none_left` says it kept none and read every set left."""
    scan = await _scan(call)
    chosen, heads, stop = await _choose(call, scan)
    if not chosen:
        return call.answer(none_left=not stop, next_cursor=stop)
    picked = ds.set_rows(await store.set_rows(call.org, call.namespace, call.task_id, chosen))
    moved = _moved(call, picked, heads)
    kind = call.input.item_kind
    claims = (
        row
        for s in picked.values()
        for row in _claims(call, s.items.values(), scan.role(s.set_id, kind))
    )
    await _insert(call, [*moved, *claims])
    sets = ds.set_rows(await store.set_rows(call.org, call.namespace, call.task_id, chosen))
    standing = await _standing(call, sets)
    lost = [s for s in sets.values() if call.labeller not in standing.seated(s)]
    if lost:
        await _insert(call, _claims(call, _all_items(lost), "released"))
    gone = {s.set_id for s in lost}
    kept = [sets[s] for s in chosen if s in sets and s not in gone]
    items = _items(call, kept, standing, heads)
    return call.answer(items, none_left=not kept and not stop, next_cursor=stop)


async def _one(call: _Call) -> tuple[ds.SetRows, dict[str, Any], dict[ds.Address, RevisionHead]]:
    """The set holding the named item, read again, while the caller holds a claim on it
    and the item is live; else 403 `not_assigned`, whatever the reason. With the item's
    row and the live heads."""
    item_id = call.input.item_id
    sets = ds.set_rows(await store.item_set_rows(call.org, call.namespace, call.task_id, item_id))
    s = next(iter(sets.values()), None)
    if s is None or item_id not in s.items or not s.holds(call.labeller):
        raise _not_assigned()
    heads = await _recheck(call, sets)
    if s.set_id not in sets or ds.item_address(s.items[item_id]) not in heads:
        raise _not_assigned()
    return s, s.items[item_id], heads


async def get(call: _Call) -> DecisionLabelOutput:
    """One claimed item by reference, with the caller's label. It reads no decision."""
    s, _, heads = await _one(call)
    standing = await _standing(call, {s.set_id: s})
    return call.answer(_items(call, [s], standing, heads, detail=call.input.item_id))


async def release(call: _Call) -> DecisionLabelOutput:
    """Give back the set holding the named item, every item of it."""
    sets = ds.set_rows(
        await store.item_set_rows(call.org, call.namespace, call.task_id, call.input.item_id)
    )
    s = next(iter(sets.values()), None)
    if s is None or call.input.item_id not in s.items or not s.holds(call.labeller):
        raise _not_assigned()
    await _insert(call, _claims(call, s.items.values(), "released"))
    return call.answer()


async def _set_items(call: _Call, s: ds.SetRows, standing: _Standing) -> dict[str, ds.Item]:
    """The set's items as the gold check reads them, at their pinned revisions: an item
    with no turn map by the length of the text a read serves of it, read unless the
    standing read it."""
    await standing.read_texts(
        call.org, (r for r in s.items.values() if standing.turn_map(r) is None)
    )
    return {
        item_id: ds.label_item(
            item_id,
            origin=str(row["origin"]),
            set_id=s.set_id,
            scope=item_id if row["per_item"] else str(row["item_namespace"]),
            turns=ds.turns_of(standing.turn_map(row)),
            text_chars=len(standing.texts.get(ds.item_address(row), ds.NO_TEXT).served),
        )
        for item_id, row in s.items.items()
    }


def _gold_json(d: GoldDecisionIn, item_id: str) -> dict[str, Any]:
    raw = d.model_dump(mode="json", exclude_none=True)
    raw["same_as"] = [{"item": p["item_id"], "span": p["span"]} for p in raw["same_as"]]
    return raw | {"item": item_id}


async def _checked(call: _Call, s: ds.SetRows, standing: _Standing) -> tuple[ds.GoldDecision, ...]:
    """The sent decisions as gold of the item: every span inside its item at the pinned
    revision, every pointer to another item of the set. A pointer resolves to a decision
    once the set's gold is settled, so the items label in any order. 422
    `invalid_labels` with one line per problem in `lines`."""
    lines: list[str] = []
    gold: list[ds.GoldDecision] = []
    for n, d in enumerate(call.input.decisions):
        try:
            gold.append(ds.gold_from_json(_gold_json(d, call.input.item_id)))
        except ValueError as e:
            lines.append(f"decisions[{n}].{e}")
    if not lines:
        lines = ds.check_gold(await _set_items(call, s, standing), gold, resolve=False)
    if lines:
        raise ValidationError(
            "the label does not fit its item", reason="invalid_labels", lines=lines
        )
    return tuple(gold)


def _writing(call: _Call, row_kind: str) -> AbstractAsyncContextManager[bool]:
    """One write of the caller's label or adjudication of the item at a time."""
    key = [call.org, call.namespace, call.task_id, call.input.item_id, call.labeller]
    return record_writes.claim(f"decision-strata-{row_kind}:" + json.dumps(key))


def _unchanged(
    call: _Call, s: ds.SetRows, row: Mapping[str, Any], heads: Mapping[ds.Address, RevisionHead]
) -> None:
    """409 `item_changed` for a drifted item; for a pointer to one, or to one whose
    document is gone (not in `heads`), of any origin, naming each such item in `items`,
    since no read serves its pinned revision for a span to be checked in; and for an item
    of the set the decisions are read from (the labelled one, or one a pointer names)
    pinned now at another revision than the one `revisions` says it was read at, whoever
    pinned it again: its spans were read in other text. The refusal names each such
    item's pinned revision in `revisions`. An item of them `revisions` does not name is
    422 `invalid_labels`."""
    if row["state"] == "drifted":
        raise PreconditionFailedError(
            "the item's document changed after it was labelled", reason="item_changed"
        )
    named = {call.input.item_id, *(p.item_id for d in call.input.decisions for p in d.same_as)}
    if changed := sorted(
        i
        for i in named & s.items.keys()
        if s.items[i]["state"] == "drifted" or ds.item_address(s.items[i]) not in heads
    ):
        raise PreconditionFailedError(
            "an item a pointer names changed after it was labelled, or is gone: point to"
            " another item of the set that states the decision",
            reason="item_changed",
            items=changed,
        )
    pinned = {item: int(s.items[item]["revision"]) for item in sorted(named & s.items.keys())}
    read = call.input.revisions
    if unsent := [item for item in pinned if item not in read]:
        raise ValidationError(
            "name the revision each item the label is read from was read at",
            reason="invalid_labels",
            lines=[f"revisions: no revision of item {item}" for item in unsent],
        )
    if moved := {item: revision for item, revision in pinned.items() if read[item] != revision}:
        raise PreconditionFailedError(
            "an item the label is read from is pinned at another revision than the one it"
            " was read at: read it again and label it at that revision",
            reason="item_changed",
            revisions=moved,
        )


def _seat(call: _Call, s: ds.SetRows, standing: _Standing, row_kind: str) -> None:
    """The caller's seat in the set allows the write: a label by one of its two
    labellers while the other's label of the item is not in (409 `both_labelled`
    otherwise: a labeller shown whether the two agree never rewrites theirs to match),
    an adjudication by its adjudicator of an item whose two labels disagree (409
    `not_disputed` otherwise). A holder who claimed the set to do the other is 403
    `not_assigned`; one past the seats of their role is 409 `not_seated`."""
    labelling = row_kind == "label"
    holding = ds.holders(s.claims, role="held" if labelling else "adjudicating")
    if call.labeller not in holding:  # `_one` found the caller holding the set
        raise _not_assigned(
            "you hold this set to adjudicate: send the adjudicate action"
            if labelling
            else "you label this set: its third claimant adjudicates"
        )
    if holding.index(call.labeller) >= (ds.SEATS["labelling"] if labelling else 1):
        raise _not_seated()
    if labelling and call.input.item_id in standing.disputes:  # judged once both are in
        raise PreconditionFailedError(
            "both labels of the item are in, so neither changes now: its adjudicator"
            " settles a disagreement",
            reason="both_labelled",
        )
    if not labelling and not standing.disputes.get(call.input.item_id):
        raise PreconditionFailedError(
            "the item's two labels do not disagree", reason="not_disputed"
        )


async def _write(call: _Call, row_kind: str) -> DecisionLabelOutput:
    """`label` or `adjudicate` the named item: checked, under the item's write claim, by
    the seat the write needs (`_seat`), and only over the version `if_version` names (0:
    none yet), else 409 `stale`. A precision item takes no label (422
    `review_in_queue`), and a changed item none either (409 `item_changed`, `_unchanged`).
    Answers as `get`, from the rows and the standing it read."""
    item_id = call.input.item_id
    async with _writing(call, row_kind) as mine:
        if not mine:
            raise OverloadedError("another write of this label is running; retry", retry_after_s=5)
        s, row, heads = await _one(call)
        if s.kind == "precision":
            raise ValidationError(
                "a sampled decision is reviewed with decision.review, not labelled",
                reason="review_in_queue",
            )
        _unchanged(call, s, row, heads)
        standing = await _standing(call, {s.set_id: s})
        _seat(call, s, standing, row_kind)
        gold = await _checked(call, s, standing)
        marks = (s.labels if row_kind == "label" else s.adjudications)[item_id]
        version = marks[call.labeller].version if call.labeller in marks else 0
        if call.input.if_version != version:
            raise PreconditionFailedError(
                "the label changed since you read it", reason="stale", label_version=version
            )
        label = ds.Label(version + 1, gold)
        await _insert(call, [_marked(call, row, row_kind, body=ds.label_to_json(label))])
        marks[call.labeller] = label
    if row_kind == "label":
        await standing.judge(call.org, s, item_id)
    return call.answer(_items(call, [s], standing, heads, detail=item_id))


async def label(call: _Call) -> DecisionLabelOutput:
    return await _write(call, "label")


async def adjudicate(call: _Call) -> DecisionLabelOutput:
    return await _write(call, "adjudication")


_ACTIONS: Final[Mapping[str, Callable[[_Call], Awaitable[DecisionLabelOutput]]]] = {
    "list": list_claims,
    "claim": claim,
    "get": get,
    "label": label,
    "adjudicate": adjudicate,
    "release": release,
}
