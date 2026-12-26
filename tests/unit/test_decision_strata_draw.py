"""knowledge.suites.decision_sample without ClickHouse: the stated rule and its sentence,
the input bounds, the draw per origin in the seeded hash order with linked sets, the
fleet gate before any statement, one open task at a time, the reader's checks of the
items a reply names, and erasure's reach into loom.decision_strata."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError as InputError

from server.auth import machines
from server.core.ch import sequential_reads_active
from server.core.errors import (
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.paths import MIGRATIONS_DIR
from server.erasure.app import saga_steps
from server.erasure.store import census, mutations, predicates, steps_ledgers
from server.knowledge.api.models_decision_strata import DecisionSampleInput, SampleRuleIn
from server.knowledge.app import decision_strata as app
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.domain import decision_strata as ds
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store.documents import RevisionHead
from server.memory.app import decision_sample
from server.memory.app.decision_sample import Review
from server.memory.domain.lineage import EXTRACTOR_AGENT, ITEM_TYPES, origin_of
from server.memory.store.records import DecisionRecord

TABLE = "loom.decision_strata"
SINCE = datetime(2027, 1, 1, tzinfo=UTC)
UNTIL = datetime(2027, 3, 31, tzinfo=UTC)


def _rule(**changes: Any) -> ds.SampleRule:
    base: dict[str, Any] = {
        "origins": ("meeting", "chat", "email", "issue", "document"),
        "precision_per_origin": 100,
        "documents_per_origin": 30,
        "linked": True,
        "since": SINCE,
        "until": UNTIL,
        "sources": (),
        "seed": 4821,
    }
    return ds.SampleRule(**(base | changes))


def _input(action: str = "get", **fields: Any) -> DecisionSampleInput:
    return DecisionSampleInput(org="acme", namespace="policies", action=action, **fields)


# --- the rule -------------------------------------------------------------------------------


def test_the_rule_text_states_the_defaults() -> None:
    assert ds.rule_text(_rule()) == (
        "Per origin (meeting, chat, email, issue, document), the first 100 mined decisions"
        " and the first 30 documents of every source that is not rolling and either mines"
        " decisions or is mirrored, with item time from 2027-01-01 to 2027-03-31, in the"
        " order of a hash of seed 4821 and each decision's key or document's address; each"
        " sampled document's set adds up to 3 documents linked to it."
    )


def test_the_rule_text_states_a_narrowed_rule() -> None:
    rule = _rule(
        origins=("chat",),
        precision_per_origin=0,
        documents_per_origin=5,
        linked=False,
        since=datetime(2027, 2, 1, 9, 30, tzinfo=UTC),
        sources=("wiki", "tickets"),
        seed=7,
    )
    assert ds.rule_text(rule) == (
        "Per origin (chat), the first 0 mined decisions and the first 5 documents of the"
        " sources wiki, tickets that are not rolling and either mine decisions or are"
        " mirrored, with item time from 2027-02-01 09:30:00 UTC to 2027-03-31, in the order"
        " of a hash of seed 7 and each decision's key or document's address."
    )


def test_the_task_body_reads_back_as_the_rule_and_as_the_wire_rule() -> None:
    rule = _rule(origins=("meeting", "document"), sources=("wiki",))
    body = ds.rule_to_json(rule)
    assert ds.rule_from_json(body) == rule
    wire = app.wire_rule(ds.rule_from_json(body))
    assert (wire.origins, wire.sources, wire.seed) == (["meeting", "document"], ["wiki"], 4821)
    assert wire.since == SINCE and wire.until == UNTIL


def test_an_item_id_is_fixed_per_task_and_item() -> None:
    one = ds.sampled_id("t1", "labelling", "policies", "doc://a")
    assert one == ds.sampled_id("t1", "labelling", "policies", "doc://a")
    assert len(one) == 32
    assert (
        len(
            {
                one,
                ds.sampled_id("t2", "labelling", "policies", "doc://a"),
                ds.sampled_id("t1", "precision", "policies", "doc://a"),
                ds.sampled_id("t1", "labelling", "policies-mirror", "doc://a"),
                ds.sampled_id("t1", "labelling", "policies", "doc://b"),
            }
        )
        == 5
    )


@pytest.mark.parametrize(
    "rule",
    [
        {"origins": ["meeting", "chat", "email", "issue", "document", "meeting"]},
        {"origins": ["voice"]},
        {"precision_per_origin": 501},
        {"documents_per_origin": -1},
        {"documents_per_origin": 201},
        {"sources": [f"s{i}" for i in range(33)]},
        {"seed": ds.SEED_MAX + 1},
        {"since": "2027-01-01T00:00:00"},  # a time with no zone
    ],
)
def test_a_rule_out_of_bounds_is_refused(rule: dict[str, Any]) -> None:
    with pytest.raises(InputError):
        SampleRuleIn.model_validate(rule)


@pytest.mark.parametrize("action", ["get", "close"])
def test_a_rule_with_another_action_is_refused(action: str) -> None:
    with pytest.raises(InputError, match="draw"):
        _input(action, rule=SampleRuleIn())
    assert _input("draw", rule=SampleRuleIn()).rule == SampleRuleIn()


def test_a_task_id_with_a_draw_is_refused() -> None:
    with pytest.raises(InputError, match="task_id"):
        _input("draw", task_id="t1")
    assert _input("close", task_id="t1").task_id == "t1"


def test_the_rule_resolves_every_default() -> None:
    before = datetime.now(UTC)
    rule = app.resolve_rule(SampleRuleIn(), ["wiki"])
    assert rule.origins == ("meeting", "chat", "email", "issue", "document")
    assert (rule.precision_per_origin, rule.documents_per_origin, rule.linked) == (100, 30, True)
    assert before <= rule.until <= datetime.now(UTC)
    assert rule.until - rule.since == timedelta(days=ds.WINDOW_DAYS_DEFAULT)
    assert rule.sources == () and 0 <= rule.seed <= ds.SEED_MAX
    asked = SampleRuleIn(origins=["document", "meeting"], sources=["wiki", "wiki"], seed=3)
    narrowed = app.resolve_rule(asked, ["wiki"])
    assert (narrowed.origins, narrowed.sources, narrowed.seed) == (
        ("meeting", "document"),
        ("wiki",),
        3,
    )


@pytest.mark.parametrize(
    ("since", "until"),
    [
        (UNTIL, UNTIL),
        (UNTIL, SINCE),
        (SINCE, SINCE + timedelta(days=ds.WINDOW_DAYS_MAX, seconds=1)),
    ],
)
def test_an_empty_or_too_wide_window_is_refused(since: datetime, until: datetime) -> None:
    with pytest.raises(ValidationError) as e:
        app.resolve_rule(SampleRuleIn(since=since, until=until), [])
    assert e.value.extra["reason"] == "window"


def test_a_source_the_namespace_does_not_hold_is_refused() -> None:
    with pytest.raises(ValidationError) as e:
        app.resolve_rule(SampleRuleIn(sources=["wiki", "tickets"]), ["wiki"])
    assert e.value.extra == {"reason": "unknown_source", "source": "tickets"}


# --- the origin keys ------------------------------------------------------------------------

_METADATA = [
    {"ingested_format": "transcript", "source_kind": "recording", "title": "Weekly"},
    {"ingested_format": "transcript"},
    {"source_kind": "slack", "channel": "C1", "source_item_type": "slack_thread"},
    {"source_kind": "slack"},
    {"source_kind": "mail", "source_item_type": "email_thread"},
    {"source_kind": "issues", "source_item_type": "issue_thread", "number": 4},
    *({"source_item_type": t} for t in ITEM_TYPES),
    {"ingested_format": "pdf", "title": "Handbook", "source_modified_at": "2027-01-02"},
    {},
    {"source_kind": "notion", "page_id": "p1", "author_tags": ["a"], "extra": {"x": 1}},
]


@pytest.mark.parametrize("metadata", _METADATA)
def test_a_document_reads_the_same_origin_cut_to_its_origin_keys(
    metadata: dict[str, Any],
) -> None:
    cut = {k: metadata[k] for k in ds.ORIGIN_KEYS if k in metadata}
    assert origin_of(cut, widened=True) == origin_of(metadata, widened=True)
    row = {k: str(metadata.get(k, "")) for k in ds.ORIGIN_KEYS}
    assert app._origin(row) == origin_of(metadata, widened=True)


# --- the sources drawn ----------------------------------------------------------------------


def _source(name: str, kind: str = "notion", **fields: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org="acme", namespace="policies", name=name, kind=kind, source_id=name, **fields
    )


def test_a_draw_takes_the_mined_and_the_mirrored_sources_that_are_not_rolling() -> None:
    """Fails when a draw takes a source the miner skips that is not mirrored, or a rolling
    one, or leaves out a mined or a mirrored source that keeps its copies."""
    mirrored = {"access": "mirrored"}
    assigned = {"credential_mode": "worker", "worker_subject": "sa:scout"}
    assert app.drawn_from(_source("wiki"))
    assert app.drawn_from(_source("pages", credential_mode="connected", **mirrored))
    assert app.drawn_from(_source("notes", "mcp", **assigned, **mirrored))
    assert not app.drawn_from(_source("wiki", mine_decisions=False))
    assert not app.drawn_from(_source("notes", "mcp", **assigned))  # written by a worker
    # Its kind's terms keep a copy for a window, the mirrored one's too.
    assert not app.drawn_from(_source("drive", "gdrive"))
    assert not app.drawn_from(_source("drive", "gdrive", **mirrored))
    # Attested and setting no window, it keeps its copies as any source, and is mined.
    attested = {"terms_attestation": {"at": "2027-01-01T00:00:00+00:00", "sha256": "0" * 64}}
    assert app.drawn_from(_source("drive", "gdrive", kind_options=attested))
    assert not app.drawn_from(
        _source("drive", "gdrive", kind_options={**attested, "rolling_days": 30})
    )


# --- the fleet gate -------------------------------------------------------------------------


def test_the_gate_names_the_migration_that_adds_the_table() -> None:
    made = [
        path.name
        for path in MIGRATIONS_DIR.glob("*.sql")
        if f"CREATE TABLE IF NOT EXISTS {TABLE}" in path.read_text(encoding="utf-8")
    ]
    assert made == [f"{ds.DECISION_STRATA_MIGRATION:03d}_decision_strata.sql"]


@pytest.fixture
def no_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every store call fails the test: what is checked runs before any statement."""

    async def refuse(*_: Any, **__: Any) -> Any:
        raise AssertionError("a statement ran before the fleet gate")

    for name in ("insert_rows", "latest_task", "task", "items_page", "progress"):
        monkeypatch.setattr(app.store, name, refuse)
    monkeypatch.setattr(app, "list_sources", refuse)
    monkeypatch.setattr(app.leases, "holding", refuse)


