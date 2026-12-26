"""Builds that run different profile kinds serve side by side: neither undoes what the
other wrote. A defect these fail on: a derive with fewer contributors that tombstones the
rows of the ones it lacks (links or facet values), or rewrites records it cannot bring
current; an apply that drops the rows or profile keys of kinds it does not run, moves
the facet rules it reads past a later build's or takes a later build's rule id; a
profile key this build does not know stored half; and a body of one key that clears
another."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError
from pydantic import create_model

from server.core.errors import ValidationError
from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
from server.knowledge.app import item_links_write, source_profile
from server.knowledge.app.item_links_write import on_wave
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.store import source_rules
from server.operations.base import Operation
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import arg_check
from tests.unit.source_profile_world import AT, SOURCE, ProfileWorld
from tests.unit.source_profile_world import profile_world as profile_world  # the fixture
from tests.unit.test_item_links_write import NS, Store, doc, stored
from tests.unit.test_item_links_write import links as links  # the fixture

CHANGE = "https://code.example.com/acme/app/changes/9"
FIXED_BY = {"id": "fixed_by", "field": "fixed_by", "relation": "fixed_by"}
OWN = {"id": "own", "rule": "fixed_by"}


async def test_n_minus_1_derive_over_n_rows_writes_zero_rows(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = SourceProfile.model_validate({"links": [FIXED_BY]})
    links.registered[(NS, "docs")] = SOURCE.source_id
    links.profiles = [
        {"namespace": NS, "source_name": "docs", "source_id": SOURCE.source_id}
        | {"kind": k, "rule_id": i, "value": json.dumps(v)}
        for k, i, v in profiles.encode(p, 1, extra={})
    ]
    row = doc("https://tracker.example.com/acme/41", content=f"see {CHANGE}/x")
    row = row.model_copy(update={"metadata": json.dumps({"fixed_by": CHANGE})})
    await on_wave([stored(row)])
    assert {k[0] for k in links.live(row.source_uri)} == {"field:fixed_by", "stated:text"}
    registered = item_links_write._CONTRIBUTORS
    mark = links.mark()
    monkeypatch.setattr(item_links_write, "_CONTRIBUTORS", ())
    assert item_links_write.owned_classes() == () and item_links_write.derive_classes() == ()
    await on_wave([stored(row)])
    assert links.since(mark) == []
    monkeypatch.setattr(item_links_write, "_CONTRIBUTORS", registered)
    await on_wave([stored(row)])
    assert links.since(mark) == []


async def test_a_derive_without_the_facets_contributor_writes_no_facet_row(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    team = {
        "id": "team",
        "field": "team",
        "type": "keyword",
        "rule": {"kind": "field", "path": "t"},
    }
    p = SourceProfile.model_validate({"links": [FIXED_BY], "facets": [team]})
    links.registered[(NS, "docs")] = SOURCE.source_id
    links.profiles = [
        {"namespace": NS, "source_name": "docs", "source_id": SOURCE.source_id}
        | {"kind": k, "rule_id": i, "value": json.dumps(v)}
        for k, i, v in profiles.encode(p, 1, extra={})
    ]
    row = doc("https://tracker.example.com/acme/41", content=f"see {CHANGE}/x")
    row = row.model_copy(update={"metadata": json.dumps({"fixed_by": CHANGE, "t": "Billing"})})
    await on_wave([stored(row)])
    assert links.live_facet_values(row.source_uri) == {"team": ["Billing"]}
    without = tuple(c for c in item_links_write._CONTRIBUTORS if c.digest_class != "facets")
    monkeypatch.setattr(item_links_write, "_CONTRIBUTORS", without)
    assert not item_links_write.owns_facets()
    mark = links.mark()
    await on_wave([stored(row)])  # an item this build derived: nothing behind
    assert links.since(mark) == []
    edited = row.model_copy(update={"revision": 2, "content": f"see {CHANGE}/y"})
    await on_wave([stored(edited)])  # a new revision is derived again, its facets left
    assert "facets" not in links.since(mark)
    assert links.live_facet_values(row.source_uri) == {"team": ["Billing"]}


async def test_apply_keeps_rows_of_kinds_it_does_not_run(profile_world: ProfileWorld) -> None:
    profile_world.store(
        SourceProfile.model_validate({"links": [FIXED_BY]}), 1, {"later": [{"field": "x"}]}
    )
    later = source_rules.profile_row(
        SOURCE, "later", "p_later_a", {"id": "a"}, created_by="x", created_at=AT, version=1
    )
    profile_world.rows.append(later)
    answer = await source_profile.apply(
        SOURCE, SourceProfile.model_validate({"person_edges": True})
    )
    assert answer.changed and answer.profile_version == 2
    values = profile_world.values()
    assert values["p_profile"]["later"] == [{"field": "x"}]
    assert values["p_profile"]["person_edges"] is True and values["p_profile"]["links"] == [
        FIXED_BY
        | {
            "to": "address",
            "template": "{value}",
            "entity_kind": None,
            "reverse": False,
            "attributes": {},
        }
    ]
    assert values["p_later_a"] == {"id": "a"}


async def test_an_apply_numbers_its_facet_rules_around_a_later_builds(
    profile_world: ProfileWorld,
) -> None:
    """A later build stored three rules of one field, the middle one of a kind this build
    does not read. Fails when an apply numbers the two it reads from 0: the later build
    would read the last before the middle one, and the field's fall-through would change
    after an apply that never touched them."""
    first, last, added = (
        {"id": i, "field": "team", "type": "keyword", "rule": {"kind": "field", "path": i}}
        for i in ("first", "last", "added")
    )
    middle = {"id": "middle", "field": "team", "type": "keyword", "rule": {"kind": "later"}}
    profile_world.store(SourceProfile.model_validate({"facets": [first, last]}), 1)
    for r in profile_world.rows:
        if r["rule_id"] == "p_facet_last":
            r["value"] = json.dumps({**last, "position": 2})
    profile_world.rows.append(
        source_rules.profile_row(
            SOURCE,
            "facet",
            "p_facet_middle",
            {**middle, "position": 1},
            created_by="x",
            created_at=AT,
            version=1,
        )
    )

    def read_order() -> list[str]:
        values = profile_world.values()
        facets = [v for k, v in values.items() if k.startswith("p_facet_")]
        return [v["id"] for v in sorted(facets, key=lambda v: v["position"])]

    assert read_order() == ["first", "middle", "last"]
    await source_profile.apply(SOURCE, SourceProfile.model_validate({"person_edges": True}))
    assert read_order() == ["first", "middle", "last"]
    assert profile_world.values()["p_facet_middle"] == {**middle, "position": 1}
    await source_profile.apply(
        SOURCE, SourceProfile.model_validate({"facets": [first, last, added]})
    )
    assert read_order() == ["first", "middle", "last", "added"]


async def test_an_apply_keeps_a_later_builds_rule_between_the_rules_around_it(
    profile_world: ProfileWorld,
) -> None:
    """A later build stored three rules of one field, the middle one of a kind this build
    does not read. Fails when an apply that removes the rule before it, or puts a new
    rule first, numbers the rules it reads from the first free position: the later
    build would read the last before the middle one, and the field's fall-through would
    change though nothing moved them."""
    first, last, zero = (
        {"id": i, "field": "team", "type": "keyword", "rule": {"kind": "field", "path": i}}
        for i in ("first", "last", "zero")
    )
    middle = {"id": "middle", "field": "team", "type": "keyword", "rule": {"kind": "later"}}

    def stored(*rules: dict[str, Any]) -> None:
        profile_world.rows.clear()
        profile_world.store(SourceProfile.model_validate({"facets": list(rules)}), 1)
        for r in profile_world.rows:  # the later build numbered all three
            if r["rule_id"] == "p_facet_last":
                r["value"] = json.dumps({**last, "position": 2})
        profile_world.rows.append(
            source_rules.profile_row(
                SOURCE,
                "facet",
                "p_facet_middle",
                {**middle, "position": 1},
                created_by="x",
                created_at=AT,
                version=1,
            )
        )

    def read_order() -> list[str]:
        facets = [v for k, v in profile_world.values().items() if k.startswith("p_facet_")]
        return [v["id"] for v in sorted(facets, key=lambda v: v["position"])]

    stored(first, last)
    await source_profile.apply(SOURCE, SourceProfile.model_validate({"facets": [last]}))
    assert read_order() == ["middle", "last"]
    assert profile_world.values()["p_facet_middle"] == {**middle, "position": 1}
    stored(first, last)
    await source_profile.apply(SOURCE, SourceProfile.model_validate({"facets": [first]}))
    assert read_order() == ["first", "middle"]
    stored(first, last)  # a rule put first takes the middle one's position, which moves
    await source_profile.apply(
        SOURCE, SourceProfile.model_validate({"facets": [zero, first, last]})
    )
    assert read_order() == ["zero", "first", "middle", "last"]
    assert profile_world.values()["p_facet_middle"] == {**middle, "position": 2}


@pytest.mark.parametrize(
    ("stored", "now", "read"),
    [
        # a change that moves nothing keeps every position; a removed rule frees its own
        ("a X b", "a b", "a@0 X@1 b@2"),
        ("a X b", "b", "X@1 b@2"),
        ("a X b", "a", "a@0 X@1"),
        # a stored rule put after one that follows a later build's rule follows it too
        ("a X b", "b a", "X@1 b@2 a@3"),
        ("X a Y b", "b a", "X@0 Y@2 b@3 a@4"),
        # a new rule follows as many of them as the next stored rule, or all of them
        ("a X b", "a n b", "a@0 X@1 n@2 b@3"),
        ("X a", "n a", "X@0 n@1 a@2"),
        ("X a Y", "a n", "X@0 a@1 Y@2 n@3"),
        # a later build's rule moves only when a rule before it takes its position
        ("a X b", "n a b", "n@0 a@1 X@2 b@3"),
        ("a X _ Y", "n a", "n@0 a@1 X@2 Y@3"),
        ("a X Y", "n m a", "n@0 m@1 a@2 X@3 Y@4"),
    ],
)
def test_an_encode_keeps_a_later_builds_rules_among_the_rules_it_reads(
    stored: str, now: str, read: str
) -> None:
    """`stored` lists the stored facet rules by position, `_` for a free one: lower case
    the rules this build reads, upper case a later build's it does not. Fails when an
    encode of the rules `now` over them moves a later build's rule among the rules read,
    renumbers one no rule before it displaced, or writes the row of one that keeps its
    position."""

    def rule(rule_id: str) -> dict[str, Any]:
        path = {"kind": "field", "path": rule_id}
        return {"id": rule_id, "field": "team", "type": "keyword", "rule": path}

    at = {rule_id: n for n, rule_id in enumerate(stored.split()) if rule_id != "_"}
    unread = {
        profiles.facet_row_id(i): {**rule(i), "rule": {"kind": "later"}, "position": n}
        for i, n in at.items()
        if i.isupper()
    }
    known = {i: n for i, n in at.items() if i.islower()}
    p = SourceProfile.model_validate({"facets": [rule(i) for i in now.split()]})
    kept = profiles.StoredProfile(SourceProfile(), 1, unread_facets=unread, facet_positions=known)
    rows = {
        v["id"]: v["position"]
        for kind, _, v in profiles.encode(p, 2, extra={}, stored=kept)
        if kind == profiles.FACET_KIND
    }
    assert all(rows[i] != at[i] for i in rows if i.isupper())
    positions = {i: n for i, n in at.items() if i.isupper()} | rows
    assert " ".join(f"{i}@{n}" for i, n in sorted(positions.items(), key=lambda r: r[1])) == read


async def test_an_apply_or_a_preview_refuses_a_later_builds_rule_id_and_counts_its_rules(
    profile_world: ProfileWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later build stored a rule of a kind this build does not read. Fails when a change
    takes its id, so the apply writes this build's rule into its row or two rows of one
    id, or holds more rules beside it than the setting allows, which the later build
    then refuses to read."""
    team = {
        "id": "team",
        "field": "team",
        "type": "keyword",
        "rule": {"kind": "field", "path": "t"},
    }
    later = {"id": "later", "field": "later", "type": "keyword", "rule": {"kind": "later"}}
    profile_world.store(SourceProfile.model_validate({"facets": [team]}), 1)
    profile_world.rows.append(
        source_rules.profile_row(
            SOURCE,
            "facet",
            "p_facet_later",
            {**later, "position": 1},
            created_by="x",
            created_at=AT,
            version=1,
        )
    )
    taken = SourceProfile.model_validate({"facets": [{**team, "id": "later"}, team]})
    for call in (source_profile.apply, source_profile.preview):
        with pytest.raises(ValidationError) as e:
            await call(SOURCE, taken)
        refused = (e.value.extra["reason"], e.value.extra["field"])
        assert refused == ("facet_id_unread", "profile.facets[0].id"), call
    monkeypatch.setattr(settings, "knowledge_facet_rules_per_source_max", 2)
    more = SourceProfile.model_validate({"facets": [team, {**team, "id": "more"}]})
    for call in (source_profile.apply, source_profile.preview):
        with pytest.raises(ValidationError) as e:
            await call(SOURCE, more)
        assert (e.value.extra["reason"], e.value.extra["limit"]) == ("facet_rules_max", 2), call
    assert profile_world.inserts == []
    assert profile_world.values()["p_facet_later"] == {**later, "position": 1}


