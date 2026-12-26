"""Extraction offers an input at most 20 entity types and 20 verbs: every one in name order
while all fit, so every input of a namespace gets the same system prompt; past the cap,
those the input names first, by name or alias, then the parent types of those, then the
rest by name, in a block that ends the user prompt."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterable
from typing import Any

import pytest

from server.identity.app.vocabulary import extraction_offer
from server.identity.domain import ontology_layers as layers
from server.identity.domain import ontology_offer
from server.identity.domain.ontology_offer import NO_OFFER, Offer, OfferedType, offer
from server.memory.app import pipeline
from server.memory.app.extract.prompts import (
    ENTITY_TYPES_HEADER,
    _build_extraction_user_prompt,
    entity_types_block,
    offer_blocks,
    offered_type_line,
)
from server.memory.app.extract.sweep import _coverage_sweep
from server.memory.app.pipeline_state import WorkflowState
from server.memory.domain.topic_segment import Segment
from tests.unit.ch_fake import RecordingCH
from tests.unit.llm_fake import ScriptedLLM
from tests.unit.test_coverage_sweep import FIRST, MSGS, _Client
from tests.unit.test_ontology_layers import _row

_FIXED_LINE = "The entity types and verbs for this input are listed with it."


def _type(name: str, **fields: Any) -> dict[str, Any]:
    return _row(name, "accepted", kind="entity_type", **fields)


def _snap(*rows: dict[str, Any]) -> layers.OntologySnapshot:
    return layers.derive(layers.build_base(), rows)


def _types(n: int, **fields_by_name: dict[str, Any]) -> list[dict[str, Any]]:
    """`n` accepted types `type_00` onwards, with `fields_by_name` on the ones named."""
    return [_type(f"type_{i:02}", **fields_by_name.get(f"type_{i:02}", {})) for i in range(n)]


def _names(types: tuple[OfferedType, ...]) -> list[str]:
    return [t.name for t in types]


def test_while_everything_fits_every_input_is_offered_everything_in_name_order() -> None:
    snap = _snap(
        _type("team"),
        _type("service", description="A deployed service.", aliases=["svc"]),
        _row("owns", "accepted"),
        _row("depends_on", "accepted"),
    )
    got = offer(snap, "The team owns the svc.")
    assert got == Offer(
        types=(
            OfferedType("service", "A deployed service.", ("svc",), ""),
            OfferedType("team", "", (), ""),
        ),
        verbs=("depends_on", "owns"),
        per_input=False,
    )
    # Another input, or none, gets the same offer, so the system prompt stays the same.
    assert offer(snap, "Nothing named here.") == offer(snap, "") == got
    system, user = offer_blocks(got)
    assert system == entity_types_block(got.types, got.verbs) and user == ""


def test_a_namespace_without_a_type_is_offered_nothing() -> None:
    assert offer(_snap(), "anything") == NO_OFFER
    assert offer(_snap(_row("owns", "accepted")), "the team owns it") == NO_OFFER
    assert offer_blocks(NO_OFFER) == ("", "")


def test_past_the_cap_the_named_types_come_first_then_their_parent_types_then_the_rest() -> None:
    snap = _snap(
        *_types(
            25,
            type_23={"parent_type": "type_05"},
            type_05={"parent_type": "type_02"},
            type_21={"aliases": ["ledger"]},
        )
    )
    got = offer(snap, "The ledger feeds type_23, and type_23 runs on type_24.")
    # In the order the text names them, the alias of type_21 first; each once.
    first = ["type_21", "type_23", "type_24", "type_05", "type_02"]
    rest = [f"type_{i:02}" for i in range(25) if f"type_{i:02}" not in first]
    assert _names(got.types) == first + rest[:15]
    assert got.per_input and got.verbs == ()


def test_a_parent_type_the_input_names_keeps_its_place() -> None:
    snap = _snap(*_types(25, type_23={"parent_type": "type_05"}))
    got = offer(snap, "type_05 and type_23")
    assert _names(got.types)[:3] == ["type_05", "type_23", "type_00"]


def test_past_the_cap_an_input_naming_nothing_is_offered_the_first_by_name() -> None:
    got = offer(_snap(*_types(25)), "Nothing named here.")
    assert _names(got.types) == [f"type_{i:02}" for i in range(20)] and got.per_input


def test_past_the_cap_the_named_verbs_come_first_by_name_or_alias() -> None:
    verbs = [_row(f"verb_{i:02}", "accepted") for i in range(24)]
    verbs.append(_row("owned_by", "accepted", aliases=["belongs to"]))
    snap = _snap(_type("service"), *verbs)
    got = offer(snap, "The repo belongs to the team, and verb_17 holds.")
    assert got.verbs == ("owned_by", "verb_17", *(f"verb_{i:02}" for i in range(19) if i != 17))
    # The types all fit, but the offer is the input's own: it ends the user prompt.
    assert _names(got.types) == ["service"] and got.per_input


def test_a_verb_whose_words_start_with_a_types_name_hides_no_type() -> None:
    snap = _snap(*_types(24), _type("customer"), _row("customer_of", "accepted"))
    got = offer(snap, "Acme became a customer of Globex.")
    assert _names(got.types)[0] == "customer" and got.verbs == ("customer_of",)


def test_every_alias_matches_and_the_first_three_are_shown() -> None:
    aliases = ["pay", "billing", "checkout", "till"]
    snap = _snap(*_types(25, type_24={"aliases": aliases, "description": "Takes  money."}))
    got = offer(snap, "The till is down.")
    assert got.types[0] == OfferedType(
        "type_24", "Takes  money.", ("pay", "billing", "checkout"), ""
    )
    assert offered_type_line(got.types[0]) == (
        "  - type_24 (also: pay, billing, checkout): Takes money."
    )


@pytest.mark.parametrize(
    ("offered", "line"),
    [
        (OfferedType("svc", "", (), ""), "  - svc"),
        (OfferedType("svc", "Runs.", (), ""), "  - svc: Runs."),
        (OfferedType("api", "", (), "svc"), "  - api (a kind of svc)"),
        (
            OfferedType("api", "An\nAPI.", ("rest",), "svc"),
            "  - api (a kind of svc; also: rest): An API.",
        ),
    ],
)
def test_an_offered_types_line_names_its_parent_type_and_aliases(
    offered: OfferedType, line: str
) -> None:
    assert offered_type_line(offered) == line


def test_the_input_is_read_up_to_the_match_limit() -> None:
    snap = _snap(*_types(25))
    got = offer(snap, "x " * 10_000 + "type_24")
    assert _names(got.types)[0] == "type_00"


def test_each_text_of_an_input_is_read_on_its_own_in_order() -> None:
    snap = _snap(*_types(25), _row("verb_a", "accepted"), _row("verb_b", "accepted"))
    # 20 texts of 2000 characters pass the match limit together; only the last names a term
    batch = ["x " * 1_000] * 19 + ["x " * 990 + "type_24 verb_b"]
    got = offer(snap, *batch)
    assert _names(got.types)[0] == "type_24" and got.verbs == ("verb_b", "verb_a")
    # the names keep text order, and a name two texts give is offered once
    got = offer(snap, "type_23 verb_b", "type_22 type_23 verb_b")
    assert _names(got.types)[:3] == ["type_23", "type_22", "type_00"]
    assert len(set(got.types)) == len(got.types) == 20
    assert got.verbs == ("verb_b", "verb_a")
    # a name never spans two texts
    aliased = _snap(*_types(25, type_24={"aliases": ["billing account"]}))
    assert _names(offer(aliased, "the billing account").types)[0] == "type_24"
    assert _names(offer(aliased, "the billing", "account").types)[0] == "type_00"


@pytest.mark.asyncio
async def test_an_offer_reads_a_long_text_or_a_large_vocabulary_in_a_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    threaded: list[tuple[str, ...]] = []

    async def to_thread(fn: Any, snap: layers.OntologySnapshot, *texts: str, **kw: Any) -> Any:
        threaded.append(texts)
        return fn(snap, *texts, **kw)

    monkeypatch.setattr(asyncio, "to_thread", to_thread)
    fits, past = _snap(*_types(3)), _snap(*_types(25))
    long = "x " * 1_000 + "type_24"
    # An offer that fits reads no text; a short one is matched on the loop.
    assert await extraction_offer(fits, long) == offer(fits, long)
    assert await extraction_offer(past, "type_24") == offer(past, "type_24")
    assert threaded == []
    assert await extraction_offer(past, long) == offer(past, long)
    # Texts as long together as one long text are read in a thread too.
    halves = ("x " * 600, "x " * 600 + "type_24")
    assert await extraction_offer(past, *halves) == offer(past, *halves)
    # A large vocabulary's first offer builds its matchers.
    await extraction_offer(_snap(*_types(501)), "type_24")
    assert threaded == [(long,), halves, ("type_24",)]
    # A types-only offer counts no verb toward the vocabulary it matches.
    verbs = [_row(f"verb_{i:03}", "accepted") for i in range(600)]
    wide = _snap(*_types(25), *verbs)
    assert await extraction_offer(wide, "type_24", verbs=False) == offer(
        wide, "type_24", verbs=False
    )
    assert threaded == [(long,), halves, ("type_24",)]
    await extraction_offer(wide, "type_24")
    assert threaded[-1] == ("type_24",) and len(threaded) == 4


def test_a_types_only_offer_matches_no_verb_and_counts_none_toward_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[tuple[str, ...]] = []
    build = ontology_offer._matcher

    def recorded(names: Iterable[str], aliases: Any) -> Any:
        built.append(tuple(names))
        return build(built[-1], aliases)

    monkeypatch.setattr(ontology_offer, "_matcher", recorded)
    verbs = [_row(f"verb_{i:02}", "accepted") for i in range(25)]
    past = _snap(*_types(25), *verbs)
    got = offer(past, "verb_03 links type_24", verbs=False)
    assert _names(got.types)[0] == "type_24" and got.verbs == () and got.per_input
    # Only the type names were folded into a matcher: no verb matcher was built.
    assert built == [tuple(f"type_{i:02}" for i in range(25))]
    # The types fit: the offer is every type in name order, the same for every input.
    fits = _snap(*_types(3), *verbs)
    assert offer(fits, "verb_03", verbs=False) == Offer(fits.offerable.types, ())


def test_concurrent_offers_of_one_snapshot_build_each_matcher_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when offers run in threads at once on a fresh snapshot each fold every
    spelling into the same matcher."""
    import threading
    import time

    builds: list[str] = []
    built = ontology_offer._matcher

    def slow(names: Any, aliases: Any) -> Any:
        builds.append("built")
        time.sleep(0.05)
        return built(names, aliases)

    monkeypatch.setattr(ontology_offer, "_matcher", slow)
    able = _snap(*_types(25)).offerable
    threads = [threading.Thread(target=lambda: able.type_matcher) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert builds == ["built"]


def test_a_built_type_matcher_is_read_while_another_thread_builds_the_verb_matcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the build of one matcher holds up a read of the other: a types-only offer
    inline on the event loop would block it while a pipeline offer's thread builds the verb
    matcher."""
    import threading

    able = _snap(*_types(25), _row("owns", "accepted")).offerable
    types = able.type_matcher
    building, release = threading.Event(), threading.Event()
    built = ontology_offer._matcher

    def held(names: Any, aliases: Any) -> Any:
        building.set()
        release.wait(5)
        return built(names, aliases)

    monkeypatch.setattr(ontology_offer, "_matcher", held)
    builder = threading.Thread(target=lambda: able.verb_matcher)
    builder.start()
    read: list[Any] = []
    try:
        assert building.wait(5)
        reader = threading.Thread(target=lambda: read.append(able.type_matcher))
        reader.start()
        reader.join(1)
        assert read == [types]
    finally:
        release.set()
        builder.join()


def test_past_the_cap_the_block_ends_the_user_prompt_and_the_system_prompt_is_shared() -> None:
    snap = _snap(*_types(25))
    one, other = offer(snap, "type_24"), offer(snap, "type_23")
    (system, block), (system_other, block_other) = offer_blocks(one), offer_blocks(other)
    assert system == system_other and _FIXED_LINE in system and ENTITY_TYPES_HEADER in system
    assert "type_" not in system
    assert block == entity_types_block(one.types, one.verbs) and block != block_other
    messages: list[dict[str, object]] = [{"role": "user", "content": "type_24"}]
    user = _build_extraction_user_prompt(messages, None, None, None, types_input=block)
    assert user == _build_extraction_user_prompt(messages, None, None, None) + block


@pytest.mark.asyncio
async def test_the_sweep_ends_each_user_prompt_with_the_inputs_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client(["{}"])
    monkeypatch.setattr("server.memory.app.extract.sweep.get_llm_client", lambda: client)
    await _coverage_sweep(
        MSGS,
        FIRST,
        base_prompt="SYS",
        operator_policy="",
        types_block="",
        types_input="\nTHE BLOCK\n",
        observation_date=None,
        last_messages=None,
        max_tokens=512,
        min_chars=40,
        max_turns=60,
    )
    assert client.calls[0]["user"].endswith("\nTHE BLOCK\n")


def _offers(monkeypatch: pytest.MonkeyPatch, snap: layers.OntologySnapshot) -> None:
    from server.identity.app import namespace_ontology

    async def load_snapshot(org: str, namespace: str) -> layers.OntologySnapshot:
        return snap

    monkeypatch.setattr(namespace_ontology, "load_snapshot", load_snapshot)


def _ingest(monkeypatch: pytest.MonkeyPatch, *contents: str) -> tuple[ScriptedLLM, WorkflowState]:
    """An ingest of one user message per `contents`, its model calls answered with no fact."""
    RecordingCH(strict=False).install(monkeypatch)
    llm = ScriptedLLM([json.dumps({"facts": []})], repeat_last=True)
    monkeypatch.setattr("server.memory.app.extract.extract._extractor_client", lambda **_: llm)
    state = WorkflowState(
        org="o",
        namespace="n",
        agent="a",
        user_id="u",
        messages=[{"role": "user", "content": c} for c in contents],
        coverage_sweep=False,
        llm_cache=False,
    )
    return llm, state


@pytest.mark.asyncio
async def test_each_segment_of_an_ingest_is_offered_the_types_its_messages_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snap = _snap(*_types(25))
    _offers(monkeypatch, snap)
    llm, state = _ingest(monkeypatch, "type_22 is down.", "type_09 is up.")

    async def two(state: WorkflowState) -> list[Segment]:
        return [Segment(idx=0, start=0, end=1, turns=1), Segment(idx=1, start=1, end=2, turns=1)]

    monkeypatch.setattr(pipeline, "_plan_segments", two)
    await pipeline._step_llm_extract(state, {})
    firsts = []
    for call in llm.calls:
        # the second segment's prior turns hold the first's message: its own come after
        own = call.user.split("current_messages")[1].split("\n")[1]
        got = offer(snap, own)
        assert call.user.endswith(entity_types_block(got.types, got.verbs))
        firsts.append(got.types[0].name)
    assert sorted(firsts) == ["type_09", "type_22"]


@pytest.mark.asyncio
async def test_past_the_cap_an_ingests_model_call_gets_the_block_after_the_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snap = _snap(*_types(25))
    _offers(monkeypatch, snap)
    llm, state = _ingest(monkeypatch, "type_24 is down.")
    await pipeline._step_llm_extract(state, {})
    call = llm.calls[0]
    assert _FIXED_LINE in call.system and "  - type_" not in call.system
    got = offer(snap, "type_24 is down.")
    assert call.user.endswith(entity_types_block(got.types, got.verbs))
    assert "  - type_24\n" in call.user
