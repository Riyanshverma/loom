"""Extraction keeps a relation verb and an operand's predicate as the model wrote them, and
the writers stem each once, as they stem a point write's: a stem stemmed again can change
("founded by" -> "found_by" -> "find_by"), so an extracted fact and a write of the same
fact store one relation, graph-mode search asks for that relation, and the ontology
notes compare verbs in that stored form."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.app import namespace_ontology
from server.identity.domain import ontology_notes, relation_map, relations
from server.identity.domain.relations import RelationDef
from server.llm.client import LLMResult
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry, _BulkSetResult
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import projections
from server.memory.app.extract.keys import apply_relation_keys
from server.memory.app.extract.models import ExtractedFact
from server.memory.app.extract.parse import _parse_fact_list
from server.memory.app.extract.relations import _backfill_relations
from server.memory.app.projections import write_entity_triples
from server.memory.app.triple_projections import write_derived_facts
from server.memory.domain.extracted_facts import keep_latest_relation_keyed
from tests.unit.ch_fake import RecordingCH

# The write's arrival, passed in: the stored rows depend on no clock.
_ARRIVED = datetime(2026, 3, 1, 12)


def _extracted(*triples: tuple[str, str, str]) -> list[list[tuple[str, str, str]]]:
    """Each triple as the extractor's reply states it, one fact each, as parsed."""
    facts = [
        {"key": f"k{i}", "value": "v", "relations": [{"s": s, "v": v, "o": o}]}
        for i, (s, v, o) in enumerate(triples)
    ]
    return [f.relations for f in _parse_fact_list(json.dumps({"facts": facts}))]


def _stated(*triples: tuple[str, str, str]) -> list[list[tuple[str, str, str]]]:
    """Each triple as a point write states it, once its input is validated."""
    return [
        MemorySetInput(
            org="o", namespace="ns", agent="a", memory_key="k", value="v", relations=[t]
        ).relations
        for t in triples
    ]


async def _stored(
    relations: list[list[tuple[str, str, str]]],
    valid_at: list[datetime | None],
    concepts: list[str] | None = None,
    files: list[str] | None = None,
) -> list[dict[str, Any]]:
    """The `loom.entity_triples` rows one write of these entries inserts, by the agent
    `coder`, each entry naming these code concepts and files. The fake reads no rows, so
    the repair closes nothing."""
    write = MemoryBulkSetInput(
        org="o",
        namespace="ns",
        agent="coder",
        entries=[
            _BulkSetEntry(
                memory_key=f"k{i}",
                value="v",
                relations=rels,
                valid_at=at,
                concepts=concepts or [],
                files=files or [],
            )
            for i, (rels, at) in enumerate(zip(relations, valid_at, strict=True))
        ],
    )
    results = [_BulkSetResult(memory_key=e.memory_key, version=0) for e in write.entries]
    ch = RecordingCH(strict=False)
    await write_entity_triples(write, results, ch=ch, arrived_at=_ARRIVED)
    return ch.inserted("loom.entity_triples")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extracted", "stated", "relation"),
    [
        ("founded by", "founded_by", "found_by"),
        ("releases", "releases", "releas"),
        ("supersedes", "supersedes", "supersed"),
    ],
)
async def test_an_extracted_verb_is_stored_as_a_point_writes(
    extracted: str, stated: str, relation: str
) -> None:
    from_extraction = await _stored(_extracted(("acme", extracted, "ann")), [None])
    from_point_write = await _stored(_stated(("acme", stated, "ann")), [None])
    assert [t["relation"] for t in from_extraction] == [relation]
    assert from_extraction == from_point_write


