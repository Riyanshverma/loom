# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""`knowledge.get` of an entity address through the real router and MCP endpoint in this
process, on the test's own ClickHouse: an entity record of `cat`, whose kind binds an
operation of a live source registered there, mentioned by an item of `pub`.

A reader of both namespaces fetches the record over HTTP and over MCP `loom_fetch` alike,
with the call its kind binds and the item that mentions it, and the fetch runs no live leg;
that call, sent as the reader's own `live.query`, answers the record's rows. A reader of
`pub` alone gets the address answered byte for byte as an unknown one, and the item's
links show the mention's end unresolved, with no title and no call; the reader of both
sees it resolved, with the call.

With `fresh`, the fetch runs that call once and answers its rows beside the record, with
one `live.leg` audit row naming the source, its credential mode and the address; a record
of `site`, a kind with no binding, answers `no_binding` and runs nothing. An agent on the
`coding+context` listing follows the item's mention to the record, reads its current
state with `fresh`, then runs the source's other operation with the call's parameters. A
call whose upstream does not answer answers `deadline` within the fetch's fresh deadline.

Skips without LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import dataclasses
import time
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
import pytest_asyncio

from server.core.datetimes import naive_utc_now_ms
from server.knowledge.domain.item_links import (
    STATED_ASSERTER,
    Authority,
    Basis,
    ItemRef,
    LinkAssertion,
    Writer,
)
from server.knowledge.store.item_links import link_row
from tests.fixtures.live.audit import audit_rows
from tests.integration import _catalog, _in_process
from tests.integration._links import insert_links
from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    host,
    live_targets,
    post,
)
from tests.integration._resources import unique_org
from tests.integration.fixtures_live import admin_token, registered

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

PUB, CAT = "pub", "cat"
NAME, OPERATION, KIND, KEY = "inventory", "errors_of", "service", "api"
ADDRESS = f"entity:{KIND}/{KEY}"
# A record of a kind that binds no live operation.
SITE = "entity:site/hq"
# The source's other operation, which takes the same key parameter.
FIRST = "first_error_of"
ITEM = "kb://notes/runbook.md"
# The run's error events of `api` (`fixtures_live`), every one the operation counts.
API_ROWS = 4
# The smallest id among them.
API_FIRST = 1
SPEC: dict[str, Any] = {
    "description": "Error events of the example services, one row per logged error.",
    "operations": [
        {
            "id": OPERATION,
            "title": "Errors of a service",
            "description": "How many errors one service logged.",
            "sql": "SELECT service, count() AS n\nFROM errors\n"
            "WHERE service = {service:String}\nGROUP BY service",
            "params": [
                {
                    "name": "service",
                    "type": "string",
                    "required": True,
                    "max_length": 128,
                    "description": "The service whose errors are counted.",
                }
            ],
            "columns": [{"name": "service", "type": "String"}, {"name": "n", "type": "UInt64"}],
            "golden_params": {"service": KEY},
        },
        {
            "id": FIRST,
            "title": "First error of a service",
            "description": "The id of the first error one service logged.",
            "sql": "SELECT service, min(id) AS first\nFROM errors\n"
            "WHERE service = {service:String}\nGROUP BY service",
            "params": [
                {
                    "name": "service",
                    "type": "string",
                    "required": True,
                    "max_length": 128,
                    "description": "The service whose first error is read.",
                }
            ],
            "columns": [
                {"name": "service", "type": "String"},
                {"name": "first", "type": "UInt64"},
            ],
            "golden_params": {"service": KEY},
        },
    ],
}
LIVE = {"registration": NAME, "operation": OPERATION, "params": {"service": KEY}}


@dataclasses.dataclass
class Fetched:
    """The org, a client of the server in this process, a viewer of `pub` and `cat`
    (`both`) and one of `pub` alone, and every batch of live legs a run was asked for."""

    client: Any
    org: str
    both: str
    pub: str
    runs: list[Any]

    async def get(self, bearer: str, uri: str, **body: Any) -> dict[str, Any]:
        """The answer of `knowledge.get` of `uri`, sent to `pub` with `body`."""
        sent = {"org": self.org, "namespace": PUB, "source_uri": uri, **body}
        r = await post(self.client, bearer, "knowledge.get", sent)
        assert r.status_code == 200, r.text[:800]
        return dict(r.json())