@pytest.fixture
def fleet_behind(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    asked: list[int] = []

    async def fleet_at(ch: Any, migration: int) -> bool:
        asked.append(migration)
        return False

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(app, "get_client", lambda: object())
    return asked


async def test_the_gate_refuses_until_the_fleet_runs_the_migration(
    fleet_behind: list[int],
) -> None:
    with pytest.raises(OverloadedError) as e:
        await app.require_fleet()
    assert e.value.extra["reason"] == "rollout_incomplete"
    assert e.value.extra["retry_after_s"] == 30
    assert fleet_behind == [ds.DECISION_STRATA_MIGRATION]


@pytest.mark.usefixtures("no_statement")
async def test_a_draw_and_a_close_are_gated_before_any_statement(
    fleet_behind: list[int],
) -> None:
    with pytest.raises(OverloadedError):
        await app.handle_decision_sample(_input("draw"))
    for task_id in ("", "t1"):  # the latest task, and a named one
        with pytest.raises(OverloadedError):
            await app.handle_decision_sample(_input("close", task_id=task_id))
    assert fleet_behind == [ds.DECISION_STRATA_MIGRATION] * 3


# --- one task at a time ---------------------------------------------------------------------


def _task_row(state: str = "open", rule: ds.SampleRule | None = None) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "policies",
        "task_id": "t1",
        "row_kind": "task",
        "item_id": "",
        "state": state,
        "body": ds.rule_to_json(rule or _rule()),
        "expires_at": datetime(2027, 4, 1) + timedelta(days=ds.TASK_DAYS),
    }


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The fleet runs the migration and the draw's claim is held."""
    claims: list[str] = []

    async def fleet() -> None:
        return None

    @asynccontextmanager
    async def holding(name: str, *, ttl_s: float, **_: Any) -> AsyncIterator[bool]:
        claims.append(name)
        yield True

    monkeypatch.setattr(app, "require_fleet", fleet)
    monkeypatch.setattr(app.leases, "holding", holding)
    return claims


