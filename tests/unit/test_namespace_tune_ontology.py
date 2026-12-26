"""namespace.tune's ontology drafts.

A relation verb the namespace's rows state on enough memories and facts, that no term
names at any status and that folds as no word of a term that applies, a seed relation's
included, drafts an accept and a reject, both namespace.register_ontology.
Entity types are drafted only on request, for an admin, under the spend cap and the model
timeout; of the model's reply the server keeps a plain lower-case name no entry holds and
that holds no sampled entity, with enough members from the sample, and a definition in
printable ASCII that names no sampled entity.
Verbs are compared and drafted as triples store them. The three reads run on
clickhouse-local against the real tables.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.api.models_namespace_catalog import NamespaceRegisterOntologyInput
from server.identity.api.models_namespace_tune import NamespaceTuneInput, NamespaceTuneOutput
from server.identity.app import namespace_tune as tune
from server.identity.app import namespace_tune_ontology as onto
from server.identity.domain import relations
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.observability.budget_shape import current_budget_shape
from server.observability.genai import current_stage
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl

SAMPLE = ["alice", "bob", "carol", "dave", "erin", "billing-api", "ledger", "search", "src/app.py"]


def _prose_names(p: Any) -> list[str]:
    """The exact names in `p.refs` that its prose still spells out."""
    text = " ".join([p.scope, p.title, p.rationale, p.historical, p.limits, p.apply.guard])
    return [r for r in p.refs if r in text]


def _entry(
    kind: str,
    name: str,
    status: str = "accepted",
    aliases: tuple[str, ...] = (),
    hidden: bool = False,
) -> Any:
    return SimpleNamespace(
        kind=kind, name=name, status=status, aliases=list(aliases), hidden=hidden
    )


def _listed(entries: list[Any]) -> list[Any]:
    """`entries`, then each seed relation none of them stores, as the list serves them."""
    stored = {(e.kind, e.name) for e in entries}
    seed = [
        _entry("relation_verb", d.name, aliases=d.aliases)
        for d in relations.seed()
        if ("relation_verb", d.name) not in stored
    ]
    return [*entries, *seed]


class World:
    """What the ontology drafts read, as values a test changes."""

    def __init__(self) -> None:
        self.entries: list[Any] = []
        self.verbs: list[dict[str, Any]] = []
        self.over_cap: bool | None = False  # None: the spend read fails
        self.writers_fail = False
        self.writer_reads = 0
        self.refuse_model = False
        self.revisions_fail = False
        self.reply: dict[str, Any] = {"types": []}
        self.stop_reason = "stop"
        self.delay_s = 0.0
        self.calls: list[dict[str, Any]] = []
        self.typed_with: list[str] | None = None
        self.sample = list(SAMPLE)
        # The graph reads made, by name, and the ids each identity read asked for.
        self.reads: list[str] = []
        self.identity_reads: list[list[str]] = []
        # The rows each citation read was sent.
        self.cited: list[list[Any]] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def listed(inp: Any) -> Any:
            assert inp.status is None  # every status: a rejected name is not drafted again
            assert inp.origin is None  # every origin: the seed relations' words are taken
            self.reads.append("ontology")
            return SimpleNamespace(entries=_listed(self.entries))

        async def verbs(*a: Any, **k: Any) -> Any:
            self.reads.append("verbs")
            return self.verbs

        async def identities(org: str, ns: str, ids: Any, **_: Any) -> Any:
            self.identity_reads.append(list(ids))
            return {i: ("bot", "-", "-", f"notes/{i.removeprefix('id-')}") for i in ids}

        async def writers(*a: Any, **k: Any) -> Any:
            self.writer_reads += 1
            if self.writers_fail:
                raise RuntimeError("writers")
            return [{"agent": "bot", "rows": 3, "total": 1, "total_rows": 3}]

        async def untyped(org: str, ns: str, types: Any, *, scope: ReadFilters, limit: int) -> Any:
            self.typed_with = list(types)
            return self.sample

        async def profiles(
            org: str, ns: str, entities: Any, *, scope: ReadFilters, name_pattern: str
        ) -> Any:
            assert name_pattern == tune.PLAIN_NAME.pattern
            # A relation that is not a plain name, should the SQL filter let one through.
            return [
                {"entity": "alice", "relation": "own", "role": "subject", "n": 3},
                {"entity": "alice", "relation": "gehört_zu", "role": "subject", "n": 2},
            ]

        async def over_cap(org: str, ns: str) -> bool:
            if self.over_cap is None:
                raise RuntimeError("spend")
            return self.over_cap

        async def revisions_for(org: str, ns: str, samples: Any, *, scope: Any) -> Any:
            self.cited.append(list(samples))
            if self.revisions_fail:
                raise RuntimeError("revisions")
            return {}

        async def require() -> None:
            if self.refuse_model:
                raise PermissionError("the org's customer policy refuses the model")

        world = self

        class Client:
            async def complete(self, system: str, user: str, **kw: Any) -> Any:
                world.calls.append(
                    {
                        "system": system,
                        "data": json.loads(user),
                        "stage": current_stage(),
                        "shape": current_budget_shape(),
                        **kw,
                    }
                )
                await asyncio.sleep(world.delay_s)
                return SimpleNamespace(text=json.dumps(world.reply), stop_reason=world.stop_reason)

        monkeypatch.setattr(onto, "handle_namespace_list_ontology", listed)
        monkeypatch.setattr(onto.store, "relation_verbs", verbs)
        monkeypatch.setattr(onto.store, "row_identities", identities)
        monkeypatch.setattr(onto.store, "extraction_writers", writers)
        monkeypatch.setattr(onto.store, "untyped_entities", untyped)
        monkeypatch.setattr(onto.store, "relation_profiles", profiles)
        monkeypatch.setattr(onto, "operation_over_share", over_cap)
        monkeypatch.setattr(tune, "revisions_for", revisions_for)
        monkeypatch.setattr("server.llm.customer.require", require)
        monkeypatch.setattr("server.llm.client.get_llm_client", lambda: Client())


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    w.install(monkeypatch)
    return w


async def _drafts(
    policy: str | None = "", unavailable: str = "", **kw: Any
) -> tuple[list[Any], NamespaceTuneOutput, tune.TuneRun]:
    """The drafts for a caller who reads the rules (`policy` "", none set), or, with
    `policy=None`, for one who does not, `unavailable` saying why."""
    run = tune.TuneRun(NamespaceTuneInput(org="o", namespace="ns", **kw))
    out = NamespaceTuneOutput(org="o", namespace="ns", computed_at=tune.naive_utc_now())
    out.extraction_policy, out.extraction_policy_unavailable = policy, unavailable
    return await onto.ontology_drafts(run, out), out, run


def _verb(name: str, memories: int = 7) -> dict[str, Any]:
    return {
        "relation": name,
        "memories": memories,
        "triples": 9,
        "sample_ids": [f"id-{name}"],
    }


@pytest.mark.asyncio
async def test_a_stated_verb_drafts_an_accept_and_a_reject(world: World) -> None:
    # Triples store a verb's stem: `owns` is `own`, `founded_by` is `found_by`.
    world.verbs = [_verb(v) for v in ("own", "bad verb!", "run_on", "found_by", "depend_on")]
    world.verbs.append(_verb("report_to"))
    # Registered at any status, in any inflection, a verb is not drafted again.
    world.entries = [
        _entry("relation_verb", "Owns", "tombstoned"),
        _entry("relation_verb", "runs on"),
        _entry("relation_verb", "founded_by"),
    ]
    drafts, out, run = await _drafts(max_ontology_proposals=1)
    (d,) = drafts
    args = {
        "org": "o",
        "namespace": "ns",
        "kind": "relation_verb",
        "name": "depend_on",
        "description": "",
        # Both writes name the state the draft was read at: no entry of this kind and name.
        "if_match_sha256": "absent",
    }
    assert (d.target, d.proposed, d.current) == ("namespace.ontology", "depend_on", "")
    assert d.id == tune.proposal_id("namespace.ontology", "relation_verb:depend_on")
    assert "the stemmed form triples store it in" in d.rationale
    assert (d.apply.op, d.apply.required_role) == ("namespace.register_ontology", "admin")
    assert d.apply.args == {**args, "status": "accepted"}
    assert d.reject is not None and d.reject.op == "namespace.register_ontology"
    assert d.reject.args == {**args, "status": "tombstoned"}
    assert (
        d.apply.guard
        == d.reject.guard
        == (
            "The name must still be unregistered: an entry of this kind and name that the "
            "namespace stored since the drafts were read, at any status, refuses the write."
        )
    )
    # The register reads the precondition from either write as drafted.
    for write in (d.apply, d.reject):
        assert NamespaceRegisterOntologyInput(**write.args).if_match_sha256 == "absent"
    assert d.evidence.supporting_count == 7
    assert "9 distinct pairs of entities across 7 memories" in d.rationale
    assert (d.affected_agents, d.affected_agents_total) == (["bot"], 1)
    assert world.calls == [] and out.model_used is False and run.skipped == []
    # The identities read are the drafted verb's samples only.
    assert world.identity_reads == [["id-depend_on"]]
    assert [s["memory_key"] for c in world.cited for s in c] == ["notes/depend_on"]
    # The names its text says in words, none spelled out there.
    assert d.refs == [
        "if_match_sha256",
        "namespace.list_ontology",
        "memory.set_from_messages",
        "ontology_notes",
    ]
    assert _prose_names(d) == []


@pytest.mark.asyncio
async def test_a_drafted_form_that_stems_again_says_what_its_entry_covers(world: World) -> None:
    # Fails when the draft of `found_by` hides that a register stems the name again: the
    # accepted entry covers `find_by`, not the triples counted, for a cardinality, a
    # transitive mark and the notes a write answers. A form that stems to itself says
    # nothing of it.
    world.verbs = [_verb("found_by"), _verb("depend_on")]
    found, depend = (await _drafts())[0]
    assert found.limits.endswith(
        " A registered name is stemmed as a stated verb is, and `found_by` stems again to "
        "`find_by`, so this entry covers the triples stored as `find_by`, not the ones "
        "counted here: a cardinality or a transitive mark on it does not reach them, and "
        "a write that states them still answers a note. The verb as the memories state it "
        "(the spelling stored as `found_by`), added as an alias, covers them."
    )
    # Notes start once the namespace accepts a verb or a type, on every memory write.
    assert depend.limits.endswith(
        "Once the namespace accepts any verb or entity type, each memory write answers a note "
        "for each verb it states that no relation holds; accepting a verb stemmed twice "
        "(`find_by` for `founded by`) does not end the note for `founded by`."
    )


@pytest.mark.asyncio
async def test_a_failed_writers_read_leaves_the_drafts_with_no_agents(world: World) -> None:
    world.verbs = [_verb("depend_on")]
    world.writers_fail = True
    (d,), _, run = await _drafts()
    assert (d.affected_agents, d.affected_agents_total) == ([], None)
    assert run.skipped == ["extraction.writers: RuntimeError"]


@pytest.mark.asyncio
async def test_no_draft_reads_no_writers(world: World) -> None:
    drafts, _, _ = await _drafts()
    assert drafts == [] and world.writer_reads == 0


@pytest.mark.parametrize(
    ("registered", "stored"),
    [
        # Rejected as drafted, from the stem triples store or a double stem stored triples
        # can also hold.
        ("found_by", "found_by"),
        ("find_by", "find_by"),
        # Registered by hand: blocks both the stem and the double stem.
        ("founded_by", "found_by"),
        ("founded_by", "find_by"),
        # A seed relation's name, its row stored by hiding the relation: it blocks the
        # stemmed form too.
        ("blocks", "block"),
    ],
)
@pytest.mark.asyncio
async def test_a_registered_verb_blocks_every_form_a_write_stores(
    world: World, registered: str, stored: str
) -> None:
    world.verbs = [_verb(stored)]
    world.entries = [_entry("relation_verb", registered, "tombstoned")]
    drafts, _, _ = await _drafts()
    assert drafts == []


@pytest.mark.asyncio
async def test_a_seed_relation_blocks_its_words(world: World) -> None:
    # Triples store `member_of` as written and `blocks` as `block`. A draft of the seed's
    # name could not be declined, which would hide the relation, and the register refuses
    # a name that folds as `blocks` while the relation applies: Use for memory facts reads
    # `block` as `blocks` instead. Hidden, the relation still holds its words, which its
    # show brings back.
    world.verbs = [_verb("member_of"), _verb("block"), _verb("depend_on")]
    drafts, _, _ = await _drafts()
    assert [d.proposed for d in drafts] == ["depend_on"]
    world.entries = [_entry("relation_verb", "blocks", "tombstoned", hidden=True)]
    drafts, _, _ = await _drafts()
    assert [d.proposed for d in drafts] == ["depend_on"]


@pytest.mark.asyncio
async def test_a_name_the_register_would_refuse_to_accept_is_not_drafted(world: World) -> None:
    # Each folds as an accepted entry's name or alias, of any kind (`key_text`), which
    # `_words` alone does not see: a plural, and an alias.
    world.entries = [
        _entry("entity_type", "customer", aliases=("client",)),
        _entry("relation_verb", "depend_on"),
        _entry("entity_type", "ledger", "pending"),
    ]
    world.verbs = [_verb("customers"), _verb("depends_on"), _verb("run_on")]
    people = ["alice", "bob", "carol", "dave", "erin"]
    names = ("customers", "clients", "client", "ledgers", "team")
    world.reply = {"types": [{"name": n, "members": people} for n in names]}
    drafts, _, _ = await _drafts(draft_entity_types=True)
    # A pending entry's name blocks only itself: accepting `ledgers` beside it is not refused.
    assert [d.proposed for d in drafts] == ["run_on", "ledgers", "team"]


@pytest.mark.asyncio
async def test_a_failed_citation_read_names_the_draft_not_the_verb_read(world: World) -> None:
    world.verbs = [_verb("depend_on"), _verb("run_on")]
    world.revisions_fail = True
    drafts, _, run = await _drafts()
    assert [d.proposed for d in drafts] == ["depend_on", "run_on"]
    assert run.skipped == [
        "ontology.verbs.depend_on.cited: RuntimeError",
        "ontology.verbs.run_on.cited: RuntimeError",
    ]


@pytest.mark.asyncio
async def test_no_ontology_proposals_reads_nothing(world: World) -> None:
    world.verbs = [_verb("depend_on")]
    drafts, _, _ = await _drafts(max_ontology_proposals=0, draft_entity_types=True)
    assert drafts == [] and world.calls == [] and world.typed_with is None
    assert world.reads == [] and world.writer_reads == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "why",
    [
        "only the org's admin or an admin of the namespace reads the extraction rules",
        "the caller's access could not be read",
    ],
)
async def test_entity_types_need_a_caller_who_reads_the_rules(world: World, why: str) -> None:
    drafts, out, run = await _drafts(policy=None, unavailable=why, draft_entity_types=True)
    assert drafts == [] and world.calls == [] and out.model_used is False
    assert world.typed_with is None and run.skipped == [f"ontology.entity_types: {why}"]


@pytest.mark.asyncio
async def test_an_llm_free_read_reads_no_sample_and_calls_no_model(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import llm_free

    monkeypatch.setattr(settings, "reads_llm_free", True)
    with llm_free.serving(SimpleNamespace(read_only=True)):
        drafts, out, run = await _drafts(draft_entity_types=True)
    assert drafts == [] and world.calls == [] and out.model_used is False
    assert world.typed_with is None
    assert run.skipped == ["ontology.entity_types: LOOM_READS_LLM_FREE makes reads LLM-free"]


@pytest.mark.asyncio
async def test_a_server_with_no_llm_reads_no_sample_and_calls_no_model(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "llm_provider", "none")
    monkeypatch.setattr(settings, "llm_model", "")
    drafts, out, run = await _drafts(draft_entity_types=True)
    assert drafts == [] and world.calls == [] and out.model_used is False
    assert world.typed_with is None
    assert run.skipped == [
        "ontology.entity_types: LOOM_LLM_PROVIDER=none runs no server-side LLM job"
    ]


@pytest.mark.asyncio
async def test_a_min_rows_no_reply_can_meet_calls_no_model(world: World) -> None:
    drafts, out, run = await _drafts(min_rows=13, draft_entity_types=True)
    assert drafts == [] and world.calls == [] and out.model_used is False
    assert run.skipped == ["ontology.entity_types: min_rows is above 12 members"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("over_cap", "skipped"),
    [
        (True, "the namespace reached its daily spend cap"),
        # A spend that cannot be read is said apart from a spent one, and stops the call.
        (None, "RuntimeError"),
    ],
)
async def test_an_over_cap_namespace_calls_no_model(
    world: World, over_cap: bool | None, skipped: str
) -> None:
    world.over_cap = over_cap
    drafts, out, run = await _drafts(draft_entity_types=True)
    assert drafts == [] and world.calls == [] and out.model_used is False
    assert world.typed_with is None, "the spend is checked before the sample is read"
    assert run.skipped == [f"ontology.entity_types: {skipped}"]


@pytest.mark.asyncio
async def test_a_customer_policy_that_refuses_the_model_calls_none(world: World) -> None:
    world.refuse_model = True
    drafts, out, run = await _drafts(draft_entity_types=True)
    assert drafts == [] and world.calls == [] and out.model_used is False
    assert run.skipped == ["ontology.entity_types: PermissionError"]


@pytest.mark.asyncio
async def test_a_slow_model_is_skipped_not_raised(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "namespace_tune_types_timeout_s", 0.01)
    world.delay_s = 1.0
    drafts, out, run = await _drafts(draft_entity_types=True)
    assert drafts == [] and out.model_used is True
    assert run.skipped == ["ontology.entity_types: TimeoutError"]


@pytest.mark.asyncio
async def test_a_cut_off_reply_drafts_nothing(world: World) -> None:
    world.stop_reason = "length"
    world.reply = {"types": [{"name": "person", "members": SAMPLE[:5]}]}
    drafts, _, run = await _drafts(draft_entity_types=True)
    assert drafts == [] and run.skipped == ["ontology.entity_types: the reply stopped (length)"]


@pytest.mark.asyncio
async def test_the_server_keeps_only_safe_types_from_the_reply(world: World) -> None:
    people = ["alice", "bob", "carol", "dave", "erin"]
    world.entries = [
        _entry("entity_type", "service"),
        _entry("entity_type", "owner", "tombstoned"),
        # Folded as names are: the fullwidth spelling is `billing service`.
        _entry("entity_type", "Ｂｉｌｌｉｎｇ Service", "tombstoned"),
        # Another kind's retired name: an accepted one would be refused (`name_taken`).
        _entry("relation_verb", "person", "tombstoned"),
    ]
    world.reply = {
        "types": [
            # Kept: five sampled members; the invented one and the repeat are dropped.
            {
                "name": "person",
                "definition": "A  human\nwho works here.",
                "members": people + ["zed", "bob"],
            },
            {"name": "Team", "members": people},  # not lower case
            {"name": "datastore", "members": people[:4]},  # too few members
            {"name": "owner", "members": people},  # rejected before
            {"name": "service", "members": people},  # accepted before
            {"name": "billing_service", "members": people},  # registered as its words
            {"name": "team", "definition": "Like Alice's group.", "members": people},
        ]
    }
    many = [f"svc{n}" for n in range(15)]
    world.sample = [*world.sample, *many]
    world.reply["types"].append({"name": "component", "members": many})
    drafts, out, run = await _drafts(draft_entity_types=True)
    assert out.model_used is True and run.skipped == []
    assert [(d.proposed, d.apply.args["description"]) for d in drafts] == [
        ("person", "A human who works here."),
        # The definition named a sampled entity: the admin writes one.
        ("team", ""),
        ("component", ""),
    ]
    # A draft lists the first 12 members and counts every one the model grouped.
    component = drafts[2]
    assert component.evidence.supporting_count == 15 and "`svc12`" not in component.rationale
    assert "grouped 15 of the" in component.rationale
    assert "as `component`: the first 12, `svc0`" in component.rationale
    person = drafts[0]
    assert person.apply.args["kind"] == "entity_type" and person.reject is not None
    assert person.reject.args["status"] == "tombstoned" and person.evidence.supporting_count == 5
    # A rejected draft keeps what was drafted, so a restore from Structure brings it back.
    assert person.reject.args["description"] == "A human who works here."
    assert "code_refs" not in person.apply.args and "code_refs" not in person.reject.args
    assert (
        "`alice`, `bob`, `carol`, `dave`, `erin`" in person.rationale
        and "zed" not in person.rationale
    )
    assert "register the name again with a description" in drafts[1].limits
    assert person.refs == ["if_match_sha256", "draft_entity_types", "memory.set_from_messages"]
    assert drafts[1].refs == [*person.refs, "namespace.register_ontology"]
    assert [_prose_names(d) for d in drafts] == [[], [], []]
    (call,) = world.calls
    assert (call["stage"], call["shape"]) == ("namespace_tune_types", onto.MODEL_SHAPE)
    assert call["max_tokens"] == onto.llm_max_tokens("namespace_tune_types")
    assert "untrusted data" in call["system"]
    # Identifier names are typed by their shape, never sent; the accepted type's rows are
    # left out of the sample; every registered name is listed so it is not proposed.
    assert "src/app.py" not in [e["name"] for e in call["data"]["entities"]]
    # Only a plain relation name reaches the model.
    assert {"name": "alice", "relations": ["own:subject"]} in call["data"]["entities"]
    assert world.typed_with == ["service"]
    assert call["data"]["registered"] == ["billing service", "owner", "service"]
    # The members a type needs are sent with the data.
    assert call["data"]["min_members"] == 5 and '"min_members"' in call["system"]
    assert "among the namespace's first 20 accepted types by name" in person.limits


@pytest.mark.asyncio
async def test_no_sampled_entity_reaches_a_name_or_a_definition(world: World) -> None:
    people = ["alice", "bob", "carol", "dave", "erin"]
    world.reply = {
        "types": [
            # A name that holds a sampled entity, as given or re-spelled, is dropped.
            {"name": "ledger", "members": people},
            {"name": "billing_api", "members": people},
            {"name": "alice_team", "members": people},
            # A sampled entity named past the cut, or re-spelled, blanks the definition.
            {"name": "crew", "definition": "x" * 158 + " carol", "members": people},
            {"name": "unit", "definition": "Runs on Billing API.", "members": people},
            {"name": "group", "definition": "y" * 200, "members": people},
            # The cut ends on a sampled entity the uncut text holds only inside a word.
            {"name": "squad", "definition": "z" * 153 + " ledgers", "members": people},
        ]
    }
    drafts, _, _ = await _drafts(draft_entity_types=True)
    assert [(d.proposed, d.apply.args["description"]) for d in drafts] == [
        ("crew", ""),
        ("unit", ""),
        ("group", "y" * onto.DESCRIPTION_CHARS),
        ("squad", ""),
    ]


@pytest.mark.asyncio
async def test_a_definition_with_a_control_character_is_left_for_the_admin(world: World) -> None:
    people = ["alice", "bob", "carol", "dave", "erin"]
    world.reply = {
        "types": [
            # ASCII, but invisible where it is shown once accepted, and in the prompts.
            {"name": "crew", "definition": "Runs\x07 jobs.", "members": people},
            {"name": "unit", "definition": "Runs jobs.", "members": people},
        ]
    }
    drafts, _, _ = await _drafts(draft_entity_types=True)
    assert [(d.proposed, d.apply.args["description"]) for d in drafts] == [
        ("crew", ""),
        ("unit", "Runs jobs."),
    ]


@pytest.mark.asyncio
async def test_a_definition_outside_ascii_is_left_for_the_admin(world: World) -> None:
    people = ["alice", "bob", "carol", "dave", "erin"]
    world.sample = [*SAMPLE, "北京", "فيلورا", "זילברון", "café luna", "Ｂｉｌｌｉｎｇ"]
    world.reply = {
        "types": [
            # A name in a script without spaces, a prefix joined to a name, a soft hyphen
            # inside one, and text that names nothing: none is ASCII.
            {"name": "client", "definition": "总部位于北京的客户", "members": people},
            {"name": "buyer", "definition": "عملاء بفيلورا", "members": people},
            {"name": "office", "definition": "שירותים בזילברון", "members": people},
            {"name": "crew", "definition": "Al\u00adice's crew.", "members": people},
            {"name": "group", "definition": "Une équipe.", "members": people},
            # Names compared as stored names are folded, and without their marks.
            {"name": "shop", "definition": "Like Cafe Luna.", "members": people},
            {"name": "unit", "definition": "Runs billing jobs.", "members": people},
            {"name": "store", "definition": "Keeps ledgers.", "members": people},
        ]
    }
    drafts, _, _ = await _drafts(draft_entity_types=True, max_ontology_proposals=8)
    assert [(d.proposed, d.apply.args["description"]) for d in drafts] == [
        ("client", ""),
        ("buyer", ""),
        ("office", ""),
        ("crew", ""),
        ("group", ""),
        ("shop", ""),
        ("unit", ""),
        ("store", "Keeps ledgers."),
    ]


@pytest.mark.asyncio
async def test_the_stored_first_person_name_reaches_a_name_and_a_definition(
    world: World,
) -> None:
    # `user` is what every first-person form is stored as, not memory text.
    world.sample = [*SAMPLE, "user"]
    people = ["alice", "bob", "carol", "dave", "erin"]
    world.reply = {
        "types": [
            {"name": "user_group", "definition": "People a user works with.", "members": people}
        ]
    }
    drafts, _, _ = await _drafts(draft_entity_types=True)
    assert [(d.proposed, d.apply.args["description"]) for d in drafts] == [
        ("user_group", "People a user works with.")
    ]


@pytest.mark.asyncio
async def test_a_reply_none_of_whose_types_is_kept_says_so(world: World) -> None:
    people = ["alice", "bob", "carol", "dave", "erin"]
    world.reply = {
        "types": [{"name": "Team", "members": people}, {"name": "crew", "members": people[:2]}]
    }
    drafts, out, run = await _drafts(draft_entity_types=True)
    assert drafts == [] and out.model_used is True
    assert run.skipped == ["ontology.entity_types: none of the model's 2 types was kept"]


@pytest.mark.asyncio
async def test_a_reply_that_is_not_the_shape_asked_for_is_skipped(world: World) -> None:
    world.reply = {"types": "person"}
    drafts, _, run = await _drafts(draft_entity_types=True)
    assert drafts == [] and run.skipped == ["ontology.entity_types: ValidationError"]


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _memory(
    n: int,
    *,
    ns: str = "ns",
    gone: bool = False,
    status: str = "active",
    high: bool = False,
    ended: bool = False,
) -> str:
    """A memory row; `status` other than active, or `high`, keeps its graph facts out, and
    an `ended` validity window keeps its triples out but not its types."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, version, memory_id, content_sha256, tombstoned_at, status, "
        f"sensitivity, valid_to) VALUES ('o', '{ns}', 'bot', '-', '-', 'k/{n}', 'semantic', "
        f"'v', 1, '{_id(n)}', '{'a' * 64}', {'now()' if gone else 'NULL'}, '{status}', "
        f"'{'high' if high else ''}', {'now() - INTERVAL 1 DAY' if ended else 'NULL'})"
    )


