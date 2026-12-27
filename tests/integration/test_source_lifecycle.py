# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""Archived sources and namespaces on the test's own ClickHouse, through the real HTTP
router and MCP endpoint in this process (`tests/integration/_archived.py`): a hit of an
archived source carries its date, the reason `source_archived` and only the replacements
its reader reaches, on the search, the card, the source list and the CLI's list alike; a
reader of another org sees none of them, and a reader whose grant is revoked stops seeing
the replacement on the next call; `include` keeps the rank of a search with the archive
cleared, and `exclude_archived` counts what it leaves out without changing `complete`;
`down_rank` names the factor it used and where it came from; `loom_search` serves the
option its schema hides; the next read after a grade change answers the new grade; an
archived namespace or collection labels every hit; a write of an archive field waits for
the fleet; and another collection's admin is answered as for a collection that does not
exist."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from server.core import instances
from tests.integration._archived import (  # noqa: F401 — fixture reuse
    ARCHIVED_ON,
    NEW,
    OLD,
    World,
    archived,
    mcp,
    post,
    served,
    token,
    update,
)
from tests.integration._eventually import acl_change_adopted_async
from tests.integration._resources import unique_org

# No owner: a server that requires a token takes its caller or a person of the org as
# one, and no case reads the owner.
OWNER = ""


async def _search(client: Any, bearer: str, world: World, **options: Any) -> dict[str, Any]:
    body = {"org": world.org, "namespace": world.a, "query": f"{world.word} runbook", **options}
    r = await post(client, bearer, "knowledge.search", body)
    assert r.status_code == 200, r.text[:500]
    return r.json()


def _lifecycle(answer: dict[str, Any]) -> list[dict[str, Any]]:
    """The answer's `applied` entries for `lifecycle`: a client that names no build of
    this release is also told what its per-item scope left out."""
    return [entry for entry in answer["applied"] if entry["field"] == "lifecycle"]


def _source(hit: dict[str, Any]) -> str:
    """The source whose sync wrote `hit`, which `_archived` names in its address."""
    return str(hit["source_uri"]).rsplit("/", 1)[-1]