def test_unknown_profile_field_is_refused_with_nothing_written() -> None:
    with pytest.raises(PydanticValidationError) as e:
        KnowledgeSourceUpdateInput.model_validate(
            {"org": "acme", "namespace": NS, "name": "tickets", "profile": {"later": []}}
        )
    (error,) = e.value.errors()
    assert (error["type"], error["loc"]) == ("extra_forbidden", ("profile", "later"))


def _older(name: str, *dropped: str) -> Operation:
    """The op `name` as a build whose input model predates the fields `dropped` reads it."""
    op = OPERATIONS_BY_NAME[name]
    model = op.input_model
    fields: Any = {f: (i.annotation, i) for f, i in model.model_fields.items() if f not in dropped}
    older = create_model(f"Older{model.__name__}", __config__=model.model_config, **fields)
    return replace(op, input_model=older)


def test_a_build_before_profiles_writes_nothing_a_profile_call_asks() -> None:
    """A dry run is refused before any handler; an apply reaches the update handler as a
    call that names no change, which it refuses; an add stores the source and names
    `profile` as not applied."""
    update = _older("knowledge.source.update", "profile", "dry_run")
    add = _older("knowledge.source.add", "profile")
    body = {"org": "acme", "namespace": NS, "name": "tickets", "profile": {"links": [FIXED_BY]}}
    dry = arg_check.refusal(update, arg_check.ignored_block(update, {**body, "dry_run": True}))
    assert dry is not None and dry["code"] == "UNKNOWN_ARGUMENT"
    assert dry["ignored_args"] == ["dry_run", "profile"]
    applied = arg_check.ignored_block(update, body)
    assert applied == {"ignored_args": ["profile"]} and arg_check.refusal(update, applied) is None
    added = arg_check.ignored_block(add, {**body, "kind": "gdrive"})
    assert added == {"ignored_args": ["profile"]} and arg_check.refusal(add, added) is None


