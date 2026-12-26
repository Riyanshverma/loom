"""The entity extractor types entities in a namespace that accepts an entity type: its
calls offer the types (`ontology_offer.offer`) and ask for one per entity, an answer
naming an accepted type by name or alias stores a type row at `typed_at` 1970-01-01, so a
writer's typing wins, and only for a head that still holds the value read. A namespace with
no type keeps the untyped prompts byte for byte. A failed read of the ontology or of the
held types, or a failed write of the type rows, keeps the entities and marks the pass
partial. CH-free: the reads, the write and the model are fakes."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
from collections.abc import Iterable
from datetime import datetime
from typing import Any

import pytest

from server.identity.domain import ontology_layers as layers
from server.identity.domain.ontology_offer import OfferedType
from server.memory import store as memory_repo
from server.memory.store import entities as entity_store
from server.memory.store import entity_type_rows
from server.memory.workers import entity_extractor as ee
from server.settings.budgets import llm_max_tokens
from server.workers import pass_context
from server.workers.status import get_registry
from tests.unit.test_ontology_layers import _row as _term
from tests.unit.test_workers_poll_the_work import _CH, _item, _mem_row, sha256_value

# Each test here answers the extractor's ontology read itself (`wired`).
pytestmark = pytest.mark.extractor_ontology

TYPED, PLAIN = "typed", "plain"
EPOCH = datetime(1970, 1, 1)


def _type(name: str, status: str = "accepted", **fields: Any) -> dict[str, Any]:
    return _term(name, status, kind="entity_type", **fields)


VOCABULARY = [
    _type("service", aliases=["svc"]),
    _type("database"),
    _type("team"),
    _type("queue", "pending"),
]


def _row(i: int, value: str, namespace: str = TYPED) -> dict[str, Any]:
    return {
        "org": "dev",
        "namespace": namespace,
        "agent": "a",
        "user_id": "u",
        "session_id": "-",
        "memory_key": f"k{i}",
        "memory_type": "semantic",
        "value": value,
        "version": 1,
        "memory_id": f"00000000-0000-0000-0000-{i:012}",
        "content_sha256": hashlib.sha256(value.encode()).hexdigest(),
        "redacted_at": None,
        "label_set_id": 0,
        "reach_removed": [],
    }


class _Model:
    """Answers each value with `answers[value]`, in a batched call or a call of its own; a
    typed call answers a value in `garbled` with an entity that has no name, which does
    not parse."""

    def __init__(self, answers: dict[str, list[Any]], garbled: frozenset[str]) -> None:
        self.answers = answers
        self.garbled = garbled
        self.calls: list[tuple[str, str]] = []
        self.max_tokens: list[int] = []

    async def complete(self, system: str, user: str, **kw: Any) -> Any:
        self.calls.append((system, user))
        self.max_tokens.append(kw["max_tokens"])
        if ee._EXTRACT_PROMPT in system:
            text = json.dumps(self.answers[user])
        else:
            typed = ee._BATCH_PROMPT_TYPED in system
            text = json.dumps(
                {
                    i: [{"type": "team"}] if typed and v in self.garbled else self.answers[v]
                    for i, v in json.loads(user).items()
                }
            )
        return type("Out", (), {"text": text})()


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from server.identity.app import namespace_ontology

    state: dict[str, Any] = {
        "rows": [],
        "applied": [],
        "type_rows": [],
        "held": {},
        "held_reads": [],
        "vocabulary": {TYPED: VOCABULARY, PLAIN: []},
    }

    async def find(**kw: Any) -> list[dict[str, Any]]:
        return state["rows"]

    async def apply(items: Any, *, type_rows: Any = (), **kw: Any) -> dict[str, int]:
        state["applied"].extend(dict(it) for it in items)
        state["type_rows"].extend(type_rows)
        return {"memory": len(items)}

    async def under_cap(pairs: Any) -> dict[Any, bool]:
        return dict.fromkeys(pairs, False)

    async def snapshot(org: str, namespace: str) -> layers.OntologySnapshot:
        if isinstance(vocabulary := state["vocabulary"][namespace], Exception):
            raise vocabulary
        return layers.derive(layers.build_base(), vocabulary)

    async def typed_names(ch: Any, **kw: Any) -> entity_type_rows.TypedNames:
        state["held_reads"].append(kw)
        if isinstance(state["held"], Exception):
            raise state["held"]
        return entity_type_rows.TypedNames(state["held"], {})

    monkeypatch.setattr(memory_repo, "find_unentitied_memories", find)
    monkeypatch.setattr(memory_repo, "apply_entities_batch", apply)
    monkeypatch.setattr(ee, "namespaces_over_cap", under_cap)
    monkeypatch.setattr(ee, "emit_split_cost_events", lambda *a, **kw: None)
    monkeypatch.setattr(ee, "_heal_due", lambda: False)
    monkeypatch.setattr(ee, "_parse_fail_streaks", {})
    monkeypatch.setattr(namespace_ontology, "load_snapshot", snapshot)
    monkeypatch.setattr(entity_type_rows, "typed_names", typed_names)
    monkeypatch.setattr("server.core.ch.get_client", lambda: object())
    return state


def _model(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, list[Any]], garbled: Iterable[str] = ()
) -> _Model:
    model = _Model(answers, frozenset(garbled))
    monkeypatch.setattr("server.llm.client.get_llm_client", lambda: model)
    return model


def _typed(state: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(t["memory_key"], t["entity"], t["entity_type"]) for t in state["type_rows"]]


def _listed(system: str) -> list[str]:
    """The names of the types a typed call's prompt lists."""
    return system.split("The entity types:\n")[1].split()[1::2]