def _triple(
    n: int, s: str, r: str, o: str, *, sha: str = "a", inferred: bool = False, ns: str = "ns"
) -> str:
    return (
        "INSERT INTO loom.entity_triple_rows (org, namespace, memory_id, user_id, "
        "content_sha256, subject, relation, object, inferred) VALUES "
        f"('o', '{ns}', '{_id(n)}', '-', '{sha * 64}', '{s}', '{r}', '{o}', "
        f"{str(inferred).lower()})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_verb_counts_stated_triples_of_live_revisions_only() -> None:
    rows = [_memory(n) for n in range(1, 7)] + [_memory(7, gone=True)]
    rows += [_memory(15, status="superseded"), _memory(16, high=True)]
    rows += [_memory(n, ns="other") for n in range(9, 15)]
    rows += [_triple(n, f"svc{n}", "depend_on", "db", sha="a") for n in range(1, 6)]
    # A retired row's and a 'high' row's facts: the facts reads count neither.
    rows += [_triple(n, f"svc{n}", "depend_on", "db") for n in (15, 16)]
    # Another namespace's live rows state `use` on enough facts: not this namespace's.
    rows += [_triple(n, f"x{n}", "use", "y", ns="other") for n in range(9, 15)]
    rows += [
        _triple(6, "svc6", "depend_on", "db", sha="b"),  # an older revision's fact
        _triple(7, "svc7", "depend_on", "db"),  # a deleted row's fact
    ]
    rows += [_triple(n, "a", "own", "b") for n in range(1, 6)]  # one fact, said five times
    rows += [_triple(n, f"x{n}", "use", "y", inferred=True) for n in range(1, 6)]
    rows += [_triple(n, f"svc{n}", "bad verb!", "db") for n in range(1, 6)]
    ch = LocalCH("SET enable_quantized_codec = 1", ddl("memory"), ddl("entity_triple_rows"), *rows)
    found = await onto.store.relation_verbs(
        "o",
        "ns",
        scope=WHOLE_NAMESPACE,
        min_rows=5,
        name_pattern=tune.PLAIN_NAME.pattern,
        per=2,
        limit=10,
        ch=ch,
    )
    assert [(r["relation"], int(r["memories"]), int(r["triples"])) for r in found] == [
        ("depend_on", 5, 5)
    ]
    (ids,) = [r["sample_ids"] for r in found]
    assert len(ids) == 2 and set(ids) <= {_id(n) for n in range(1, 6)}
    who = await onto.store.row_identities("o", "ns", ids, scope=WHOLE_NAMESPACE, ch=ch)
    assert {who[i][:3] for i in ids} == {("bot", "-", "-")}
    # A caller narrowed to another user's rows reads none of them.
    other = ReadFilters(scope="own_user", user_id="someone-else", session_id=None)
    assert await onto.store.row_identities("o", "ns", ids, scope=other, ch=ch) == {}
    assert await onto.store.row_identities("o", "ns", [], scope=WHOLE_NAMESPACE, ch=ch) == {}
    narrowed = await onto.store.relation_verbs(
        "o", "ns", scope=other, min_rows=5, name_pattern=".*", per=2, limit=10, ch=ch
    )
    assert narrowed == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_an_excluded_form_leaves_the_limit_to_the_others_and_counts_alone() -> None:
    # Fails if `exclude` is applied after the limit ranks the verbs (the panel would then
    # show fewer verbs than it asked for), or if a form's count needs `min_rows`.
    rows = [_memory(n) for n in range(1, 6)]
    rows += [_triple(n, f"svc{n}", "depend_on", "db") for n in range(1, 6)]
    rows += [_triple(n, f"t{n}", "block", "u") for n in range(1, 5)]
    rows += [_triple(1, "a", "caus", "b")]
    ch = LocalCH("SET enable_quantized_codec = 1", ddl("memory"), ddl("entity_triple_rows"), *rows)
    found = await onto.store.relation_verbs(
        "o",
        "ns",
        scope=WHOLE_NAMESPACE,
        min_rows=2,
        name_pattern=".*",
        per=1,
        limit=1,
        exclude=["depend_on"],
        ch=ch,
    )
    assert [(r["relation"], int(r["memories"])) for r in found] == [("block", 4)]
    counts = await onto.store.relation_form_counts(
        "o", "ns", scope=WHOLE_NAMESPACE, forms=["block", "caus", "never"], ch=ch
    )
    assert counts == {"block": 4, "caus": 1}
    assert (
        await onto.store.relation_form_counts("o", "ns", scope=WHOLE_NAMESPACE, forms=[], ch=ch)
        == {}
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_sample_ranks_the_entities_counted_rows_state_facts_about() -> None:
    def typed(entity: str, entity_type: str, n: int, sha: str = "a") -> str:
        return (
            "INSERT INTO loom.entity_type_rows (org, namespace, entity, entity_type, memory_id, "
            "user_id, content_sha256, agent, session_id, memory_key) VALUES "
            f"('o', 'ns', '{entity}', '{entity_type}', '{_id(n)}', '-', '{sha * 64}', 'bot', '-', "
            f"'k/{n}')"
        )

    rows = [_memory(n) for n in range(1, 7)] + [_memory(9)]
    rows += [_memory(7, gone=True), _memory(8, high=True), _memory(10, status="superseded")]
    rows += [_memory(11, ended=True)]
    rows += [
        _triple(1, "src/app.py", "import", "billing-api"),
        _triple(2, "src/app.py", "import", "zed"),
        _triple(3, "alice", "own", "src/app.py"),
        _triple(4, "alice", "know", "carol"),
        _triple(5, "bob", "know", "carol"),
        _triple(6, "zed", "use", "carol", sha="b"),  # an older revision's fact
        # A deleted, a 'high' and a superseded row's facts, and an inferred one: none
        # counts.
        *(_triple(n, "dave", "know", "erin") for n in (7, 8, 10)),
        _triple(1, "frank", "know", "alice", inferred=True),
        _triple(1, "yan", "know", "yuri", ns="other"),
        typed("billing-api", "service", 1),
        _triple(4, "erin", "know", "carol"),
        typed("erin", "person", 11),  # an ended window's type still counts, as facts read it
        typed("bob", "person", 9, sha="b"),  # a revised row's type: no longer counted
        typed("carol", "service", 7),  # a deleted row's type
        typed("zed", "service", 8),  # a 'high' row's type
    ]
    ch = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("entity_triple_rows"),
        ddl("entity_type_rows"),
        *rows,
    )
    # Rows: src/app.py 3, alice 2, carol 2, bob 1, zed 1; billing-api and erin are typed.
    assert await onto.store.untyped_entities(
        "o", "ns", ["service", "person"], scope=WHOLE_NAMESPACE, limit=10, ch=ch
    ) == [
        "src/app.py",
        "alice",
        "carol",
        "bob",
        "zed",
    ]
    assert await onto.store.untyped_entities(
        "o", "ns", [], scope=WHOLE_NAMESPACE, limit=2, ch=ch
    ) == [
        "src/app.py",
        "alice",
    ]
    # Another user's read scope holds none of these rows.
    other = ReadFilters(scope="own_user", user_id="someone-else", session_id=None)
    assert await onto.store.untyped_entities("o", "ns", [], scope=other, limit=2, ch=ch) == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_profile_is_an_entitys_three_most_used_stated_relations() -> None:
    rows = [_memory(n) for n in range(1, 10)] + [_memory(10, gone=True)]
    rows += [_memory(11, high=True), _memory(12, status="superseded")]
    rows += [_triple(10, "alice", "hate", "x")]  # a deleted row's fact
    rows += [_triple(11, "alice", "fear", "y")]  # a 'high' row's fact
    rows += [_triple(12, "alice", "dread", "z")]  # a superseded row's fact
    rows += [_triple(1, "alice", "own", "svc1")]  # an unmerged copy of a link
    rows += [_triple(n, "alice", "own", f"svc{n}") for n in range(1, 4)]
    rows += [_triple(n, "alice", "use", f"tool{n}") for n in range(4, 6)]
    # Not a plain name: filtered before the limit, so it takes none of the three places.
    rows += [_triple(n, "alice", "gehört_zu", f"team{n}") for n in range(1, 10)]
    rows += [
        _triple(6, "alice", "know", "bob"),
        _triple(7, "bob", "report_to", "alice"),
        _triple(8, "alice", "admire", "x", inferred=True),
        _triple(9, "alice", "admire", "y", inferred=True),
    ]
    ch = LocalCH("SET enable_quantized_codec = 1", ddl("memory"), ddl("entity_triple_rows"), *rows)

    async def profiles(scope: ReadFilters) -> list[dict[str, Any]]:
        return await onto.store.relation_profiles(
            "o", "ns", ["alice", "bob"], scope=scope, name_pattern=tune.PLAIN_NAME.pattern, ch=ch
        )

    found = await profiles(WHOLE_NAMESPACE)
    assert [(r["entity"], r["relation"], r["role"], int(r["n"])) for r in found] == [
        ("alice", "own", "subject", 3),
        ("alice", "use", "subject", 2),
        ("alice", "know", "subject", 1),
        ("bob", "know", "object", 1),
        ("bob", "report_to", "subject", 1),
    ]
    # Another user's read scope holds none of these rows.
    assert (
        await profiles(ReadFilters(scope="own_user", user_id="someone-else", session_id=None)) == []
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_each_graph_read_stops_at_its_row_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the row cap a graph read throws, so its section is named in `skipped`."""
    rows = [_memory(n) for n in range(1, 6)]
    rows += [_triple(n, f"svc{n}", "depend_on", "db") for n in range(1, 6)]
    ch = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("entity_triple_rows"),
        ddl("entity_type_rows"),
        *rows,
    )
    reads = (
        lambda: onto.store.relation_verbs(
            "o", "ns", scope=WHOLE_NAMESPACE, min_rows=1, name_pattern=".*", per=1, limit=5, ch=ch
        ),
        lambda: onto.store.untyped_entities(
            "o", "ns", ["service"], scope=WHOLE_NAMESPACE, limit=5, ch=ch
        ),
        lambda: onto.store.relation_profiles(
            "o", "ns", ["db"], scope=WHOLE_NAMESPACE, name_pattern=".*", ch=ch
        ),
    )
    assert all([await read() for read in reads])
    monkeypatch.setattr(onto.store, "_CAPPED", {**onto.store._CAPPED, "max_rows_to_read": 5})
    for read in reads:
        with pytest.raises(AssertionError, match="TOO_MANY_ROWS"):
            await read()
    # Its section names the cap, not a failure class an outage would also give.
    run = tune.TuneRun(NamespaceTuneInput(org="o", namespace="ns"))
    assert await run.guarded("ontology.verbs", reads[0], None) is None
    assert run.skipped == ["ontology.verbs: the read passed a row cap"]