def _spied(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Each batch of legs the broker is asked to run, for a caller or for Loom itself."""
    from server.live.app import broker

    real, runs = broker._run, []

    async def run(legs: Any, *args: Any, **kw: Any) -> Any:
        runs.append(legs)
        return await real(legs, *args, **kw)

    monkeypatch.setattr(broker, "_run", run)
    return runs


@pytest_asyncio.fixture
async def fetched(
    monkeypatch: pytest.MonkeyPatch, live_targets: LiveTargets, mint_test_token: Any, ch_client: Any
) -> AsyncIterator[Fetched]:
    from server.core import instances, keyed_hash
    from server.knowledge.app import item_links_read, item_links_write
    from server.memory.app import entity_read, entity_records
    from server.memory.domain.entity_kinds import EntitySpec, LiveBinding, record_input
    from server.memory.domain.provenance import cli_actor

    async def opened(*_: Any) -> bool:
        return True

    # The gates are their own tests'; a test key keeps the deployment's out of this one.
    for module in (instances, entity_read, item_links_read):
        monkeypatch.setattr(module, "fleet_at_cached", opened)
    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)
    org = unique_org("entity-fetch")
    kind = EntitySpec(
        key_pattern="[a-z][a-z0-9-]{1,62}",
        names=["name"],
        live=LiveBinding(registration=NAME, operation=OPERATION, key_param="service"),
    )
    unbound = EntitySpec(key_pattern="[a-z][a-z0-9-]{1,62}", names=["name"])
    ch_client.insert(
        "loom.namespace_ontology",
        [
            [org, CAT, "entity_type", name, "accepted", spec.model_dump_json()]
            for name, spec in ((KIND, kind), ("site", unbound))
        ],
        column_names=["org", "namespace", "kind", "name", "status", "entity_spec"],
    )
    async with _in_process.served(monkeypatch, live_hosts=host()) as client:
        admin = admin_token(mint_test_token, org, CAT)
        await registered(client, admin, org, CAT, name=NAME, spec=SPEC, targets=live_targets)
        for name, spec, key, names in ((KIND, kind, KEY, ["API"]), ("site", unbound, "hq", ["HQ"])):
            await entity_records.put_records(
                org,
                CAT,
                name,
                f"catalog:{NAME}/{name}",
                [record_input(org, name, spec, key=key, names=names)],
                actor=cli_actor("entity-import"),
                source_class="external",
            )
        writer = mint_test_token(org=org, namespaces=[PUB], roles=["writer"], subject="ana")
        added = await post(
            client,
            writer,
            "knowledge.add",
            {
                "org": org,
                "namespace": PUB,
                "source_uri": ITEM,
                "title": "Runbook",
                "content": "What to do when the api service fails.",
            },
        )
        assert added.status_code == 200, added.text[:800]
        # The item mentions the entity, as an extractor states it: a lead.
        mention = LinkAssertion(
            "mentions", ITEM, ADDRESS, Basis.STATED, Authority.LEAD, STATED_ASSERTER
        )
        insert_links(
            ch_client,
            [
                link_row(
                    ItemRef(org, PUB, ITEM, 1),
                    mention,
                    Writer(actor="human:ana", source_class="derived", user_id="ana"),
                    asserted_at=naive_utc_now_ms() - timedelta(minutes=1),
                    version=1,
                )
            ],
        )
        yield Fetched(
            client,
            org,
            mint_test_token(org=org, namespaces=[PUB, CAT], roles=["viewer"], subject="both"),
            mint_test_token(org=org, namespaces=[PUB], roles=["viewer"], subject="pub-only"),
            _spied(monkeypatch),
        )


async def test_a_fetch_over_http_and_mcp_answers_the_record_and_runs_nothing(
    fetched: Fetched,
) -> None:
    """Fails when HTTP and MCP answer the address apart, when the record, its call or the
    item that mentions it is missing, or when the fetch runs a live leg."""
    http = await fetched.get(fetched.both, ADDRESS)
    shown = await _catalog.mcp(
        fetched.client,
        fetched.both,
        "loom_fetch",
        {"namespace": PUB, "source_uri": ADDRESS},
        "?toolset=context",
    )

    assert fetched.runs == []
    entity = http["entity_record"]
    assert (http["found"], http["namespace"]) == (True, CAT)
    assert (entity["address"], entity["namespace"], entity["names"]) == (ADDRESS, CAT, ["API"])
    assert (entity["state"], entity["live"]) == ("live", LIVE)
    assert {n["address"]: n["hop"] for n in http["graph"]["nodes"]} == {ADDRESS: 0, ITEM: 1}
    assert (shown["found"], shown["entity_record"]["address"], shown["entity_record"]["live"]) == (
        True,
        ADDRESS,
        LIVE,
    )
    assert {n["address"] for n in shown["graph"]["nodes"]} == {ADDRESS, ITEM}


async def test_the_live_call_runs_as_the_readers_own_live_query(fetched: Fetched) -> None:
    """Fails when the call a fetch serves does not name an operation the reader may run,
    or runs with other parameters than the record's key."""
    live = (await fetched.get(fetched.both, ADDRESS))["entity_record"]["live"]
    call = {
        "id": "c0",
        "op": f"{CAT}/{live['registration']}/{live['operation']}",
        "params": live["params"],
    }

    r = await post(
        fetched.client, fetched.both, "live.query", {"org": fetched.org, "calls": [call]}
    )

    assert r.status_code == 200, r.text[:800]
    [answer] = r.json()["calls"]
    assert answer["status"] == "ok", answer
    [row] = answer["rows"]
    assert row["service"] == KEY and int(row["n"]) == API_ROWS
    assert fetched.runs  # the spy sees a run: the fetch's empty log is no blind spot


async def test_the_record_follows_the_reach_of_its_namespace(fetched: Fetched) -> None:
    """Fails when a reader of `pub` alone tells the record from an unknown address, or
    sees the mention's end resolved, titled or carrying the call; or when the reader of
    both namespaces does not (the positive control)."""
    unknown = await fetched.get(fetched.pub, f"entity:{KIND}/unknown")
    hidden = await fetched.get(fetched.pub, ADDRESS)
    assert hidden == {**unknown, "source_uri": ADDRESS}
    assert hidden["found"] is False and "API" not in str(hidden)

    links = {"relations": ["mentions"], "authority": "all"}
    for bearer, state in ((fetched.pub, "unresolved"), (fetched.both, "live")):
        graph = (await fetched.get(bearer, ITEM, links=links))["graph"]
        [end] = [n for n in graph["nodes"] if n["address"] == ADDRESS]
        assert end["state"] == state, end
        assert not end.get("title") and end.get("live") == (LIVE if state == "live" else None)
    assert fetched.runs == []


def _plain(value: Any) -> Any:
    """`value` with each fenced string, at any depth and in keys too, as the text it
    fences: what MCP fences is its own tests' to check."""
    from server.memory.domain import prompt_fence

    if isinstance(value, str):
        fenced = prompt_fence.DATA_FENCE_MARK.match(value)
        return prompt_fence.fence_parts(value)[1] if fenced else value
    if isinstance(value, dict):
        return {_plain(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _ran(fetched: Fetched) -> list[tuple[str, str]]:
    """Each leg the broker ran since the fixture, by its operation and locator."""
    return [
        (leg.operation.id if leg.operation else "", leg.locator)
        for legs in fetched.runs
        for leg in legs
    ]


async def test_a_fresh_fetch_answers_the_rows_the_binding_reads_now(
    fetched: Fetched, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the answer leaves out the record or its call, serves rows other than
    the operation's for the key, is not labelled `external`, or runs other than one leg,
    audited once with the source, its credential mode and the address."""
    audited = audit_rows(monkeypatch)
    out = await fetched.get(fetched.both, ADDRESS, fresh=True)

    assert (out["found"], out["entity_record"]["live"]) == (True, LIVE), out
    assert "fresh_unavailable" not in out and out["source_class"] == "external", out
    fresh = out["fresh"]
    assert (fresh["state"], fresh["changed"]) == ("present", False), fresh
    assert fresh.get("rows_cut", False) is False, fresh
    [row] = fresh["rows"]
    assert row["service"] == KEY and int(row["n"]) == API_ROWS, fresh
    assert _ran(fetched) == [(OPERATION, ADDRESS)]
    [leg] = [row["subject"] for row in audited if row["event"] == "live.leg"]
    assert (leg["source_name"], leg["operation_id"], leg["state"]) == (
        NAME,
        OPERATION,
        "searched",
    ), leg
    assert (leg["credential_mode"], leg["locators"]) == ("service", [ADDRESS]), leg


async def test_a_kind_with_no_binding_answers_no_binding_and_runs_nothing(
    fetched: Fetched, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a record whose kind binds no live operation is read from a source, or
    answers other than `no_binding` beside its identity."""
    audited = audit_rows(monkeypatch)
    out = await fetched.get(fetched.both, SITE, fresh=True)

    assert (out["found"], out["entity_record"]["names"]) == (True, ["HQ"]), out
    assert out["fresh_unavailable"] == "no_binding" and "fresh" not in out, out
    assert fetched.runs == [] and audited == []


async def test_a_live_call_past_the_fresh_deadline_answers_deadline_in_time(
    fetched: Fetched, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an upstream that does not answer holds the fresh read past the fetch's
    fresh deadline and a short unwind, or when the read answers other than `deadline`
    beside the record."""
    from server.knowledge.app import entity_fresh
    from server.live.app import engines
    from server.settings import settings

    timeout_s = 1.0
    monkeypatch.setattr(settings, "knowledge_live_search_timeout_s", timeout_s)

    async def stalled(*_: Any, **__: Any) -> Any:
        await asyncio.sleep(30)
        raise AssertionError("the leg outlived the fetch's fresh deadline")

    stuck = dataclasses.replace(engines.ENGINES["clickhouse"], runner=stalled)
    monkeypatch.setitem(engines.ENGINES, "clickhouse", stuck)
    took: list[float] = []
    real = entity_fresh.run_entity_fresh

    async def timed(*args: Any, **kw: Any) -> Any:
        began = time.monotonic()
        try:
            return await real(*args, **kw)
        finally:
            took.append(time.monotonic() - began)

    monkeypatch.setattr(entity_fresh, "run_entity_fresh", timed)
    out = await fetched.get(fetched.both, ADDRESS, fresh=True)

    assert (out["found"], out["entity_record"]["live"]) == (True, LIVE), out
    assert out["fresh_unavailable"] == "deadline" and "fresh" not in out, out
    [elapsed] = took
    assert elapsed <= timeout_s + 0.25, elapsed


async def test_an_agent_follows_a_mention_to_the_entitys_live_state(fetched: Fetched) -> None:
    """On the listing a coding-agent plugin opts into, a reader of both namespaces: the
    item's mention resolves to the record, with its live call and no run; a fresh fetch of
    the record reads its current state; and the source's other operation, run with the
    call's parameters, answers its rows. Fails when the mention does not resolve, a step
    serves other rows, or the source runs other than once in each of the last two steps."""

    async def tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        answer = await _catalog.mcp(
            fetched.client, fetched.both, name, arguments, "?toolset=coding+context"
        )
        return dict(_plain(answer))

    links = {"relations": ["mentions"], "authority": "all"}
    seen = await tool("loom_fetch", {"namespace": PUB, "source_uri": ITEM, "links": links})
    [end] = [n for n in seen["graph"]["nodes"] if n["address"] == ADDRESS]
    assert (end["state"], end["live"]) == ("live", LIVE), end
    assert fetched.runs == []

    read = await tool("loom_fetch", {"namespace": PUB, "source_uri": ADDRESS, "fresh": True})
    live = read["entity_record"]["live"]
    assert (live, read["entity_record"]["namespace"]) == (LIVE, CAT), read
    [row] = read["fresh"]["rows"]
    assert row["service"] == KEY and int(row["n"]) == API_ROWS, read["fresh"]

    op = f"{read['entity_record']['namespace']}/{live['registration']}/{FIRST}"
    queried = await tool("loom_query", {"calls": [{"op": op, "params": live["params"]}]})
    [call] = queried["calls"]
    assert call["status"] == "ok", call
    [row] = call["rows"]
    assert row["service"] == KEY and int(row["first"]) == API_FIRST, call
    assert _ran(fetched) == [(OPERATION, ADDRESS), (FIRST, "")]
