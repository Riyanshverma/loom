# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A live source's cards, against real ClickHouse users on the test's own server, through
the real HTTP router in this process: right after an add and an approval, with no worker
pass, each allowed table has a schema-card document built from its comments and the
approved card text, which a second run leaves as it is; a column name finds its table's
card; an operation's purpose finds its catalogue card, whose `next` call runs; card text
changes only through an approved spec, never through a document write; values join only
an attested table's card; a remove retires every card and names one a legal hold keeps;
a search operation's rows join the live legs of `search.query`. What a reader of another
namespace or outside an operation's audience finds of them is in
test_cross_principal_leakage.py, which the tenant-isolation check runs under every
storage authority."""

from __future__ import annotations

import asyncio
import copy
from typing import Any

import pytest

from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    live_targets,
    post,
    served,
    store,
    token,
)
from tests.integration._resources import unique_org
from tests.integration.test_live_registration_ready import _errors, _spec

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

NS = "analytics"
NAME = "events"
WHERE = {"namespace": NS, "name": NAME}
# The address of the source's catalogue card, which its registration hit's `next` reads.
CARD = f"catalog://{NS}/registration/{NAME}"


async def _drained() -> None:
    """The cards run an add, a rotate or an approval started, and the catalogue refresh
    it started, have ended."""
    from server.core import background

    assert await background.drain_task_sets(timeout_s=30)


def _card(targets: LiveTargets, table: str) -> str:
    return f"live-card:{NAME}:{targets.database}.{table}"


async def _added(served: Any, mint: Any, targets: LiveTargets) -> tuple[str, str]:
    """An added source over the run's events, error events and request timings, whose
    `timings` an admin attested, with three of its columns, one of which holds NULL, and
    one of `events` chosen for the value index: (org, admin token)."""
    _errors(targets)
    db = targets.database
    targets.ch.command(
        f"CREATE TABLE {db}.timings (day Date COMMENT 'the day', "
        "service LowCardinality(String) COMMENT 'the service that answered', "
        "latency_ms UInt32 COMMENT 'time to answer, in milliseconds', "
        "level Enum8('info' = 1, 'warn' = 2), "
        "region Nullable(String) COMMENT 'the region that served it') "
        "ENGINE = MergeTree ORDER BY day "
        "COMMENT 'Request timings by day. One row per request.'"
    )
    targets.ch.command(
        f"INSERT INTO {db}.timings VALUES "
        "(today(), 'web', 12, 'info', 'eu'), (today(), 'api', 40, 'warn', NULL)"
    )
    targets.ch.command(f"INSERT INTO {db}.events VALUES (today(), 7)")
    user = targets.user(
        "live_cards",
        grants=[
            "GRANT SELECT ON {db}.errors TO {user}",
            "GRANT SELECT ON {db}.recent_errors TO {user}",
            "GRANT SELECT ON {db}.timings TO {user}",
        ],
    )
    org = unique_org("live-cards")
    admin = token(mint, org, NS, "admin")
    body = {
        "org": org,
        **WHERE,
        **user,
        "objects": [*user["objects"], f"{db}.errors", f"{db}.timings"],
        "attested_objects": [f"{db}.timings"],
        "value_columns": [
            f"{db}.timings.service",
            f"{db}.timings.level",
            f"{db}.timings.region",
            f"{db}.events.n",
        ],
    }
    added = await post(served, admin, "live.source.add", body)
    assert added.status_code == 200, added.text[:800]
    return org, admin


async def _approve(served: Any, admin: str, org: str, raw: dict[str, Any]) -> str:
    set_ = await post(served, admin, "live.source.set_spec", {"org": org, **WHERE, "spec": raw})
    assert set_.status_code == 200, set_.text[:800]
    digest = str(set_.json()["digest"])
    approved = await post(
        served, admin, "live.source.approve", {"org": org, **WHERE, "digest": digest}
    )
    assert approved.status_code == 200, approved.text[:800]
    assert approved.json()["check_state"] == "ready"
    await _drained()
    return digest


async def _get(served: Any, bearer: str, org: str, uri: str, ns: str = NS) -> dict[str, Any]:
    got = await post(
        served, bearer, "knowledge.get", {"org": org, "namespace": ns, "source_uri": uri}
    )
    assert got.status_code == 200, got.text[:800]
    return dict(got.json())


async def _approved(served: Any, mint: Any, targets: LiveTargets) -> tuple[str, str]:
    org, admin = await _added(served, mint, targets)
    await _drained()
    await _approve(served, admin, org, _spec(targets))
    return org, admin


async def test_cards_written_right_after_add_and_approve(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, admin = await _added(served, mint_test_token, live_targets)
    await _drained()
    viewer = token(mint_test_token, org, NS, "viewer")
    db = live_targets.database
    events = await _get(served, viewer, org, _card(live_targets, "events"))
    assert events["found"] is True and events["description"] == "events by day"
    content = str(events["content"])
    assert content.startswith(f"# {db}.events\n\nevents by day\n\nLive registration {NS}/{NAME}.")
    assert "| n | UInt64 | events that day |" in content
    assert "Columns with a comment: 2 of 2." in content
    # Not attested: no row band and no values, though a column of it was chosen.
    assert "Rows:" not in content and "## Values" not in content

    await _approve(served, admin, org, _spec(live_targets))
    errors = await _get(served, viewer, org, _card(live_targets, "errors"))
    assert errors["description"] == "One row per error event, by service and time."
    assert "| service | String | The service that logged the error. |" in str(errors["content"])


async def test_a_second_run_writes_no_card(
    served: Any,
    live_targets: LiveTargets,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a field the write path stores differs from the card a run builds, such as
    its metadata, tags or screened text: every run would then write and embed every card
    again."""
    from server.knowledge.app import writes
    from server.live.app import cards

    org, _ = await _approved(served, mint_test_token, live_targets)
    viewer = token(mint_test_token, org, NS, "viewer")
    uris = [_card(live_targets, t) for t in ("events", "errors", "timings")]
    before = [(await _get(served, viewer, org, uri))["revision"] for uri in uris]
    sent: list[str] = []
    upsert = writes.handle_knowledge_upsert

    async def counted(body: Any, **kw: Any) -> Any:
        sent.append(body.source_uri)
        return await upsert(body, **kw)

    monkeypatch.setattr(writes, "handle_knowledge_upsert", counted)
    cards.schedule_refresh(org, NS, NAME)
    await _drained()
    assert sent == []
    assert [(await _get(served, viewer, org, uri))["revision"] for uri in uris] == before