def test_a_namespace_without_types_keeps_its_prompts_byte_for_byte() -> None:
    def digest(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    assert ee._batch_prompt(()) is ee._BATCH_PROMPT
    assert digest(ee._BATCH_PROMPT) == (
        "ce07841074ecff61ea42c5de6c79528a142371c4cdbd83103cc5c4f1ecf3815c"
    )
    assert digest(ee._EXTRACT_PROMPT) == (
        "2ab524b518b97b0de64575aca469dc36a50fd884c9cc371431218496ad153763"
    )


def test_a_typed_call_lists_each_offered_type() -> None:
    types = [
        OfferedType("api", "Serves calls.", ("rest",), "service"),
        OfferedType("team", "", (), ""),
    ]
    assert ee._batch_prompt(types) == (
        ee._BATCH_PROMPT_TYPED
        + "  - api (a kind of service; also: rest): Serves calls.\n  - team\n"
    )


def test_an_answer_gives_names_alone_or_with_a_type() -> None:
    reply = json.dumps(
        {
            "1": [
                {"name": "Billing API", "type": " service "},
                "Kafka",
                {"name": "kafka", "type": "queue"},
                {"name": "web-01", "type": 3},
                {"name": "ops", "type": ""},
            ],
            "2": ["alice"],
            "3": [{"type": "team"}],
            "4": [["nested"]],
        }
    )
    assert ee._parse_batch(reply, 4) == [
        # a name's first spelling keeps its place and its type, if it gave one
        ee.Named(["billing api", "kafka", "web-01", "ops"], {"billing api": "service"}),
        ee.Named(["alice"], {}),
        # an entity without a name is no answer: the value is sent again on its own
        None,
        None,
    ]


@pytest.mark.asyncio
async def test_a_typed_namespaces_answers_store_the_accepted_types_by_name_or_alias(
    monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any]
) -> None:
    one, two = "The billing svc runs on web-01.", "Kafka feeds orders."
    plain = "Alice owns the billing svc."
    wired["rows"] = [_row(1, one), _row(2, two), _row(3, plain, PLAIN), _row(4, plain, PLAIN)]
    model = _model(
        monkeypatch,
        {
            one: [
                {"name": "billing svc", "type": "SVC"},
                {"name": "web-01", "type": "database"},
                {"name": "alice", "type": ""},
                {"name": "orders", "type": "queue"},  # pending
                {"name": "x", "type": "bogus"},  # no such type
            ],
            two: ["kafka"],  # a typed call answered with names alone
            plain: ["alice"],
        },
    )
    result = await ee.run_pass()
    typed, untyped = sorted(model.calls, key=lambda c: ee._BATCH_PROMPT in c[0])
    assert ee._BATCH_PROMPT_TYPED in typed[0] and ee._BATCH_PROMPT not in typed[0]
    assert "  - database\n  - service (also: svc)\n  - team\n" in typed[0]
    assert ee._BATCH_PROMPT in untyped[0] and "The entity types:" not in untyped[0]
    assert _typed(wired) == [("k1", "billing svc", "service"), ("k1", "web-01", "database")]
    [first] = [t for t in wired["type_rows"] if t["entity"] == "billing svc"]
    assert first == {
        "org": "dev",
        "namespace": TYPED,
        "memory_id": "00000000-0000-0000-0000-000000000001",
        "user_id": "u",
        "content_sha256": hashlib.sha256(one.encode()).hexdigest(),
        "agent": "a",
        "session_id": "-",
        "memory_key": "k1",
        "entity": "billing svc",
        "entity_type": "service",
        "typed_at": EPOCH,
    }
    # Each row keeps every entity, typed or not; one read of the held types per namespace.
    assert {a["memory_key"]: a["entities"] for a in wired["applied"]} == {
        "k1": ["billing svc", "web-01", "alice", "order", "x"],
        "k2": ["kafka"],
        "k3": ["alice"],
        "k4": ["alice"],
    }
    [read] = wired["held_reads"]
    assert (read["namespace"], read["names"]) == (TYPED, {"billing svc", "web-01"})
    assert read["values"] == {(wired["rows"][0]["memory_id"], wired["rows"][0]["content_sha256"])}
    assert result.failures == []