@pytest.mark.asyncio
async def test_an_alias_is_stored_under_its_verbs_form_and_an_inverse_as_stated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rmap = relation_map.build(
        [
            RelationDef("customer_of", inverse="customer", aliases=("client_of",)),
            RelationDef("concerns", aliases=("about",)),
        ]
    )

    async def snapshot(org: str, namespace: str) -> SimpleNamespace:
        return SimpleNamespace(relation_map=rmap)

    monkeypatch.setattr(namespace_ontology, "snapshot_or_none", snapshot)
    folds: list[int] = []
    monkeypatch.setattr(projections.metrics, "record_ontology_fold", folds.append)
    stated = _stated(
        ("acme", "client of", "bob"),
        ("bob", "customers", "acme"),
        ("acme", "renews_on", "may"),
        ("acme", "about", "billing"),
    )
    write = MemoryBulkSetInput(
        org="o",
        namespace="ns",
        agent="coder",
        entries=[
            _BulkSetEntry(memory_key=f"k{i}", value="v", relations=rels, topics=["billing"])
            for i, rels in enumerate(stated)
        ],
    )
    results = [_BulkSetResult(memory_key=e.memory_key, version=0) for e in write.entries]
    ch = RecordingCH(strict=False)
    await write_entity_triples(write, results, ch=ch, arrived_at=_ARRIVED)
    rows = ch.inserted("loom.entity_triples")
    stored = [(t["subject"], t["relation"], t["object"]) for t in rows]
    # The facet edge Loom mints on a topic is never folded: it is no writer's verb.
    assert stored == [
        ("acme", "custom_of", "bob"),
        ("coder", "about", "billing"),
        ("bob", "custom", "acme"),
        ("coder", "about", "billing"),
        ("acme", "renew_on", "may"),
        ("coder", "about", "billing"),
        ("acme", "concern", "billing"),
        ("coder", "about", "billing"),
    ]
    links = ch.inserted("loom.entity_triple_memories")
    assert [t["relation"] for t in links][0] == "custom_of"
    # Two stated triples folded; a replay that only repairs inserts, and counts, none.
    assert folds == [2]
    await write_entity_triples(
        write, results, ch=RecordingCH(strict=False), inserted_at=_ARRIVED, repaired=[]
    )
    assert folds == [2]


@pytest.mark.asyncio
async def test_an_extracted_ended_verb_moves_before_a_dated_value_as_a_point_writes() -> None:
    # "lived in" states an ended state only as written: its stem reads "live_in".
    triples = (("user", "lived in", "london"), ("user", "lives in", "paris"))
    moved_in = _ARRIVED - timedelta(days=30)
    from_extraction = await _stored(_extracted(*triples), [None, moved_in])
    from_point_write = await _stored(_stated(*triples), [None, moved_in])
    london, paris = from_extraction
    assert london["relation"] == paris["relation"] == "live_in"
    assert london["seen_at"] < paris["valid_from"] == moved_in
    assert from_extraction == from_point_write


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verb", "concept", "edge"),
    [
        ("fixing", "TimeoutError", "fixes"),  # its stem reads as a fix
        ("patches", "TimeoutError", "fixes"),
        ("null checks", "TimeoutError", "fixes"),  # null-check stems only its head
        ("null_checking", "TimeoutError", "fixes"),
        ("hit", "TimeoutError", "causes"),
        ("imports", "requests", "imports"),  # an explicit code verb, as written
        ("fixes", "requests", "fixes"),
        ("uses", "requests", "references"),
    ],
)
async def test_an_extracted_verb_types_a_code_facet_edge_as_a_bulk_writes(
    verb: str, concept: str, edge: str
) -> None:
    # A point write carries no code concepts, so only a bulk entry mints a facet edge.
    triple = ("acme", verb, "ann")
    from_extraction = await _stored(_extracted(triple), [None], [concept])
    from_bulk_write = await _stored(_stated(triple), [None], [concept])
    assert [t["relation"] for t in from_extraction if t["subject"] == "coder"] == [edge]
    assert from_extraction == from_bulk_write


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verb", "edge"),
    [
        ("fixes", "fixes"),  # an explicit code verb, as written, types every facet edge
        ("causes", "causes"),
        ("edits", "modifies"),
    ],
)
async def test_an_extracted_code_verb_types_a_file_facet_edge_as_a_bulk_writes(
    verb: str, edge: str
) -> None:
    triple = ("commit", verb, "timeouterror")
    from_extraction = await _stored(_extracted(triple), [None], files=["server/x.py"])
    from_bulk_write = await _stored(_stated(triple), [None], files=["server/x.py"])
    assert [t["relation"] for t in from_extraction if t["subject"] == "coder"] == [edge]
    assert from_extraction == from_bulk_write