def _by_source(answer: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {_source(hit): hit for hit in answer["results"]}


def _order(answer: dict[str, Any]) -> list[str]:
    return [_source(hit) for hit in answer["results"]]


async def test_an_archived_sources_hits_name_only_the_replacements_their_reader_reaches(
    served: Any, mint_test_token: Any
) -> None:
    world = await archived(served, mint_test_token, "lifecycle-label")
    reader = token(mint_test_token, world.org, [world.a], "viewer")
    both = token(mint_test_token, world.org, [world.a, world.b], "viewer")

    hits = _by_source(await _search(served, reader, world))
    old = hits[OLD]["use_guidance"]
    assert old["lifecycle"]["status"] == "archived"
    assert old["lifecycle"]["archived_on"] == ARCHIVED_ON
    assert old["lifecycle"]["preferred"] == [f"{world.a}/{NEW}"]
    assert "source_archived" in old["reasons"] and old["next_step"] == "recheck_source"
    new = hits[NEW]["use_guidance"]["lifecycle"]
    assert new["status"] == "current" and "archived_on" not in new and "preferred" not in new
    wide = _by_source(await _search(served, both, world))[OLD]["use_guidance"]["lifecycle"]
    assert wide["preferred"] == [f"{world.a}/{NEW}", f"{world.b}/handbook"]

    # The card and the source list name the same date and the same reached replacements.
    at_a = {"org": world.org, "namespace": world.a}
    for bearer, preferred in ((reader, [f"{world.a}/{NEW}"]), (both, wide["preferred"])):
        catalog = await post(served, bearer, "knowledge.catalog", at_a)
        assert catalog.status_code == 200, catalog.text[:300]
        cards = {c["name"]: c for c in catalog.json()["sources"]}
        assert cards[OLD]["lifecycle"]["preferred"] == preferred
        assert cards[OLD]["lifecycle"]["archived_on"] == ARCHIVED_ON
        listed = await post(served, bearer, "knowledge.source.list", at_a)
        assert listed.status_code == 200, listed.text[:300]
        entries = {s["name"]: s for s in listed.json()["sources"]}
        assert entries[OLD]["card"]["lifecycle"]["preferred"] == preferred
        assert entries[NEW]["card"]["lifecycle"] is None
        if bearer == reader:
            assert f"{world.b}/handbook" not in catalog.text + listed.text


async def test_a_reader_of_another_org_never_sees_the_replacements(
    served: Any, mint_test_token: Any
) -> None:
    """A token of another org, naming the same namespaces, is refused the org's search,
    card and list, and its own org holds no such source: no answer names a replacement."""
    world = await archived(served, mint_test_token, "lifecycle-other-org")
    elsewhere = unique_org("lifecycle-elsewhere")
    names = [f"{world.a}/{NEW}", f"{world.b}/handbook"]
    seen = ""
    for org in (world.org, elsewhere):
        stranger = token(mint_test_token, elsewhere, [world.a, world.b], "viewer")
        at_a = {"org": org, "namespace": world.a}
        query = {**at_a, "query": f"{world.word} runbook"}
        for op, body in (
            ("knowledge.search", query),
            ("search.query", query),
            ("knowledge.catalog", at_a),
            ("knowledge.source.list", at_a),
            ("knowledge.source.inspect", {**at_a, "name": OLD}),
        ):
            r = await post(served, stranger, op, body)
            assert r.status_code in (200, 403, 404), r.text[:300]
            if org == world.org:
                assert r.status_code == 403, f"{op}: {r.text[:300]}"
            seen += r.text
    assert not any(name in seen for name in names)
    assert ARCHIVED_ON not in seen


async def test_a_replacement_stops_showing_once_its_readers_grant_is_revoked(
    served: Any, mint_test_token: Any
) -> None:
    """A person who reads B through a grant alone sees B's replacement on the hit; once
    the grant is revoked, the next search leaves it out."""
    world = await archived(served, mint_test_token, "lifecycle-grant")
    boss = mint_test_token(
        org=world.org, namespaces=["*"], roles=["org_admin"], subject="boss@example.com"
    )
    at_b = {"org": world.org, "namespace": world.b}
    made = await post(served, boss, "namespace.register", {**at_b, "owner_email": OWNER})
    assert made.status_code == 200, made.text[:300]
    grant = {**at_b, "subject": "rita@example.com"}
    granted = await post(served, boss, "grants.create", {**grant, "role": "viewer"})
    assert granted.status_code == 200, granted.text[:300]
    await acl_change_adopted_async()
    rita = mint_test_token(
        org=world.org,
        namespaces=[world.a],
        roles=["viewer"],
        subject="rita@example.com",
        is_service_account=False,
    )

    def preferred(answer: dict[str, Any]) -> list[str]:
        return list(_by_source(answer)[OLD]["use_guidance"]["lifecycle"]["preferred"])

    assert preferred(await _search(served, rita, world)) == [
        f"{world.a}/{NEW}",
        f"{world.b}/handbook",
    ]
    revoked = await post(served, boss, "grants.revoke", grant)
    assert revoked.status_code == 200 and revoked.json()["revoked"], revoked.text[:300]
    await acl_change_adopted_async()
    assert preferred(await _search(served, rita, world)) == [f"{world.a}/{NEW}"]


async def test_the_next_read_answers_a_cards_new_grade(served: Any, mint_test_token: Any) -> None:
    """The archives a search reads carry every card's grade, read again on each call: a
    grade set between two calls is the second call's."""
    from server.identity.app.namespace_lifecycle import reach_of
    from server.knowledge.app import lifecycle

    world = await archived(served, mint_test_token, "lifecycle-authority")
    before = await lifecycle.lifecycles(world.org, [world.a], reach_of(world.org))
    assert before.authority(world.a, NEW) == "unrated"
    assert (world.a, NEW) not in before.sources  # not archived
    body = {"org": world.org, "namespace": world.a, "name": NEW, "authority": "primary"}
    admin = token(mint_test_token, world.org, [world.a], "admin")
    r = await post(served, admin, "knowledge.source.update", body)
    assert r.status_code == 200, r.text[:300]
    after = await lifecycle.lifecycles(world.org, [world.a], reach_of(world.org))
    assert after.authority(world.a, NEW) == "primary"


async def test_the_cli_list_the_card_and_a_hit_show_the_same_date(
    served: Any, mint_test_token: Any
) -> None:
    """`loom knowledge source list` prints its notes from the list's answer, so the line
    it prints, the catalogue card and a search hit name one date."""
    from server.cli.knowledge_source import _lifecycle_lines

    world = await archived(served, mint_test_token, "lifecycle-surfaces")
    reader = token(mint_test_token, world.org, [world.a], "viewer")
    at_a = {"org": world.org, "namespace": world.a}

    listed = await post(served, reader, "knowledge.source.list", at_a)
    assert _lifecycle_lines(listed.json()["sources"]) == [
        f"{OLD}: archived on {ARCHIVED_ON}; use {world.a}/{NEW}"
    ]
    catalog = await post(served, reader, "knowledge.catalog", at_a)
    [card] = [c for c in catalog.json()["sources"] if c["name"] == OLD]
    hit = _by_source(await _search(served, reader, world))[OLD]
    assert card["lifecycle"]["archived_on"] == ARCHIVED_ON
    assert hit["use_guidance"]["lifecycle"]["archived_on"] == ARCHIVED_ON


async def test_include_keeps_the_rank_and_exclude_archived_counts_what_it_leaves_out(
    served: Any, mint_test_token: Any
) -> None:
    world = await archived(served, mint_test_token, "lifecycle-exclude")
    reader = token(mint_test_token, world.org, [world.a], "viewer")

    kept = await _search(served, reader, world)
    left = await _search(served, reader, world, lifecycle="exclude_archived")

    assert set(_order(kept)) == {OLD, NEW} and _order(left) == [NEW]
    assert left["coverage"]["trimmed"]["archived"] == 1
    assert left["coverage"]["complete"] == kept["coverage"]["complete"]
    assert "archived" not in (kept["coverage"].get("trimmed") or {})

    # The default ranks as a search of the same pages with the archive cleared.
    await update(served, mint_test_token, world, archived_on="")
    cleared = await _search(served, reader, world)
    assert _order(kept) == _order(cleared)
    assert [hit["score"] for hit in kept["results"]] == pytest.approx(
        [hit["score"] for hit in cleared["results"]]
    )
    assert {hit["use_guidance"]["lifecycle"]["status"] for hit in cleared["results"]} == {"current"}


async def test_loom_search_serves_the_option_its_schema_hides(
    served: Any, mint_test_token: Any
) -> None:
    world = await archived(served, mint_test_token, "lifecycle-mcp")
    reader = token(mint_test_token, world.org, [world.a], "viewer")

    tools = (await mcp(served, reader, "tools/list", {}))["tools"]
    [search] = [tool for tool in tools if tool["name"] == "loom_search"]
    assert "query" in search["inputSchema"]["properties"]
    assert "lifecycle" not in search["inputSchema"]["properties"]

    def called(lifecycle: str) -> dict[str, Any]:
        arguments = {"query": f"{world.word} runbook", "lifecycle": lifecycle}
        return {"name": "loom_search", "arguments": arguments}

    kept = (await mcp(served, reader, "tools/call", called("include")))["structuredContent"]
    left = (await mcp(served, reader, "tools/call", called("exclude_archived")))[
        "structuredContent"
    ]
    assert "lifecycle" not in (left.get("ignored_args") or [])
    assert {_source(hit) for hit in kept["knowledge"]["results"]} == {OLD, NEW}
    assert [_source(hit) for hit in left["knowledge"]["results"]] == [NEW]
    assert left["coverage"]["trimmed"]["archived"] == 1


async def test_down_rank_names_the_factor_it_used_and_where_it_came_from(
    served: Any, mint_test_token: Any
) -> None:
    world = await archived(served, mint_test_token, "lifecycle-down-rank")
    reader = token(mint_test_token, world.org, [world.a], "viewer")
    admin = token(mint_test_token, world.org, [world.a], "admin")
    register = {"org": world.org, "namespace": world.a, "owner_email": OWNER}

    assert _order(await _search(served, reader, world)) == [OLD, NEW]
    r = await post(
        served, admin, "namespace.register", {**register, "archived_down_rank_factor": 0.1}
    )
    assert r.status_code == 200, r.text[:300]
    ranked = await _search(served, reader, world, lifecycle="down_rank")
    assert _order(ranked) == [NEW, OLD]
    assert _lifecycle(ranked) == [
        {
            "field": "lifecycle",
            "requested": "down_rank",
            "served": 0.1,
            "setting": "archived_down_rank_factor",
            "reason": None,
            "left_out": None,
        }
    ]

    r = await post(
        served, admin, "namespace.register", {**register, "archived_down_rank_factor": None}
    )
    assert r.status_code == 200, r.text[:300]
    [named] = _lifecycle(await _search(served, reader, world, lifecycle="down_rank"))
    assert named["setting"] == "search_archived_down_rank_factor"


async def test_an_archived_namespace_labels_every_hit_and_the_combined_search_too(
    served: Any, mint_test_token: Any
) -> None:
    world = await archived(served, mint_test_token, "lifecycle-namespace")
    await update(served, mint_test_token, world, archived_on="", preferred_sources=[])
    reader = token(mint_test_token, world.org, [world.a], "viewer")
    admin = token(mint_test_token, world.org, [world.a], "admin")
    assert {
        h["use_guidance"]["lifecycle"]["status"]
        for h in (await _search(served, reader, world))["results"]
    } == {"current"}

    sent = {"archived_on": "2026-02-28", "preferred_namespaces": [world.b]}
    r = await post(
        served,
        admin,
        "namespace.register",
        {"org": world.org, "namespace": world.a, "owner_email": OWNER, **sent},
    )
    assert r.status_code == 200, r.text[:300]

    for hit in (await _search(served, reader, world))["results"]:
        lifecycle = hit["use_guidance"]["lifecycle"]
        assert (lifecycle["status"], lifecycle["archived_on"]) == ("archived", "2026-02-28")
        assert "preferred" not in lifecycle  # the reader does not reach B
    body = {"org": world.org, "namespace": world.a, "query": f"{world.word} runbook"}
    combined = await post(served, reader, "search.query", {**body, "lifecycle": "exclude_archived"})
    assert combined.status_code == 200, combined.text[:300]
    answer = combined.json()
    assert answer["knowledge"]["results"] == []
    assert answer["coverage"]["trimmed"]["archived"] == 2
    got = await post(served, reader, "namespace.get", {"org": world.org, "namespace": world.a})
    assert got.json()["archived_on"] == "2026-02-28" and got.json()["preferred_namespaces"] == []


async def test_an_archive_field_waits_for_every_replica_and_writes_nothing(
    served: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import machines

    org, ns = unique_org("lifecycle-gate"), f"wiki-{uuid.uuid4().hex[:6]}"
    admin = token(mint_test_token, org, [ns], "admin")
    at = {"org": org, "namespace": ns}
    made = await post(served, admin, "namespace.register", {**at, "owner_email": OWNER})
    assert made.status_code == 200, made.text[:300]

    async def one_replica_behind(ch: Any, migration: int) -> bool | None:
        return False

    monkeypatch.setattr(instances, "fleet_state", one_replica_behind)
    sent = {**at, "owner_email": OWNER, "archived_on": ARCHIVED_ON}
    r = await post(served, admin, "namespace.register", sent)
    assert r.status_code == 503, r.text[:300]
    detail = r.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("OVERLOADED", "rollout_incomplete")
    assert detail["message"] == machines.ROLLOUT_INCOMPLETE
    assert r.headers["Retry-After"] == "30"
    got = await post(served, admin, "namespace.get", at)
    assert got.json()["archived_on"] is None


async def test_a_collections_archive_is_set_by_its_admin_and_listed_as_its_reader_reaches(
    served: Any, mint_test_token: Any
) -> None:
    org, tag = unique_org("lifecycle-collection"), uuid.uuid4().hex[:6]
    col, other = f"col-old-{tag}", f"col-new-{tag}"
    owner = token(mint_test_token, org, [col, other], "admin", person=True)
    for name in (col, other):
        made = await post(served, owner, "collection.create", {"org": org, "namespace": name})
        assert made.status_code == 200, made.text[:300]

    sent = {"archived_on": ARCHIVED_ON, "preferred_namespaces": [other, other]}
    body = {"org": org, "namespace": col, **sent}
    r = await post(served, owner, "collection.settings_set", body)
    assert r.status_code == 200, r.text[:300]
    assert r.json() | {"archived_down_rank_factor": None} == {
        "namespace": col,
        "changed": True,
        "archived_on": ARCHIVED_ON,
        "preferred_namespaces": [other],
        "archived_down_rank_factor": None,
        "decision_categories": [],  # none stored: decisions are mined into the defaults
        "attribution_preview": None,  # the call changes no attribution opt-out list
        # The call names no label setting: it previews and stores none.
        "label_person_writes": None,
        "label_preview": None,
        "label_settings": None,
    }
    again = await post(served, owner, "collection.settings_set", body)
    assert again.json()["changed"] is False

    listed = await post(served, owner, "collection.list", {"org": org})
    entries = {c["namespace"]: c for c in listed.json()["collections"]}
    assert entries[col]["archived_on"] == ARCHIVED_ON
    assert entries[col]["preferred_namespaces"] == [other]
    assert entries[other]["archived_on"] is None


async def test_collection_settings_set_out_of_reach_answers_as_missing(
    served: Any, mint_test_token: Any
) -> None:
    """The admin of collection B setting A's archive is answered as for a collection
    nobody created, and A's row stays as it was."""
    org, tag = unique_org("lifecycle-leak"), uuid.uuid4().hex[:6]
    col_a, col_b = f"col-a-{tag}", f"col-b-{tag}"
    for name in (col_a, col_b):
        made = await post(
            served,
            token(mint_test_token, org, [name], "admin", person=True),
            "collection.create",
            {"org": org, "namespace": name},
        )
        assert made.status_code == 200, made.text[:300]
    admin_a = token(mint_test_token, org, [col_a], "admin", person=True)
    admin_b = token(mint_test_token, org, [col_b], "admin", person=True)
    before = (await post(served, admin_a, "namespace.get", {"org": org, "namespace": col_a})).json()

    body = {"org": org, "archived_on": ARCHIVED_ON}
    theirs = await post(served, admin_b, "collection.settings_set", {**body, "namespace": col_a})
    absent = await post(
        served, admin_b, "collection.settings_set", {**body, "namespace": f"col-none-{tag}"}
    )
    assert theirs.status_code == absent.status_code == 403, theirs.text[:300]
    assert theirs.json()["detail"]["code"] == absent.json()["detail"]["code"]
    assert theirs.text.replace(col_a, "<ns>") == absent.text.replace(f"col-none-{tag}", "<ns>")
    after = (await post(served, admin_a, "namespace.get", {"org": org, "namespace": col_a})).json()
    assert after == before and after["archived_on"] is None
    # A's own admin sets it: the positive control.
    own = await post(served, admin_a, "collection.settings_set", {**body, "namespace": col_a})
    assert own.status_code == 200 and own.json()["changed"] is True, own.text[:300]