@pytest.mark.asyncio
async def test_an_entity_already_typed_in_the_value_gets_no_row_of_the_extractors(
    monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any]
) -> None:
    value = "The billing svc runs on web-01."
    row = _row(1, value)
    wired["rows"] = [row, _row(2, "No hash here.") | {"content_sha256": ""}]
    wired["held"] = {(row["memory_id"], row["content_sha256"]): {"billing svc"}}
    answer = [{"name": "billing svc", "type": "team"}, {"name": "web-01", "type": "database"}]
    _model(monkeypatch, {value: answer, "No hash here.": answer})
    await ee.run_pass()
    # the writer's type stands; a value with no content hash takes no type row
    assert _typed(wired) == [("k1", "web-01", "database")]


@pytest.mark.asyncio
async def test_a_failed_read_of_the_held_types_types_nothing_and_keeps_the_entities(
    monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any]
) -> None:
    value = "The billing svc runs on web-01."
    wired["rows"] = [_row(1, value)]
    wired["held"] = RuntimeError("TIMEOUT")
    _model(monkeypatch, {value: [{"name": "web-01", "type": "database"}]})
    with pass_context.ensure_pass("entity_extractor") as ctx:
        result = await ee.run_pass()
    assert wired["type_rows"] == [] and wired["applied"][0]["entities"] == ["web-01"]
    assert result.failures == []
    # the value is not extracted again, so the lost typing shows on the pass
    assert ctx.count == 1 and ctx.first()[:2] == ("entity_types", "RuntimeError")


@pytest.mark.asyncio
async def test_an_unread_ontology_extracts_its_namespace_untyped_and_marks_the_pass_partial(
    monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any]
) -> None:
    value = "The billing svc runs on web-01."
    wired["rows"] = [_row(1, value)]
    wired["vocabulary"][TYPED] = RuntimeError("TIMEOUT")
    model = _model(monkeypatch, {value: ["billing svc", "web-01"]})
    with pass_context.ensure_pass("entity_extractor") as ctx:
        result = await ee.run_pass()
    [(system, user)] = model.calls
    assert ee._EXTRACT_PROMPT in system and user == value
    assert wired["applied"][0]["entities"] == ["billing svc", "web-01"]
    assert wired["type_rows"] == [] and wired["held_reads"] == [] and result.failures == []
    assert ctx.count == 1 and ctx.first()[:2] == ("entity_types", "RuntimeError")


@pytest.mark.asyncio
async def test_types_that_fit_are_offered_in_name_order_whatever_the_verbs(
    monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any]
) -> None:
    """Verbs past the cap do not make a typed call's offer its values' own: the call offers
    no verb, and the type lines end its system prompt, which stays the same for every call
    of the namespace."""
    wired["vocabulary"][TYPED] = [
        *VOCABULARY,
        *(_term(f"verb_{i:02}", "accepted") for i in range(25)),
    ]
    first, second = "The team owns web-01.", "The billing svc is down."
    wired["rows"] = [_row(1, first), _row(2, second)]
    model = _model(monkeypatch, {first: [], second: []}, garbled=[first, second])
    await ee.run_pass()
    typed = [system for system, _ in model.calls if ee._BATCH_PROMPT_TYPED in system]
    assert len(typed) == 3  # the batch, then each value alone
    assert set(typed) == {typed[0]}
    assert typed[0].endswith("  - database\n  - service (also: svc)\n  - team\n")