def test_parse_keeps_the_verb_as_written_and_drops_one_that_stores_as_nothing() -> None:
    (relations,) = _extracted(("Acme", " Founded \n By ", "Ann"))
    assert relations == [("acme", "Founded By", "ann")]
    for verb in ("is", "has", "!!", "x"):
        assert _extracted(("acme", verb, "ann")) == [[]], verb


def test_parse_keeps_one_triple_per_stored_triple() -> None:
    # Both spellings store `user live_in paris`: one relation, so the fact is keyed by it.
    spellings = [
        {"s": "user", "v": "lives in", "o": "paris"},
        {"s": "the user's", "v": "lives_in", "o": "Paris"},
    ]
    reply = {
        "key": "home",
        "value": "User lives in Paris.",
        "entities": ["user", "paris"],
        "relations": spellings,
    }
    (fact,) = _parse_fact_list(json.dumps({"facts": [reply]}))
    assert fact.relations == [("user", "lives in", "paris")]
    (keyed,) = apply_relation_keys([fact])
    assert keyed.memory_key == "user_lives_in"


def test_parse_drops_a_triple_by_its_canonical_ends_as_a_point_write_refuses_it() -> None:
    # `the x` is `x` once canonical and `!!` is nothing: a point write refuses both.
    for refused in (("the x", "owns", "ann"), ("acme", "owns", "!!")):
        with pytest.raises(ValueError):
            _stated(refused)
        assert _extracted(refused) == [[]], refused
    # `I` is `user` once canonical: a point write takes it, and so does the parser.
    kept = ("I", "owns", "ann")
    assert _extracted(kept) == [[("i", "owns", "ann")]]
    assert _stated(kept) == [[kept]]


def test_a_fact_without_a_relation_list_keeps_its_derived_operands() -> None:
    reply = {
        "facts": [
            {
                "key": "k",
                "value": "User bought two lamps.",
                "relations": None,
                "derived": [{"predicate": "bought", "object": "lamp", "numeric_value": 2}],
            }
        ]
    }
    (fact,) = _parse_fact_list(json.dumps(reply))
    assert fact.relations == []
    assert [(d["predicate"], d["object"]) for d in fact.derived] == [("bought", "lamp")]