async def test_a_second_draw_while_a_task_is_open_is_refused(
    held: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def latest_task(org: str, namespace: str) -> dict[str, Any]:
        return _task_row()

    monkeypatch.setattr(app.store, "latest_task", latest_task)
    with pytest.raises(PreconditionFailedError) as e:
        await app.draw(_input("draw"))
    assert e.value.status_code == 409
    assert (e.value.extra["reason"], e.value.extra["task_id"]) == ("task_open", "t1")
    assert held == ['decision-strata:["acme", "policies"]']


async def test_a_draw_while_another_draw_holds_the_claim_answers_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fleet() -> None:
        return None

    @asynccontextmanager
    async def holding(name: str, *, ttl_s: float, **_: Any) -> AsyncIterator[bool]:
        yield False

    monkeypatch.setattr(app, "require_fleet", fleet)
    monkeypatch.setattr(app.leases, "holding", holding)
    with pytest.raises(OverloadedError) as e:
        await app.draw(_input("draw"))
    assert (e.value.extra["reason"], e.value.extra["retry_after_s"]) == ("draw_busy", 5)


@pytest.mark.parametrize("action", ["get", "close"])
async def test_a_namespace_that_never_drew_answers_none_and_writes_nothing(
    action: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fleet() -> None:
        return None

    async def latest_task(org: str, namespace: str) -> None:
        return None

    async def refuse(*_: Any, **__: Any) -> Any:
        raise AssertionError("nothing is written")

    monkeypatch.setattr(app, "require_fleet", fleet)
    monkeypatch.setattr(app.store, "latest_task", latest_task)
    monkeypatch.setattr(app.store, "insert_rows", refuse)
    out = await app.handle_decision_sample(_input(action))
    assert (out.state, out.task_id, out.origins, out.rule) == ("none", "", {}, None)


async def test_a_named_task_of_no_row_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def task(org: str, namespace: str, task_id: str) -> None:
        return None

    monkeypatch.setattr(app.store, "task", task)
    with pytest.raises(NotFoundError):
        await app.handle_decision_sample(_input("get", task_id="t9"))


async def test_a_close_copies_the_task_row_and_a_second_close_writes_nothing(
    held: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    written: list[dict[str, Any]] = []

    async def insert_rows(rows: Sequence[dict[str, Any]]) -> None:
        written.extend(rows)

    stored = [_task_row()]

    async def task(org: str, namespace: str, task_id: str) -> dict[str, Any]:
        return stored[-1]

    monkeypatch.setattr(app.store, "insert_rows", insert_rows)
    monkeypatch.setattr(app.store, "task", task)
    closed = await app.close(_input("close", task_id="t1"))
    assert written == [closed] and closed == {**stored[0], "state": "closed"}
    stored.append(closed)
    assert await app.close(_input("close", task_id="t1")) is closed
    assert len(written) == 1


# --- the draw -------------------------------------------------------------------------------


def _doc(namespace: str, uri: str, h: int, **origin: str) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "source_uri": uri,
        "source_name": "wiki",
        "h": h,
        **{k: origin.get(k, "") for k in ds.ORIGIN_KEYS},
    }


MEETING = {"ingested_format": "transcript"}
CHAT = {"source_kind": "slack"}


@pytest.fixture
def drawn(held: list[str], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A namespace with a mirror: 4 chat and 2 meeting documents of its own, one per-item
    meeting document, three mined decisions, one of whose records the caller cannot read,
    and links from the first meeting. `withheld` is what the draw's withhold term is the
    `sql` of."""
    seen: dict[str, Any] = {
        "rows": [],
        "linked_reads": [],
        "withheld": Withheld(),
        "withheld_of": [],
    }

    async def withheld(org: str, namespaces: list[str], **_: Any) -> Withheld:
        seen["withheld_of"].append(namespaces)
        return seen["withheld"]

    async def latest_task(org: str, namespace: str) -> None:
        return None

    async def list_sources(org: str, namespace: str) -> list[KnowledgeSource]:
        return [_source("wiki"), _source("drive", "gdrive"), _source("off", mine_decisions=False)]

    async def mirrors_of(org: str, namespaces: list[str], *, live_only: bool) -> dict[str, str]:
        return {"policies-mirror": "policies"}

    async def mined_candidates(org: str, namespaces: list[str], **kw: Any) -> list[dict]:
        seen["mined"] = (namespaces, kw)
        return [
            {
                "origin": "meeting",
                "namespace": "policies",
                "memory_key": "decision:adopt",
                "memory_id": "m1",
                "doc_namespace": "policies",
                "source_uri": "doc://m1",
                "doc_revision": 4,
                "source_name": "wiki",
            },
            {
                "origin": "meeting",
                "namespace": "policies",
                "memory_key": "decision:drop",
                "memory_id": "m2",
                "doc_namespace": "policies-mirror",
                "source_uri": "doc://p1#src",
                "doc_revision": 2,
                "source_name": "wiki",
            },
            {
                "origin": "chat",
                "namespace": "policies",
                "memory_key": "decision:hidden",
                "memory_id": "m3",
                "doc_namespace": "policies",
                "source_uri": "doc://c1",
                "doc_revision": 1,
                "source_name": "wiki",
            },
        ]

    async def people_stated(org: str, refs: list[tuple[str, str]]) -> dict:
        # The caller's read returns no record of `decision:hidden`.
        return {
            ("policies", "decision:adopt"): {"maker": True, "owner": False, "due": True},
            ("policies", "decision:drop"): {"maker": False, "owner": False, "due": False},
        }

    async def document_candidates(
        org: str, namespaces: list[str], sources: Sequence[str], **kw: Any
    ) -> list[dict[str, Any]]:
        seen["candidates"] = (namespaces, list(sources), kw)
        return [
            *(_doc("policies", f"doc://c{i}", 10 + i, **CHAT) for i in range(4)),
            _doc("policies", "doc://m1", 1, **MEETING),
            _doc("policies", "doc://m2", 20, **MEETING),
            _doc("policies-mirror", "doc://p1#src", 5, **MEETING),
            _doc("policies", "doc://dead", 0, **CHAT),
        ]

    async def revision_heads(org: str, namespace: str, uris: list[str]) -> dict:
        return {u: RevisionHead(7, 1, 10) for u in uris if u not in ("doc://dead", "doc://gone")}

    async def linked_addresses(
        org: str, namespace: str, keys: list[int], *, seed: int, per: int
    ) -> list[dict[str, Any]]:
        seen["linked_reads"].append((namespace, len(keys), per))
        m1 = app.addresses.key(org, "doc://m1")
        others = ["doc://c0", "doc://gone", "doc://l1", "doc://l2", "doc://l3", "doc://l4"]
        return [_link(org, m1, u) for u in others]

    async def documents_at(
        org: str, namespace: str, sources: Sequence[str], addresses: Sequence[str], **kw: Any
    ) -> list[dict[str, Any]]:
        seen["named"] = (namespace, list(sources), list(addresses), kw)
        # `doc://L1` cuts as `doc://l1` does, but is another address: its key tells it apart.
        return [_doc(namespace, uri, 0, **CHAT) for uri in [*addresses, "doc://L1"]]

    async def insert_rows(rows: Sequence[dict[str, Any]]) -> None:
        # The client takes the column list from the first row and refuses a row with others.
        assert all(r.keys() == rows[0].keys() for r in rows)
        seen["rows"].extend(rows)

    async def get(input: DecisionSampleInput, row: dict[str, Any]) -> Any:
        return SimpleNamespace(task_id=row["task_id"], row=row)

    monkeypatch.setattr(app.copy_freshness, "withheld", withheld)
    monkeypatch.setattr(app.store, "latest_task", latest_task)
    monkeypatch.setattr(app, "list_sources", list_sources)
    monkeypatch.setattr(app, "mirrors_of", mirrors_of)
    monkeypatch.setattr(app.decision_sample, "mined_candidates", mined_candidates)
    monkeypatch.setattr(app.decision_sample, "people_stated", people_stated)
    monkeypatch.setattr(app.store, "document_candidates", document_candidates)
    monkeypatch.setattr(app.documents, "revision_heads", revision_heads)
    monkeypatch.setattr(app.store, "linked_addresses", linked_addresses)
    monkeypatch.setattr(app.store, "documents_at", documents_at)
    monkeypatch.setattr(app.store, "insert_rows", insert_rows)
    monkeypatch.setattr(app, "get", get)
    return seen


def _link(org: str, end_key: int, other: str) -> dict[str, Any]:
    return {"end_key": end_key, "other_key": app.addresses.key(org, other), "other_address": other}


def _items(rows: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [r for r in rows if r["row_kind"] == "item" and r["item_kind"] == kind]


async def test_a_draw_writes_the_task_then_each_origin_by_its_own_share(
    drawn: dict[str, Any],
) -> None:
    rule = SampleRuleIn(origins=["meeting", "chat"], documents_per_origin=2, seed=11)
    out = await app.draw(_input("draw", rule=rule))
    task, *items = drawn["rows"]
    assert out.task_id == task["task_id"] and out.row is task
    assert (task["row_kind"], task["state"], task["item_id"]) == ("task", "open", "")
    assert ds.rule_from_json(task["body"]).seed == 11
    assert all(r["task_id"] == task["task_id"] and r["labeller"] == "" for r in items)
    # Only the namespace's mining sources that keep no rolling window are read.
    namespaces, sources, kw = drawn["candidates"]
    assert (namespaces, sources) == (["policies", "policies-mirror"], ["wiki"])
    assert (kw["seed"], kw["per"]) == (11, 2)
    assert drawn["mined"][1]["sources"] == ["wiki"]
    assert drawn["mined"][1]["origins"] == ("meeting", "chat")

    sampled = [r for r in _items(drawn["rows"], "labelling") if r["set_id"] == r["item_id"]]
    # Each origin its first two in the hash order, the per-item meeting among them. The
    # first chat holds no live document: it is left out and nothing takes its place, so
    # the sample stays the rule's.
    assert [(r["origin"], r["source_uri"]) for r in sampled] == [
        ("meeting", "doc://m1"),
        ("meeting", "doc://p1#src"),
        ("chat", "doc://c0"),
    ]
    assert [r["per_item"] for r in sampled] == [0, 1, 0]
    assert {r["revision"] for r in sampled} == {7}


async def test_every_row_of_a_draw_names_every_column(drawn: dict[str, Any]) -> None:
    """Fails when a task, labelling or precision row leaves out a column another row of
    the same insert names, which the client refuses."""
    await app.draw(_input("draw", rule=SampleRuleIn(documents_per_origin=2, seed=11)))
    rows = drawn["rows"]
    assert {r["row_kind"] for r in rows} == {"task", "item"}
    assert {r["item_kind"] for r in rows} == {"", "precision", "labelling"}
    assert all(r.keys() == {"org", "namespace", *app.store.COLUMNS} for r in rows)


async def test_an_origin_with_fewer_documents_than_asked_draws_what_it_holds(
    drawn: dict[str, Any],
) -> None:
    rule = SampleRuleIn(origins=["chat"], documents_per_origin=5, linked=False, seed=1)
    await app.draw(_input("draw", rule=rule))
    chats = [r["source_uri"] for r in _items(drawn["rows"], "labelling")]
    assert chats == ["doc://c0", "doc://c1", "doc://c2", "doc://c3"]
    assert drawn["linked_reads"] == []


async def test_a_sampled_document_takes_its_linked_documents_into_its_set(
    drawn: dict[str, Any],
) -> None:
    rule = SampleRuleIn(origins=["meeting", "chat"], documents_per_origin=2, seed=11)
    await app.draw(_input("draw", rule=rule))
    labelling = _items(drawn["rows"], "labelling")
    m1 = next(r for r in labelling if r["source_uri"] == "doc://m1")
    linked = [r for r in labelling if r["set_id"] == m1["item_id"] and r is not m1]
    # c0 is drawn already and `gone` is not live: the next three join, l4 does not.
    assert [r["source_uri"] for r in linked] == ["doc://l1", "doc://l2", "doc://l3"]
    assert all(r["per_item"] == 0 and r["item_namespace"] == "policies" for r in linked)
    # A per-item document is drawn alone; only the namespace's own are followed.
    assert drawn["linked_reads"] == [("policies", 2, app.LINKS_READ)]
    p1 = next(r for r in labelling if r["source_uri"] == "doc://p1#src")
    assert p1["set_id"] == p1["item_id"]
    assert drawn["named"][:2] == ("policies", ["wiki"])


async def test_every_document_read_of_a_draw_takes_its_withhold_term(
    drawn: dict[str, Any],
) -> None:
    """Fails when a document read of a draw leaves out no copy a read of the namespace
    withholds: the task would name a copy whose source went unverified."""
    held = Withheld(pairs=frozenset({("policies", "0" * 36)}))
    drawn["withheld"] = held
    await app.draw(_input("draw", rule=SampleRuleIn(documents_per_origin=2, seed=11)))
    # The first read is the draw's own term; the head reads after it ask theirs.
    assert drawn["withheld_of"][0] == ["policies", "policies-mirror"]
    assert drawn["mined"][1]["exclude"] == held.sql
    assert drawn["candidates"][2]["exclude"] == held.sql
    assert drawn["named"][3] == {"exclude": held.sql}


async def test_a_linked_document_is_found_at_any_spelling_of_its_address(
    drawn: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a document stored at another spelling of a link's canonical address is
    not joined to the set, or one that only looks alike is."""
    page = "https://wiki.example.com/Runbook"

    async def linked_addresses(org: str, namespace: str, keys: list[int], **_: Any) -> list:
        return [_link(org, app.addresses.key(org, "doc://m1"), page)]

    async def documents_at(
        org: str, namespace: str, sources: Sequence[str], addresses: Sequence[str], **_: Any
    ) -> list[dict[str, Any]]:
        assert list(addresses) == [page]
        # Host case and a fragment are spellings of the page; the path's case is not.
        stored = ["HTTPS://Wiki.Example.com/Runbook#steps", "https://wiki.example.com/runbook"]
        return [_doc(namespace, uri, 0, **CHAT) for uri in stored]

    monkeypatch.setattr(app.store, "linked_addresses", linked_addresses)
    monkeypatch.setattr(app.store, "documents_at", documents_at)
    rule = SampleRuleIn(origins=["meeting"], documents_per_origin=1, seed=11)
    await app.draw(_input("draw", rule=rule))
    m1, *linked = _items(drawn["rows"], "labelling")
    assert m1["source_uri"] == "doc://m1"
    assert [(r["source_uri"], r["set_id"], r["origin"]) for r in linked] == [
        ("HTTPS://Wiki.Example.com/Runbook#steps", m1["item_id"], "chat")
    ]


async def test_a_sampled_document_no_link_names_reads_no_document(
    drawn: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a draw whose sampled documents hold no link reads documents for their
    sets."""

    async def linked_addresses(*_: Any, **__: Any) -> list:
        return []

    async def documents_at(*_: Any, **__: Any) -> list:
        raise AssertionError("no link names a document")

    monkeypatch.setattr(app.store, "linked_addresses", linked_addresses)
    monkeypatch.setattr(app.store, "documents_at", documents_at)
    await app.draw(_input("draw", rule=SampleRuleIn(documents_per_origin=2, seed=11)))
    assert {r["set_id"] for r in _items(drawn["rows"], "labelling")} == {
        r["item_id"] for r in _items(drawn["rows"], "labelling")
    }


async def test_a_precision_item_names_the_document_it_was_first_said_in(
    drawn: dict[str, Any],
) -> None:
    await app.draw(_input("draw", rule=SampleRuleIn(documents_per_origin=0, seed=3)))
    # The decision whose record the caller's read does not return is left out: a draw
    # records what a record states only for a record its caller reads.
    adopt, drop = _items(drawn["rows"], "precision")
    assert (adopt["item_namespace"], adopt["source_uri"], adopt["revision"]) == (
        "policies",
        "doc://m1",
        4,
    )
    assert json.loads(adopt["body"]) == {"maker": True, "owner": False, "due": True}
    assert (adopt["memory_id"], adopt["memory_key"], adopt["per_item"]) == (
        "m1",
        "decision:adopt",
        0,
    )
    # Its item is the mirror's: a removal there reaches it.
    assert (drop["item_namespace"], drop["per_item"]) == ("policies-mirror", 1)
    assert json.loads(drop["body"]) == {"maker": False, "owner": False, "due": False}
    assert not _items(drawn["rows"], "labelling")


async def test_the_people_a_record_states_are_read_for_each_record_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a key whose record the caller's read does not return reads as a record
    that states no one, which a draw would store, or when a field the miner did not state
    itself reads as stated."""
    asked: list[tuple[str, list[str]]] = []
    stated = {
        "decision_maker": "Ada",
        "decision_maker_basis": "stated",
        "owner": "Bob",
        "owner_basis": "asserted",
        "due": "2027-02-01",
        "due_basis": "field",
    }

    async def active_decision_records(org: str, namespace: str, keys: list[str]) -> list:
        asked.append((namespace, keys))
        at = datetime(2027, 1, 5)
        mined = (EXTRACTOR_AGENT, "-", "-")
        return [
            DecisionRecord("decision:adopt", json.dumps(stated), at, False, "r1", mined),
            DecisionRecord("decision:revised", json.dumps(stated), at, False, "r2", ("ada",) * 3),
        ]

    monkeypatch.setattr(decision_sample.records, "active_decision_records", active_decision_records)
    keys = ["decision:adopt", "decision:revised", "decision:hidden"]
    out = await decision_sample.people_stated("acme", [("policies", k) for k in keys])
    assert asked == [("policies", keys)]
    assert out == {
        ("policies", "decision:adopt"): {"maker": True, "owner": False, "due": True},
        ("policies", "decision:revised"): {"maker": False, "owner": False, "due": False},
    }


# --- get ------------------------------------------------------------------------------------


def _item(item_id: str, uri: str, per_item: int = 0, kind: str = "labelling") -> dict:
    return {
        "item_id": item_id,
        "item_kind": kind,
        "origin": "meeting",
        "item_namespace": "policies-mirror" if per_item else "policies",
        "source_uri": uri,
        "revision": 3,
        "set_id": item_id,
        "per_item": per_item,
        "memory_id": "",
        "memory_key": "",
    }


@pytest.fixture
def task_store(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A task of three items: one of the namespace and two per-item ones, of which the
    reader's label condition admits the first's document and its access list the copy at
    `doc://p1`. The reader's read returns every decision record but those of `unread`."""
    seen: dict[str, Any] = {"labelled": [], "known": [], "hidden": set(), "unread": set()}
    page = [
        _item("a1", "doc://a"),
        _item("b2", "doc://p1#src", per_item=1),
        _item("c3", "doc://p2#src", per_item=1),
    ]

    async def items_page(
        org: str, namespace: str, task_id: str, *, after: str, limit: int
    ) -> list[dict[str, Any]]:
        seen["page"] = (after, limit)
        return [r for r in page if r["item_id"] > after][:limit]

    async def progress(org: str, namespace: str, task_id: str) -> list[dict[str, Any]]:
        # Three sampled decisions, set a1 with two linked documents, one of them gone, and
        # the mirror's two documents, each drawn alone.
        decisions = [
            _item(f"p{n}", "doc://a", kind="precision") | {"memory_id": f"m{n}"} for n in (1, 2, 3)
        ]
        linked = [
            _item("l2", "doc://gone") | {"set_id": "a1"},
            _item("l3", "doc://b") | {"set_id": "a1"},
        ]
        items = [*decisions, *page, *linked]

        def mark(row_kind: str, item: str, who: str, state: str = "", s: int = 0) -> dict:
            return {
                "row_kind": row_kind,
                "item_id": item,
                "set_id": "a1",
                "origin": "meeting",
                "item_kind": "labelling",
                "labeller": who,
                "state": state,
                "ts": datetime(2027, 4, 2, 9, 0, s, tzinfo=UTC),
            }

        # Two hold set a1 (items a1, l2) to label it and a third to adjudicate it; both
        # labellers labelled a1 alone, and the third adjudicated it.
        return [
            *({"row_kind": "item", **r} for r in items),
            *(mark("claim", i, w, "held", n) for n, w in enumerate("xy") for i in ("a1", "l2")),
            *(mark("claim", i, "z", "adjudicating", 2) for i in ("a1", "l2")),
            mark("label", "a1", "x"),
            mark("label", "a1", "y"),
            mark("label", "l2", "x"),
            mark("adjudication", "a1", "z"),
        ]

    async def revision_heads(org: str, namespace: str, uris: list[str]) -> dict:
        return {u: RevisionHead(3, 1, 10) for u in uris if u != "doc://gone"}

    async def admitted_at(org: str, addresses: list[tuple[str, str]]) -> set[tuple[str, str]]:
        seen["labelled"].append(list(addresses))
        return {a for a in addresses if a not in seen["hidden"]}

    async def known_documents(
        org: str, namespace: str, targets: list[tuple[str, str]], *, publish: bool
    ) -> set[tuple[str, str]]:
        seen["known"].append((namespace, list(targets), publish))
        return {t for t in targets if t[0] == "doc://p1" or t[0].startswith("doc://issues/")}

    async def active_decision_records(org: str, namespace: str, keys: list[str]) -> list:
        seen.setdefault("records", []).append((namespace, keys))
        at = datetime(2027, 1, 5)
        mined = (EXTRACTOR_AGENT, "-", "-")
        return [
            DecisionRecord(k, "{}", at, False, k, mined) for k in keys if k not in seen["unread"]
        ]

    async def reviews(org: str, refs: list[tuple[str, str]]) -> dict:
        seen["reviewed"] = refs
        outcomes = {"m1": "correct", "m2": "wrong"}
        return {(ns, m): Review(outcomes.get(m, "pending")) for ns, m in refs}

    async def stored_report(org: str, namespace: str, task_id: str) -> None:
        return None

    monkeypatch.setattr(app.store, "items_page", items_page)
    monkeypatch.setattr(app.store, "progress", progress)
    monkeypatch.setattr(app.store, "stored_report", stored_report)
    monkeypatch.setattr(app.documents, "revision_heads", revision_heads)
    monkeypatch.setattr(app.documents, "admitted_at", admitted_at)
    monkeypatch.setattr(app, "known_documents", known_documents)
    monkeypatch.setattr(decision_sample.records, "active_decision_records", active_decision_records)
    monkeypatch.setattr(app.decision_sample, "reviews", reviews)
    return seen


async def test_get_reads_the_rule_and_each_origins_progress(task_store: dict[str, Any]) -> None:
    rule = _rule(origins=("meeting", "chat"), precision_per_origin=4, documents_per_origin=2)
    out = await app.get(_input(), _task_row(rule=rule))
    assert (out.task_id, out.state, out.rule_text) == ("t1", "open", ds.rule_text(rule))
    assert out.rule is not None and out.rule.precision_per_origin == 4
    assert out.drawn_at == datetime(2027, 4, 1, tzinfo=UTC)
    meeting, chat = out.origins["meeting"], out.origins["chat"]
    assert (meeting.precision_drawn, meeting.documents_drawn, meeting.linked_drawn) == (3, 3, 2)
    # One sampled decision confirmed, one marked wrong: a review stands on two.
    assert meeting.precision_reviewed == 2
    assert task_store["reviewed"] == [("policies", "m1"), ("policies", "m2"), ("policies", "m3")]
    assert (meeting.left, meeting.short) == (1, 1)
    assert (meeting.claimed, meeting.labelled_twice, meeting.adjudicated) == (2, 1, 1)
    assert (chat.precision_drawn, chat.short) == (0, 6)
    assert (chat.claimed, chat.labelled_twice, chat.adjudicated) == (0, 0, 0)
    assert out.items == [] and "page" not in task_store
    assert (out.figures, out.below_gate, out.reported_at) == ({}, [], None), "no report yet"


async def test_get_lists_the_items_the_callers_read_admits(task_store: dict[str, Any]) -> None:
    out = await app.get(_input(include_items=True, limit=2), _task_row())
    assert task_store["page"] == ("", 3)
    assert [(i.item_id, i.namespace, i.access, i.source_uri) for i in out.items] == [
        ("a1", "policies", "namespace", "doc://a"),
        ("b2", "policies", "per_item", "doc://p1"),
    ]
    assert (out.hidden_items, out.next_cursor) == (0, "b2")
    assert task_store["labelled"] == [[("policies", "doc://a")]]
    # The copy is checked at its exact address, and its proof is retained for the reply.
    assert task_store["known"] == [("policies", [("doc://p1", "policies-mirror/src")], True)]

    last = await app.get(_input(include_items=True, limit=2, cursor="b2"), _task_row())
    assert (last.items, last.hidden_items, last.next_cursor) == ([], 1, "")


async def test_an_item_whose_document_the_label_condition_leaves_out_is_hidden(
    task_store: dict[str, Any],
) -> None:
    """Fails when an item of the namespace is listed to a reader whose label condition
    leaves its document out: the reply would name a document that reader's list hides."""
    task_store["hidden"].add(("policies", "doc://a"))
    decision = {**_item("d4", "doc://a", kind="precision"), "memory_key": "decision:adopt"}
    shown = await app.admitted("acme", "policies", [_item("a1", "doc://a"), decision])
    assert shown == set() and task_store["known"] == []


async def test_a_decision_whose_record_the_reader_cannot_read_is_hidden(
    task_store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a precision item is listed to a reader whose read admits its first
    document but not its decision record: the reply would name the key of a decision that
    reader's read hides."""

    def decision(item_id: str, key: str, uri: str, per_item: int = 0) -> dict[str, Any]:
        return {**_item(item_id, uri, per_item, kind="precision"), "memory_key": key}

    page = [
        decision("d1", "decision:adopt", "doc://a"),
        decision("d2", "decision:held", "doc://b"),
        decision("d3", "decision:held-copy", "doc://p1#src", per_item=1),
        _item("l4", "doc://c"),
    ]

    async def items_page(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return page

    monkeypatch.setattr(app.store, "items_page", items_page)
    task_store["unread"] |= {"decision:held", "decision:held-copy"}
    out = await app.get(_input(include_items=True), _task_row())
    assert [i.item_id for i in out.items] == ["d1", "l4"]
    assert out.hidden_items == 2
    # One read of the page's decisions, in the task's namespace; no document read for the
    # decisions the reader's read hides.
    assert task_store["records"] == [
        ("policies", ["decision:adopt", "decision:held", "decision:held-copy"])
    ]
    assert task_store["labelled"] == [[("policies", "doc://a"), ("policies", "doc://c")]]
    assert task_store["known"] == []


# A copy address of an assigned source whose connection nobody verified within the bound.
SOURCE_ID = "0f8e3c1a-1111-4222-8333-944455556666"
WITHHELD_COPY = f"source-doc:{SOURCE_ID}/notes/standup"


@pytest.fixture
def unverified(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Reads of the namespace withhold the copies of `SOURCE_ID`; the namespaces of every
    stamp read."""
    asked: list[list[str]] = []

    async def withheld(org: str, namespaces: Sequence[str], **_: Any) -> Withheld:
        asked.append(list(namespaces))
        return Withheld(pairs=frozenset({("policies", SOURCE_ID)}))

    monkeypatch.setattr(app.copy_freshness, "withheld", withheld)
    return asked


async def test_an_item_whose_copy_a_read_withholds_is_hidden(
    task_store: dict[str, Any], unverified: list[list[str]]
) -> None:
    """Fails when an item of the namespace is listed while a read of the namespace
    withholds its copy: the reply would name a copy whose source went unverified."""
    items = [_item("a1", "doc://a"), _item("w2", WITHHELD_COPY)]
    assert await app.admitted("acme", "policies", items) == {"a1"}
    assert task_store["labelled"] == [[("policies", "doc://a")]]
    assert unverified == [["policies"]]


async def test_progress_reads_a_withheld_copy_as_left(
    task_store: dict[str, Any], unverified: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the heads a task's progress reads take a copy a read withholds as live."""
    reads: list[list[str]] = []

    async def progress(org: str, namespace: str, task_id: str) -> list[dict[str, Any]]:
        items = (_item("a1", "doc://a"), _item("a2", WITHHELD_COPY))
        return [{"row_kind": "item", **r, "origin": "chat"} for r in items]

    async def revision_heads(org: str, namespace: str, part: list[str]) -> dict:
        reads.append(part)
        return {u: RevisionHead(1, 1, 10) for u in part}

    monkeypatch.setattr(app.store, "progress", progress)
    monkeypatch.setattr(app.documents, "revision_heads", revision_heads)
    out = await app.get(_input(), _task_row(rule=_rule(origins=("chat",))))
    assert out.origins["chat"].left == 1
    assert reads == [["doc://a"]]


async def test_a_per_item_address_that_prefixes_many_others_is_checked_exactly(
    task_store: dict[str, Any],
) -> None:
    """Fails when a per-item item is admitted only if its address is found among the
    rows a prefix match lists: one whose address prefixes hundreds of others falls off
    such a page and reads as hidden to a reader its access list admits."""
    items = [_item(f"i{n:04}", f"doc://issues/{n}#src", per_item=1) for n in range(1, 1001)]
    shown = await app.admitted("acme", "policies", items)
    assert shown == {r["item_id"] for r in items}
    ((namespace, targets, publish),) = task_store["known"]
    assert (namespace, publish, len(targets)) == ("policies", True, 1000)
    assert ("doc://issues/1", "policies-mirror/src") in targets


async def test_progress_reads_heads_a_form_field_of_addresses_at_a_time(
    task_store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the live heads of a task's items are read in one bound list longer than
    ClickHouse takes in one field, or an item is left out of every read."""
    uris = [f"https://wiki.example.com/{'section/' * 6}page-{n:05}" for n in range(3000)]
    reads: list[list[str]] = []

    async def progress(org: str, namespace: str, task_id: str) -> list[dict[str, Any]]:
        items = (_item(f"i{n:05}", uri) for n, uri in enumerate(uris))
        return [{"row_kind": "item", **r, "origin": "document"} for r in items]

    async def revision_heads(org: str, namespace: str, part: list[str]) -> dict:
        reads.append(part)
        return {u: RevisionHead(1, 1, 10) for u in part[1:]}

    monkeypatch.setattr(app.store, "progress", progress)
    monkeypatch.setattr(app.documents, "revision_heads", revision_heads)
    out = await app.get(_input(), _task_row(rule=_rule(origins=("document",))))
    assert len(reads) > 1
    widths = [sum(app.ch_params.rendered_width(u) for u in part) for part in reads]
    assert max(widths) <= app.ch_params.FIELD_BYTES
    assert sorted(u for p in reads for u in p) == sorted(uris)
    assert out.origins["document"].left == len(reads)


@pytest.mark.parametrize("read", ["items_page", "progress"])
async def test_a_task_read_a_draw_answers_by_sees_its_own_insert(
    read: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the item page or the progress a draw answers with right after its insert
    is read without sequential consistency: a replica that has not the insert yet answers
    nothing drawn."""
    sequential: list[bool] = []

    class Client:
        async def query_all(self, sql: str, params: Any, **_: Any) -> list[dict[str, Any]]:
            sequential.append(sequential_reads_active())
            return []

    monkeypatch.setattr(app.store.ch, "get_client", Client)
    paged = {"after": "", "limit": 10} if read == "items_page" else {}
    assert await getattr(app.store, read)("acme", "policies", "t1", **paged) == []
    assert sequential == [True]


# --- erasure --------------------------------------------------------------------------------


def test_the_census_counts_the_table_for_both_scopes() -> None:
    (substrate,) = [s for s in census._CENSUS if s.table == TABLE]
    assert (substrate.ns_step, substrate.user_step) == (
        "decision_strata.delete",
        "decision_strata.delete",
    )
    assert substrate.ns_pred == predicates.STRATA_NS_EQ
    assert substrate.user_pred == predicates.STRATA_PERSON_UP_TO
    assert substrate.sequential
    assert TABLE in mutations.LIGHTWEIGHT_PURGE_TABLES


def test_the_user_predicate_names_labeller_user_and_actor() -> None:
    person = predicates.STRATA_PERSON
    for column in ("labeller", "user_id", "actor"):
        assert column in person, column
    assert predicates.STRATA_PERSON_UP_TO.startswith(f"({person} AND ")
    assert "toStartOfSecond(ts) <= {recorded_at:DateTime}" in predicates.STRATA_PERSON_UP_TO


@pytest.fixture
def deletes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, dict[str, Any], bool]]:
    seen: list[tuple[str, str, dict[str, Any], bool]] = []

    async def delete_scoped(
        table: str, *, org: str, scope_where: str, params: dict[str, Any], ch: Any
    ) -> int:
        seen.append((table, scope_where, params, sequential_reads_active()))
        return 1

    monkeypatch.setattr(steps_ledgers, "delete_scoped", delete_scoped)
    return seen


async def test_the_namespace_step_deletes_by_task_or_item_namespace(
    deletes: list[tuple[str, str, dict[str, Any], bool]],
) -> None:
    assert await steps_ledgers.delete_decision_strata_by_namespace("acme", "policies") == 1
    assert deletes == [(TABLE, predicates.STRATA_NS_EQ, {"ns": "policies"}, True)]


async def test_the_user_step_deletes_under_every_folded_spelling(
    deletes: list[tuple[str, str, dict[str, Any], bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def folded_spellings(org: str, user_id: str) -> list[str]:
        return [user_id.lower(), "ada.l@example.com"]

    monkeypatch.setattr(saga_steps, "folded_spellings", folded_spellings)
    await saga_steps._step_delete_decision_strata_by_user("acme", "Ada@example.com")
    assert deletes == [
        (
            TABLE,
            predicates.STRATA_PERSON,
            {"spellings": ["ada@example.com", "ada.l@example.com"]},
            True,
        )
    ]