@pytest.mark.asyncio
async def test_a_value_sent_alone_in_a_typed_namespace_is_asked_for_types(
    monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any]
) -> None:
    value = "web-01 is up."
    wired["rows"] = [_row(1, value)]
    model = _model(monkeypatch, {value: [{"name": "web-01", "type": "database"}]})
    result = await ee.run_pass()
    [(system, user)] = model.calls
    assert ee._BATCH_PROMPT_TYPED in system and json.loads(user) == {"1": value}
    assert model.max_tokens == [llm_max_tokens("entity_extract_typed")]
    assert _typed(wired) == [("k1", "web-01", "database")] and result.typed_unparsed == 0


@pytest.mark.asyncio
async def test_a_typed_answer_that_does_not_parse_is_asked_again_for_names_alone(
    monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any]
) -> None:
    value = "Alice runs web-01."
    wired["rows"] = [_row(1, value)]
    model = _model(monkeypatch, {value: ["alice", "web-01"]}, garbled=[value])
    result = await ee.run_pass()
    (typed, _), (untyped, user) = model.calls
    assert ee._BATCH_PROMPT_TYPED in typed and ee._EXTRACT_PROMPT in untyped and user == value
    assert model.max_tokens == [
        llm_max_tokens("entity_extract_typed"),
        llm_max_tokens("entity_extract"),
    ]
    # the entities stand, untyped, and no parse failure counts toward the row's poisoning
    assert wired["applied"][0]["entities"] == ["alice", "web-01"]
    assert wired["type_rows"] == [] and result.parse_failures == 0
    # the second call is counted, in the pass's outcome too
    assert result.typed_unparsed == 1
    outcome = get_registry().snapshot()["entity_extractor"]["last_outcome"]
    assert outcome["typed_unparsed"] == 1


@pytest.mark.asyncio
async def test_a_value_sent_alone_is_offered_the_types_it_names(
    monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any]
) -> None:
    wired["vocabulary"][TYPED] = [_type(f"type_{i:02}") for i in range(25)]
    crowded = " ".join(f"type_{i:02}" for i in range(4, 24))  # 20 types: the whole offer
    alone = "type_24 keeps the ledger."
    wired["rows"] = [_row(1, crowded), _row(2, alone)]
    model = _model(monkeypatch, {crowded: [], alone: ["ledger"]}, garbled=[alone])
    await ee.run_pass()
    (batch, both), (by_itself, one), (untyped, user) = model.calls
    assert json.loads(both) == {"1": crowded, "2": alone} and "type_24" not in _listed(batch)
    assert json.loads(one) == {"1": alone} and _listed(by_itself)[0] == "type_24"
    assert ee._EXTRACT_PROMPT in untyped and user == alone
    assert {a["memory_key"]: a["entities"] for a in wired["applied"]} == {
        "k1": [ee._NONE_SENTINEL],
        "k2": ["ledger"],
    }


@pytest.mark.asyncio
async def test_a_full_batch_of_long_values_is_offered_the_type_only_its_last_value_names(
    monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any]
) -> None:
    wired["vocabulary"][TYPED] = [_type(f"type_{i:02}") for i in range(25)]
    # 20 values of about 2000 characters each: longer together than one text is read
    values = [f"{i} " + "x " * 999 for i in range(19)] + ["x " * 990 + "type_24 is down."]
    wired["rows"] = [_row(i, v) for i, v in enumerate(values, 1)]
    model = _model(monkeypatch, dict.fromkeys(values, []))
    await ee.run_pass()
    [(system, user)] = model.calls
    assert len(json.loads(user)) == 20 and _listed(system)[0] == "type_24"


@pytest.mark.asyncio
async def test_past_the_offer_a_call_lists_the_types_its_values_name_and_stores_any_accepted(
    monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any]
) -> None:
    wired["vocabulary"][TYPED] = [_type(f"type_{i:02}") for i in range(25)]
    value = "type_24 serves orders."
    wired["rows"] = [_row(1, value)]
    model = _model(
        monkeypatch,
        {value: [{"name": "orders", "type": "type_24"}, {"name": "ledger", "type": "type_23"}]},
    )
    await ee.run_pass()
    [(system, _user)] = model.calls
    listed = _listed(system)
    assert listed[0] == "type_24" and "type_23" not in listed
    # a type the call did not list is stored too: the namespace accepts it
    assert _typed(wired) == [("k1", "ledger", "type_23"), ("k1", "order", "type_24")]