async def test_values_join_a_card_only_for_an_attested_table(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, _ = await _added(served, mint_test_token, live_targets)
    await _drained()
    viewer = token(mint_test_token, org, NS, "viewer")
    timings = str((await _get(served, viewer, org, _card(live_targets, "timings")))["content"])
    assert "Rows: under 1 thousand." in timings
    assert timings.split("## Values\n", 1)[1].splitlines() == [
        '- level: "info", "warn"',
        '- region (values seen in a sample of the table): "eu"',
        '- service (values seen in a sample of the table): "api", "web"',
    ]
    events = str((await _get(served, viewer, org, _card(live_targets, "events")))["content"])
    assert "## Values" not in events and '"7"' not in events


# Documents of the namespace that share words with the column `latency_ms` of `timings`
# and with its comment, "time to answer, in milliseconds": two name latency in prose and
# may rank above the card, and the others share the comment's words, so the column's
# search ranks the card among nine documents.
_NEIGHBOURS = {
    "notes/latency-runbook.md": (
        "# Latency runbook\n\nWhen request latency rises, check the slowest service first. "
        "Latency is charted in ms."
    ),
    "notes/load-test.md": (
        "# Load test\n\nUnder load the api latency reached 900 ms, and the time to answer doubled."
    ),
    "notes/objectives.md": (
        "# Service objectives\n\nThe web service answers within 200 ms at the 95th percentile."
    ),
    "notes/dashboards.md": (
        "# Dashboards\n\nThe timings dashboard charts the time to answer by service and by "
        "region, in milliseconds."
    ),
    "notes/cache.md": "# Cache\n\nA warm cache halves the time to answer a request.",
    "notes/regions.md": (
        "# Regions\n\nRequests served from the eu region answer faster than those served "
        "from the us region."
    ),
}


async def test_a_column_name_finds_its_table_card_in_the_top_five(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    """A column name, searched as an agent searches (`search.query`) and through
    `knowledge.search`, ranks its table's card in the top five of a namespace whose other
    documents share words with the column and its comment."""
    org, _ = await _added(served, mint_test_token, live_targets)
    writer = token(mint_test_token, org, NS, "writer")
    for uri, content in _NEIGHBOURS.items():
        # `labels: []`: the writer is a bot, and its documents come from outside Loom.
        body = {"org": org, "namespace": NS, "source_uri": uri, "content": content, "labels": []}
        written = await post(served, writer, "knowledge.upsert", body)
        assert written.status_code == 200, written.text[:800]
    await _drained()
    viewer = token(mint_test_token, org, NS, "viewer")
    card = _card(live_targets, "timings")
    asked = {"org": org, "namespace": NS, "query": "latency_ms", "top_k": 5}
    # The fake embedder's similarities sit under the search's floor, which is set for a
    # real embedder: with it off, every document competes for the five places.
    for op, query in (("search.query", asked | {"min_similarity": 0}), ("knowledge.search", asked)):
        found = await post(served, viewer, op, query)
        assert found.status_code == 200, found.text[:800]
        answer = found.json()
        hits = answer["knowledge"]["results"] if op == "search.query" else answer["results"]
        ranked = [h["source_uri"] for h in hits]
        assert len(ranked) == 5 and card in ranked, (op, ranked)


async def _catalog(served: Any, bearer: str, org: str, ns: str, query: str) -> list[Any]:
    r = await post(served, bearer, "search.query", {"org": org, "namespace": ns, "query": query})
    assert r.status_code == 200, r.text[:800]
    return list((r.json().get("catalog") or {}).get("results") or [])


async def test_an_operation_purpose_finds_its_catalogue_card(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, _ = await _approved(served, mint_test_token, live_targets)
    viewer = token(mint_test_token, org, NS, "viewer")
    hits = await _catalog(served, viewer, org, NS, "error count by service")
    address = f"{NS}/{NAME}/errors_by_service"
    [hit] = [h for h in hits if h["type"] == "operation" and h["name"] == address]
    assert hit["probe_state"] in ("ok", "unknown") and hit["next"]["op"] == "live.query"
    answered = await post(served, viewer, "live.query", {"org": org, **hit["next"]["arguments"]})
    assert answered.status_code == 200, answered.text[:800]
    [call] = answered.json()["calls"]
    assert call["status"] == "ok", call

    [source] = [h for h in await _catalog(served, viewer, org, NS, NAME) if h["name"] == NAME]
    assert source["type"] == "registration" and source["next"]["arguments"]["source_uri"] == CARD
    card = await _get(served, viewer, org, CARD)
    assert card["found"] is True
    content = str(card["content"])
    assert f"| `{address}` | Errors by service |" in content
    assert f"- `{_card(live_targets, 'timings')}`" in content


async def _audited(ch_client: Any, org: str, event: str) -> list[str]:
    for _ in range(100):
        rows = ch_client.query(
            "SELECT actor FROM loom.audit_log WHERE org = {org:String} "
            "AND namespace = {ns:String} AND event_type = {event:String}",
            parameters={"org": org, "ns": NS, "event": event},
        ).result_rows
        if rows:
            return [str(a) for (a,) in rows]
        await asyncio.sleep(0.1)
    return []


async def test_card_text_changes_only_through_the_approved_spec(
    served: Any, live_targets: LiveTargets, mint_test_token: Any, ch_client: Any
) -> None:
    from server.core.ch import own_write_reads
    from server.knowledge.store import documents

    org, admin = await _approved(served, mint_test_token, live_targets)
    uri = _card(live_targets, "timings")
    writer = token(mint_test_token, org, NS, "writer")
    for who in (writer, admin):
        refused = await post(
            served,
            who,
            "knowledge.upsert",
            # `labels: []`: a bot's write declares its content, so the answer is the lock's.
            {
                "org": org,
                "namespace": NS,
                "source_uri": uri,
                "content": "Mine now.",
                "labels": [],
            },
        )
        assert refused.status_code == 422, refused.text[:800]
        assert refused.json()["detail"]["code"] == "LIVE_CARD_LOCKED"
    deleted = await post(
        served, admin, "knowledge.delete", {"org": org, "namespace": NS, "source_uri": uri}
    )
    assert deleted.status_code == 422 and deleted.json()["detail"]["code"] == "LIVE_CARD_LOCKED"

    before = str((await _get(served, writer, org, uri))["content"])
    assert "Columns with a comment: 4 of 5." in before
    raw = copy.deepcopy(_spec(live_targets))
    raw["cards"][f"{live_targets.database}.timings"] = {
        "description": "One row per answered request.",
        "columns": {"level": "How the request ended."},
    }
    await _approve(served, admin, org, raw)
    after = await _get(served, writer, org, uri)
    assert after["description"] == "One row per answered request."
    assert "| level | Enum8('info' = 1, 'warn' = 2) | How the request ended. |" in after["content"]
    assert "Columns with a comment: 5 of 5." in str(after["content"])

    admin_actor = f"admin-{NS}@example.com"
    for event in ("live.source.set_spec", "live.source.approve"):
        actors = await _audited(ch_client, org, event)
        assert actors and set(actors) == {admin_actor}, (event, actors)  # the admin's subject
    with own_write_reads():
        row = await documents.get_one(org, NS, uri)
    assert row is not None
    assert (row.actor, row.source_class) == ("worker:live-schema-cards", "derived")


async def test_removing_the_registration_retires_its_cards(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org, admin = await _approved(served, mint_test_token, live_targets)
    viewer = token(mint_test_token, org, NS, "viewer")
    held = _card(live_targets, "events")
    placed = await post(
        served,
        admin,
        "knowledge.legal_hold.place",
        {
            "org": org,
            "namespace": NS,
            "reason": "A matter under review.",
            "targets": [{"kind": "document", "value": held}],
        },
    )
    assert placed.status_code == 200, placed.text[:800]

    dry = await post(served, admin, "live.source.remove", {"org": org, **WHERE, "apply": False})
    assert dry.status_code == 200, dry.text[:800]
    # The dry run names the card the hold keeps, as the applied remove then does.
    assert (dry.json()["cards_retired"], dry.json()["cards_kept"]) == (2, 1)
    assert dry.json()["summary"].endswith(
        "Its cards would be retired from search, except 1 kept under a legal hold."
    )
    removed = await post(served, admin, "live.source.remove", {"org": org, **WHERE, "apply": True})
    assert removed.status_code == 200, removed.text[:800]
    out = removed.json()
    assert (out["removed"], out["cards_retired"], out["cards_kept"]) == (True, 2, 1)
    assert out["summary"].endswith(
        "Its cards were retired from search, except 1 kept under a legal hold."
    )
    await _drained()
    for table in ("errors", "timings"):
        assert (await _get(served, viewer, org, _card(live_targets, table)))["found"] is False
    assert (await _get(served, viewer, org, held))["found"] is True
    hits = await _catalog(served, viewer, org, NS, "errors_by_service")
    assert [h for h in hits if h["type"] in ("operation", "registration")] == []


def _search_spec(targets: LiveTargets, audience: list[str] | None = None) -> dict[str, Any]:
    """The fixture spec with its search operation answering an id, a title, a link and an
    excerpt, which `search.query` asks with its words; `audience` narrows whom it serves."""
    raw = _spec(targets)
    [found] = [o for o in raw["operations"] if o["id"] == "search_events"]
    found["sql"] = (
        "SELECT toString(id) AS id, service AS title, "
        "concat('https://errors.example.com/', toString(id)) AS url, message AS content "
        "FROM errors WHERE positionCaseInsensitive(message, {query:String}) > 0 "
        "ORDER BY ts DESC LIMIT 50"
    )
    found["columns"] = [{"name": c, "type": "String"} for c in ("id", "title", "url", "content")]
    if audience:
        found["audience"] = audience
    return raw


async def _searchable(
    served: Any, mint: Any, targets: LiveTargets, audience: list[str] | None = None
) -> str:
    """An added source whose approved search operation (`_search_spec`) finds one of its
    two error rows for "timeout": the org."""
    org, admin = await _added(served, mint, targets)
    await _drained()
    targets.ch.command(
        f"INSERT INTO {targets.database}.errors VALUES "
        "(1, now64(3), 'api', 'error', 'upstream timeout after 30 s'), "
        "(2, now64(3), 'web', 'error', 'disk full')"
    )
    await _approve(served, admin, org, _search_spec(targets, audience))
    return org


async def _live_search(served: Any, bearer: str, org: str, ns: str) -> dict[str, Any]:
    body = {
        "org": org,
        "namespace": ns,
        "query": "timeout",
        "live": True,
        "sections": ["memory"],
        "coverage": "full",
    }
    r = await post(served, bearer, "search.query", body)
    assert r.status_code == 200, r.text[:800]
    return dict(r.json())


def _live_legs(out: dict[str, Any]) -> dict[str, Any]:
    legs = out["coverage"]["legs"]
    return {leg["leg"]: leg for leg in legs if leg["leg"].startswith("live:")}


async def test_a_search_operation_joins_live_search(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    org = await _searchable(served, mint_test_token, live_targets)
    viewer = token(mint_test_token, org, NS, "viewer")
    out = await _live_search(served, viewer, org, NS)
    assert out["live"]["op_results"] == [
        {
            "op": f"{NS}/{NAME}/search_events",
            "namespace": NS,
            "source": NAME,
            "id": "1",
            "title": "api",
            "url": "https://errors.example.com/1",
            "content": "upstream timeout after 30 s",
            "live": True,
            "source_class": "external",
        }
    ]
    leg = _live_legs(out)[f"live:{NAME}"]
    assert (leg["state"], leg["hits"]) == ("searched", 1), leg