async def _stored_operands(derived: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The `loom.derived_facts` rows one bulk write of these operands inserts, less the
    insert time."""
    write = MemoryBulkSetInput(
        org="o",
        namespace="ns",
        agent="a",
        entries=[_BulkSetEntry(memory_key="k", value="v", derived=derived)],
    )
    ch = RecordingCH(strict=False)
    await write_derived_facts(write, [_BulkSetResult(memory_key="k", version=0)], ch=ch)
    return [
        {k: v for k, v in row.items() if k != "created_at"}
        for row in ch.inserted("loom.derived_facts")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("predicate", "stored"),
    [("released", "releas"), ("founded", "found"), ("raise", "rais"), ("bought", "buy")],
)
async def test_an_extracted_operand_is_stored_as_a_bulk_writes(predicate: str, stored: str) -> None:
    operand = {"predicate": predicate, "object": "album"}
    reply = {"facts": [{"key": "k", "value": "v", "derived": [operand]}]}
    (fact,) = _parse_fact_list(json.dumps(reply))
    from_extraction = await _stored_operands(fact.derived)
    assert [row["predicate"] for row in from_extraction] == [stored]
    assert from_extraction == await _stored_operands([operand])


def test_parse_drops_an_operand_whose_predicate_the_writer_drops() -> None:
    operands = [{"predicate": p, "object": "lamp"} for p in ("is", "x", " Bought \n ")]
    reply = {"facts": [{"key": "k", "value": "v", "derived": operands}]}
    (fact,) = _parse_fact_list(json.dumps(reply))
    assert [d["predicate"] for d in fact.derived] == ["Bought"]


class _BackfillClient:
    def __init__(self, relations: list[dict[str, Any]]) -> None:
        self.text = json.dumps({"relations": relations})

    async def complete(self, **_: Any) -> LLMResult:
        return LLMResult(text=self.text, tokens_in=1, tokens_out=1, provider="t", model="t")


@pytest.mark.asyncio
async def test_the_backfill_keeps_verbs_as_written_and_one_triple_per_stored_triple() -> None:
    client = _BackfillClient(
        [
            {"i": 0, "s": "acme", "v": "founded  by", "o": "ann"},
            {"i": 0, "s": "acme", "v": "founded_by", "o": "ann"},  # stored as the one above
            {"i": 0, "s": "acme's", "v": "Founded By", "o": "the ann"},  # and so is this
            {"i": 0, "s": "acme", "v": "is", "o": "company"},  # a copula stores as nothing
            {"i": 0, "s": "acme", "v": "employs", "o": "bob"},
            {"i": 1, "s": "the x", "v": "owns", "o": "ann"},  # `x` once canonical
        ]
    )
    facts = [
        ExtractedFact("k", "Acme was founded by Ann.", entities=["acme", "ann"]),
        ExtractedFact("k2", "The X owns Ann.", entities=["x", "ann"]),
    ]
    out, _, gained = await _backfill_relations(facts, client=client)
    assert gained == 1
    assert out[0].relations == [("acme", "founded by", "ann"), ("acme", "employs", "bob")]
    assert out[1].relations == []


@pytest.mark.asyncio
async def test_a_first_pass_and_a_backfilled_fact_key_a_single_valued_verb_alike() -> None:
    value = "User lives in Paris."
    stated = {"s": "user", "v": "lives in", "o": "paris"}
    reply = {
        "facts": [
            {
                "key": "user_home",
                "value": value,
                "entities": ["user", "paris"],
                "relations": [stated],
            }
        ]
    }
    (first_pass,) = _parse_fact_list(json.dumps(reply))
    client = _BackfillClient([{"i": 0, **stated}])
    facts = [ExtractedFact("k", value, entities=["user", "paris"])]
    (backfilled,), _, _ = await _backfill_relations(facts, client=client)
    # `lives in` is single-valued in the seed list. Both keys spell the verb as written,
    # not its stem (`user_live_in`).
    keyed = apply_relation_keys([first_pass, backfilled])
    assert [f.memory_key for f in keyed] == ["user_lives_in", "user_lives_in"]


class _QueryLLM:
    """States one query triple with `verb`, and answers the verb-synonym call with
    `synonyms`, or fails it when there are none, so the verb set holds the triple's own
    verb alone."""

    def __init__(self, verb: str, synonyms: list[str] | None = None) -> None:
        self.verb = verb
        self.synonyms = synonyms

    async def complete(self, system: str = "", user: str = "", **_: Any) -> LLMResult:
        if user.startswith("verb:"):
            if self.synonyms is None:
                raise RuntimeError("synonym call failed")
            text = json.dumps(self.synonyms)
        else:
            text = json.dumps([{"s": "Acme", "v": self.verb, "o": "?"}])
        return LLMResult(text=text, tokens_in=1, tokens_out=1, provider="t", model="t")


class _TwoInflections(_QueryLLM):
    """States one verb in two inflections, one query triple each, and counts the
    verb-synonym calls."""

    def __init__(self) -> None:
        super().__init__("founded", ["established"])
        self.synonym_calls = 0

    async def complete(self, system: str = "", user: str = "", **more: Any) -> LLMResult:
        if user.startswith("verb:"):
            self.synonym_calls += 1
            return await super().complete(system, user, **more)
        stated = [{"s": "Acme", "v": "founded", "o": "?"}, {"s": "Beta", "v": "founds", "o": "?"}]
        return LLMResult(
            text=json.dumps(stated), tokens_in=1, tokens_out=1, provider="t", model="t"
        )


async def _asked(monkeypatch: pytest.MonkeyPatch, llm: _QueryLLM) -> tuple[str, list[str]]:
    """The subject and the relation set graph-mode triple matching asks for, with `llm`
    as the model."""
    params = await _match_params(monkeypatch, llm)
    return params["sub0"], params["rels0"]


async def _match_params(monkeypatch: pytest.MonkeyPatch, llm: _QueryLLM) -> dict[str, Any]:
    """The parameters of the one triple match graph-mode triple matching sends, with `llm`
    as the model."""
    import server.core.ch as ch_mod
    import server.llm.client as llm_client
    from server.memory.app.search.graph import _run_triple_matching

    ch = RecordingCH(strict=False)
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: llm)
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    # No request org is bound, so neither LLM cache is read or stored.
    ctx = SimpleNamespace(
        input=SimpleNamespace(org="o", query="q", search_mode="graph"),
        llm_free=False,
        actual_work={},
        search_budget=SimpleNamespace(note_llm_call=lambda n: None),
        query_triples=[],
        namespaces=["ns"],
        triple_matched_by_ns={},
    )
    await _run_triple_matching(ctx)  # type: ignore[arg-type]
    (match,) = [c for c in ch.calls if "rels0" in c.params]
    return dict(match.params)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "extracted"),
    [
        ("founded_by", "founded by"),
        ("released", "releases"),
        ("raises", "raised"),
        ("co-founded", "co-founded"),  # its stem keeps `-`; the relation turns it into `_`
    ],
)
async def test_a_graph_query_verb_asks_for_the_relation_an_extraction_stores(
    monkeypatch: pytest.MonkeyPatch, asked: str, extracted: str
) -> None:
    (row,) = await _stored(_extracted(("acme", extracted, "ann")), [None])
    asked_for = await _asked(monkeypatch, _QueryLLM(asked))
    assert asked_for == (row["subject"], [row["relation"]])


@pytest.mark.asyncio
async def test_a_graph_query_asks_each_verb_synonym_once_as_triples_store_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `co-created` and `co.created` stem apart (`co-creat`, `co.creat`) and are stored as
    # one relation, asked once.
    llm = _QueryLLM("co-founded", ["co-created", "co.created", "started"])
    verbs = ("co-founded", "co-created", "started")
    rows = await _stored(_extracted(*(("acme", v, "ann") for v in verbs)), [None] * 3)
    assert await _asked(monkeypatch, llm) == ("acme", [row["relation"] for row in rows])


@pytest.mark.asyncio
async def test_a_graph_query_verb_in_two_inflections_is_expanded_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `founded` and `founds` stem to `found`: two calls run at once would each miss the
    # per-org cache and pay for the same synonym set.
    llm = _TwoInflections()
    params = await _match_params(monkeypatch, llm)
    assert llm.synonym_calls == 1
    assert params["rels0"] == params["rels1"] and "found" in params["rels0"]


@pytest.mark.parametrize(
    ("subject", "value", "entities", "key"),
    [
        # The triple writer stores `I` as `user`, and the key names it so.
        ("I", "I live in Paris.", ["I", "paris"], "user_lives_in"),
        ("me", "Me, I live in Paris.", ["me", "paris"], "user_lives_in"),
        # Any other subject keys as written, a first-person form the triple folds too.
        ("the user", "The user lives in Paris.", ["user", "paris"], "the_user_lives_in"),
        # A subject the entities miss is named by a value that opens with it as written.
        ("I", "I live in Paris.", ["paris"], "user_lives_in"),
        ("the company", "The company lives in Paris.", ["paris"], "the_company_lives_in"),
        ("O'Brien", "O'Brien lives in Paris.", ["paris"], "o_brien_lives_in"),
        # A value that only starts with the letter does not name the subject.
        ("I", "In 2020 I moved to Paris.", ["paris"], "home"),
    ],
)
def test_a_relation_key_names_a_first_person_pronoun_user_and_any_other_subject_as_written(
    subject: str, value: str, entities: list[str], key: str
) -> None:
    stated = {"s": subject, "v": "lives in", "o": "Paris"}
    reply = {"key": "home", "value": value, "entities": entities, "relations": [stated]}
    (fact,) = _parse_fact_list(json.dumps({"facts": [reply]}))
    (keyed,) = apply_relation_keys([fact])
    assert keyed.memory_key == key


def test_a_customer_relation_keeps_its_own_key_beside_the_users_in_one_batch() -> None:
    # The triples store both subjects as `user`; the keys stay apart, so neither fact
    # drops the other before the write.
    reply = {
        "facts": [
            {
                "key": "job",
                "value": "User works at Globex.",
                "entities": ["user", "globex"],
                "relations": [{"s": "user", "v": "works_at", "o": "globex"}],
            },
            {
                "key": "job",
                "value": "The customer works at Acme.",
                "entities": ["customer", "acme"],
                "relations": [{"s": "the customer", "v": "works_at", "o": "acme"}],
            },
        ]
    }
    keyed = apply_relation_keys(_parse_fact_list(json.dumps(reply)))
    assert [(f.memory_key, f.key_from_relation) for f in keyed] == [
        ("user_works_at", True),
        ("the_customer_works_at", True),
    ]
    facts = [{"key": f.memory_key, "key_from_relation": f.key_from_relation} for f in keyed]
    assert keep_latest_relation_keyed(facts) == (facts, [])


def _notes(accepted: list[str | RelationDef], *verbs: str) -> list[tuple[str, str]]:
    """The (verb, reason) of each ontology note on a write stating each verb, under these
    accepted verbs, each a name or a whole definition."""
    defs = [RelationDef(a) if isinstance(a, str) else a for a in accepted]
    snapshot = namespace_ontology.OntologySnapshot(
        relations=relations.index(defs),
        relation_map=relation_map.build(defs),
    )
    triples = [("acme", v, "ann") for v in verbs]
    notes = ontology_notes.for_write(snapshot, relations=triples, given=None, entities=())
    return [(n.name, n.reason) for n in notes.notes]


@pytest.mark.parametrize(
    ("accepted", "extracted", "expected"),
    [
        ("manag_by", "managed by", []),  # a tune draft names the stored form
        ("founded_by", "founded by", []),  # a registered name, as said
        ("owns", "owns", []),
        ("depends_on", "depends on", []),
        (RelationDef("depends_on", aliases=("requires",)), "requires", [("requires", "alias")]),
        # A draft whose stored form stems again, with the verb as said as its alias.
        (
            RelationDef("found_by", aliases=("founded_by",)),
            "founded by",
            [("founded by", "alias")],
        ),
    ],
)
def test_an_accepted_name_or_alias_registers_each_verb_stored_as_it(
    accepted: str | RelationDef, extracted: str, expected: list[tuple[str, str]]
) -> None:
    assert _notes([accepted], extracted) == expected


def test_an_unregistered_verb_draws_one_note_per_stored_form() -> None:
    # `find_by` is `founded by` stemmed twice.
    notes = _notes(["find_by"], "founded by", "Managed  By", "managed_by")
    assert notes == [("founded by", "unregistered"), ("Managed By", "unregistered")]


def test_an_accepted_name_is_read_as_a_stated_verb() -> None:
    # Fails when the notes read a name in another form than declared cardinality and a
    # closure do: an accepted `found_by` is stored `find_by`, so it covers `found by`
    # (located), and `founded by`, stored `found_by`, is unregistered.
    assert _notes(["found_by"], "found by") == []
    assert _notes(["found_by"], "founded by") == [("founded by", "unregistered")]


def test_a_form_two_accepted_verbs_claim_draws_no_note() -> None:
    # Fails when the notes read only the map's resolved forms, which leave a collision
    # out: both names are in the vocabulary, and the snapshot logs the collision instead.
    assert _notes(["find_by", "found_by"], "found by") == []


def test_a_verb_stated_by_its_inverse_draws_no_note() -> None:
    # The relation map reads a triple stored under `need_by` from its other end.
    assert _notes([RelationDef("depends_on", inverse="needed_by")], "needed by") == []
