"""`knowledge.get` with `links` against a running server and its ClickHouse: HTTP, MCP
and the Python SDK answer one graph for one read; a walk reads an issue, the change that
fixes it and that change's backports hop by hop; a node with more links than a walk
expands is listed as a hub and not walked through, and its `next` walks on from it; a
read of several items lists each once, the link between two of them once; and a read
`as_of` a time serves the links as they stood then, a retracted one included.

The link rows are inserted as the link writer stores them (`tests/integration/_links.py`).
Skips without LOOM_BASE_URL and LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.core.datetimes import naive_utc_now_ms
from server.transport import lean_results
from tests.integration._links import HUB_DEGREE, LinkOrg, hops
from tests.integration._resources import past_rate_limit_sync

pytestmark = pytest.mark.usefixtures("ch_target_required")

ISSUE, FIX = "kb://issues/101.md", "kb://changes/7.md"
BACKPORTS = ("kb://changes/8.md", "kb://changes/9.md")


@pytest.fixture
def chain(control_plane_url: str, mint_test_token: Any, ch_client: Any) -> LinkOrg:
    """An issue, the change that fixes it, and two backports of the change, in `pub`."""
    o = LinkOrg(control_plane_url, mint_test_token, ch_client, "links")
    o.docs(o.pub, [ISSUE, FIX, *BACKPORTS])
    o.links(o.pub, [(FIX, ISSUE), *((b, FIX) for b in BACKPORTS)])
    return o


def _sorted(graph: dict[str, Any]) -> str:
    """`graph` as JSON, its nodes and edges in one order whatever order they came in."""
    nodes = sorted(json.dumps(n, sort_keys=True) for n in graph["nodes"])
    edges = sorted(json.dumps(e, sort_keys=True) for e in graph["edges"])
    return json.dumps({**graph, "nodes": nodes, "edges": edges}, sort_keys=True)


def _mcp_fetch(url: str, token: str, arguments: dict[str, Any]) -> dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Mcp-Session-Id": uuid.uuid4().hex,
        "Accept": "application/json, text/event-stream",
    }
    params = {"name": "loom_fetch", "arguments": arguments}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    r = past_rate_limit_sync(
        lambda: httpx.post(f"{url}/mcp?toolset=context", json=body, headers=headers, timeout=60)
    )
    assert r.status_code == 200, r.text[:400]
    result = r.json()["result"]
    assert result["isError"] is False, result
    return dict(result["structuredContent"])


async def _sdk_get(o: LinkOrg, token: str, uri: str, links: dict[str, Any]) -> dict[str, Any]:
    from loom import Agent

    async with Agent(org=o.org, namespace=o.pub, agent="links", base_url=o.url, api_key=token) as a:
        answer = await a.knowledge.get(uri, links=links)
    assert answer is not None
    return answer


def test_http_mcp_and_the_sdk_answer_one_graph(chain: LinkOrg) -> None:
    reader = chain.reader(chain.pub)
    arguments = {"namespace": chain.pub, "source_uri": ISSUE, "links": {"depth": 2}}

    answer = chain.get(reader, ISSUE, depth=2)
    http = answer["graph"]
    mcp = _mcp_fetch(chain.url, reader, arguments)["graph"]
    sdk = asyncio.run(_sdk_get(chain, reader, ISSUE, {"depth": 2}))["graph"]

    # MCP answers the lean shape, which leaves out an edge's empty attributes and validity.
    lean = lean_results.mcp_op_result("knowledge.get", answer, arguments, None, toolset="context")
    assert _sorted(mcp) == _sorted(lean["graph"])
    assert hops(mcp) == hops(http)
    assert _sorted(sdk) == _sorted(http)
    assert hops(http) == {ISSUE: 0, FIX: 1, BACKPORTS[0]: 2, BACKPORTS[1]: 2}


def test_a_walk_reads_the_chain_hop_by_hop(chain: LinkOrg) -> None:
    reader = chain.reader(chain.pub)

    one = chain.get(reader, ISSUE)["graph"]
    two = chain.get(reader, ISSUE, depth=2)["graph"]

    assert hops(one) == {ISSUE: 0, FIX: 1}
    assert [(e["from"], e["to"], e["hop"]) for e in one["edges"]] == [(FIX, ISSUE, 1)]
    assert {(e["from"], e["to"], e["hop"]) for e in two["edges"]} == {
        (FIX, ISSUE, 1),
        *((b, FIX, 2) for b in BACKPORTS),
    }
    fix = next(n for n in two["nodes"] if n["address"] == FIX)
    assert fix["degree"] == 3 and fix["namespace"] == chain.pub and fix["state"] == "live"


def test_a_hub_is_listed_and_not_walked_through(chain: LinkOrg) -> None:
    hub = "kb://boards/release.md"
    leaves = [f"kb://tasks/{i}.md" for i in range(HUB_DEGREE + 10)]
    chain.docs(chain.pub, [hub, *leaves])
    chain.links(chain.pub, [(ISSUE, hub), *((leaf, hub) for leaf in leaves)])
    reader = chain.reader(chain.pub)

    graph = chain.get(reader, ISSUE, depth=2)["graph"]

    listed = next(n for n in graph["nodes"] if n["address"] == hub)
    assert listed["hop"] == 1 and listed["hub"] is True
    assert not set(hops(graph)) & set(leaves)
    # The hub's own `next` walks on from it.
    nxt = listed["cut"]["next"]
    r = chain.post(reader, nxt["op"], **nxt["arguments"])
    assert r.status_code == 200, r.text[:400]
    walked = r.json()["graph"]
    assert hops(walked)[hub] == 0
    assert set(hops(walked)) & set(leaves)


def test_a_read_of_several_items_lists_each_and_their_link_once(chain: LinkOrg) -> None:
    reader = chain.reader(chain.pub)

    answer = chain.get_many(reader, [(chain.pub, ISSUE), (chain.pub, FIX)])

    assert [i["found"] for i in answer["items"]] == [True, True]
    graph = answer["graph"]
    assert hops(graph) == {ISSUE: 0, FIX: 0, BACKPORTS[0]: 1, BACKPORTS[1]: 1}
    between = [e for e in graph["edges"] if {e["from"], e["to"]} == {ISSUE, FIX}]
    assert [e["hop"] for e in between] == [1]


def test_a_read_as_of_a_time_serves_the_links_that_stood_then(chain: LinkOrg) -> None:
    old = "kb://changes/6.md"
    chain.docs(chain.pub, [old])
    stated = naive_utc_now_ms() - timedelta(hours=2)
    chain.link(chain.pub, FIX, old, asserted_at=stated)
    chain.link(chain.pub, FIX, old, asserted_at=stated, removed_at=stated + timedelta(hours=1))
    reader = chain.reader(chain.pub)

    def at(ago: timedelta) -> dict[str, int]:
        when = (datetime.now(UTC) - ago).isoformat()
        return hops(chain.get(reader, FIX, as_of=when)["graph"])

    assert hops(chain.get(reader, FIX)["graph"]) == {
        FIX: 0,
        ISSUE: 1,
        **dict.fromkeys(BACKPORTS, 1),
    }
    assert at(timedelta(minutes=90)) == {FIX: 0, old: 1}
    assert at(timedelta(hours=3)) == {FIX: 0}