async def test_links_only_body_keeps_trust(profile_world: ProfileWorld) -> None:
    profile_world.store(SourceProfile.model_validate({"links": [FIXED_BY], "trust": [OWN]}), 1)
    rule = {**FIXED_BY, "id": "fixes", "relation": "fixes", "reverse": True}
    sent: dict[str, Any] = {"links": [rule]}
    await source_profile.apply(SOURCE, SourceProfile.model_validate(sent))
    values = profile_world.values()
    assert [r["id"] for r in values["p_profile"]["links"]] == ["fixes"]
    assert values["p_trust_own"] == {
        **OWN,
        "field": None,
        "container": None,
        "author": None,
        "position": 0,
    }
    (rows,) = profile_world.inserts
    assert sorted(r["rule_id"] for r in rows) == ["p_profile", "p_trust_own"]


TICKET = {
    "id": "ticket_refs",
    "pattern": r"\b(?P<project>[A-Z]{2,5})-(?P<number>[0-9]{1,6})\b",
    "address": {"template": "https://tracker.example.com/{project}/{number}", "context": "none"},
    "output": [{"type": "link", "relation": "references"}],
}
CONTAINER = {
    "pattern": r"^https://tracker\.example\.com/(?P<project>[A-Z]+)/(?P<number>[0-9]+)$",
    "prefix": "https://tracker.example.com/{project}/",
}


async def test_a_body_without_extractors_keeps_them_and_an_empty_list_clears_them(
    profile_world: ProfileWorld,
) -> None:
    """A body a build before extractors sends names only the keys it knows: the stored
    extractors and container rule stay. `extractors: []` removes every reference row and
    `container: null` the container rule."""
    profile_world.store(
        SourceProfile.model_validate(
            {"links": [FIXED_BY], "extractors": [TICKET], "container": CONTAINER}
        ),
        1,
    )
    await source_profile.apply(SOURCE, SourceProfile.model_validate({"links": [], "trust": []}))
    values = profile_world.values()
    assert values["p_reference_ticket_refs"]["position"] == 0
    assert values["p_profile"]["container"] == CONTAINER and values["p_profile"]["links"] == []
    await source_profile.apply(SOURCE, SourceProfile.model_validate({"extractors": []}))
    values = profile_world.values()
    assert "p_reference_ticket_refs" not in values
    assert values["p_profile"]["container"] == CONTAINER
    await source_profile.apply(SOURCE, SourceProfile.model_validate({"container": None}))
    assert profile_world.values()["p_profile"]["container"] is None