@pytest.mark.asyncio
async def test_past_the_offer_a_call_matches_its_values_for_types_alone(
    monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any]
) -> None:
    """Fails when the extractor's offer past the type cap matches the verbs too, whose
    matcher it would build and scan for an offer that names none."""
    verbs = [_term(f"verb_{i:02}", "accepted") for i in range(25)]
    wired["vocabulary"][TYPED] = [_type(f"type_{i:02}") for i in range(25)] + verbs
    asked: list[bool] = []
    offered = ee.extraction_offer

    async def spied(snap: layers.OntologySnapshot, *texts: str, verbs: bool = True) -> Any:
        asked.append(verbs)
        return await offered(snap, *texts, verbs=verbs)

    monkeypatch.setattr(ee, "extraction_offer", spied)
    value = "type_24 and verb_03 serve orders."
    wired["rows"] = [_row(1, value)]
    model = _model(monkeypatch, {value: []})
    await ee.run_pass()
    [(system, _user)] = model.calls
    assert asked == [False] and _listed(system)[0] == "type_24"


def test_type_rows_go_only_to_the_heads_that_still_hold_the_value() -> None:
    """A head whose value changed since the read takes neither the entities nor the types;
    the types follow the new version, inside the commit's callback."""
    read = sha256_value({"a": 1})
    ch = _CH(
        answers=[
            [
                _mem_row("k1") | {"version": 3, "content_sha256": read},
                _mem_row("k2") | {"version": 3, "content_sha256": sha256_value({"a": 2})},
            ]
        ]
    )
    items = [_item("k1", ["alice"], content_sha256=read), _item("k2", ["bob"], content_sha256=read)]
    types = [
        *entity_type_rows.type_rows(
            items[0] | {"memory_id": _mem_row("k1")["memory_id"]},
            {"alice": "person"},
            typed_at=EPOCH,
        ),
        *entity_type_rows.type_rows(
            items[1] | {"memory_id": _mem_row("k2")["memory_id"]}, {"bob": "person"}, typed_at=EPOCH
        ),
    ]
    written = asyncio.run(memory_repo.apply_entities_batch(items, type_rows=types, ch=ch))
    assert written == {"memory": 1, "memory_embeddings": 0, "entity_type_rows": 1}
    tables = [table for table, _ in ch.inserts]
    assert tables == ["loom.memory", "loom.entity_type_rows"]
    assert ch.inserts[1][1] == [types[0]]


class _TypeRowsFail(_CH):
    """A client whose insert of type rows fails."""

    async def insert(self, table: str, rows: Any, settings: Any = None) -> None:
        if table == "loom.entity_type_rows":
            raise RuntimeError("TIMEOUT")
        await super().insert(table, rows, settings)


@pytest.mark.asyncio
async def test_a_failed_write_of_the_type_rows_keeps_the_written_rows_and_marks_the_pass_partial(
    monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any]
) -> None:
    """The entities land with their version, so the pass counts them and is partial, not
    failed: the heads now hold entities and are not extracted again."""
    value = "web-01 is up."
    row = _row(1, value)
    wired["rows"] = [row]
    held = ("org", "namespace", "user_id", "memory_id", "content_sha256", "value")
    ch = _TypeRowsFail(answers=[[_mem_row("k1") | {c: row[c] for c in held}]])
    monkeypatch.setattr(
        memory_repo,
        "apply_entities_batch",
        functools.partial(entity_store.apply_entities_batch, ch=ch),
    )
    _model(monkeypatch, {value: [{"name": "web-01", "type": "database"}]})
    with pass_context.ensure_pass("entity_extractor") as ctx:
        result = await ee.run_pass()
    assert [table for table, _ in ch.inserts] == ["loom.memory"]
    assert result.rows_written == {"memory": 1, "memory_embeddings": 0}
    outcome = get_registry().snapshot()["entity_extractor"]["last_outcome"]
    assert (outcome["memory_rows_written"], outcome["type_rows_written"]) == (1, 0)
    assert ctx.count == 1 and ctx.first()[:2] == ("entity_types", "RuntimeError")
