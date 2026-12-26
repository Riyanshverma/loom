# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""Adding a source leaves every MCP tool listing unchanged, on the test's own ClickHouse,
through the real HTTP router and MCP endpoint in this process on a server that requires a
token (`tests/integration/_archived.py`): `tools/list` of each toolset, with and without the
code tools, before and after `knowledge.source.add` of a source whose name no other text
holds, compared byte for byte. The index refresh the add starts lines the source,
`knowledge.catalog` answers its card, and `search.query` for its name answers it first in
the `catalog` section; no listing holds the source's name or the description of any source
of the org."""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest

from tests.integration._archived import post, served, token  # noqa: F401 — fixture reuse
from tests.integration._resources import unique_org

NAME = "zq-ledger-7f3a"
DESCRIPTION = "Holds the ledger team's month-end close notes. Dates are when a page was edited."
TOOLSETS = (
    "core",
    "coding",
    "atomic",
    "tasks",
    "tracker",
    "readonly",
    "assistant",
    "all",
    "coding+tracker",
)


async def _listings(client: Any, bearer: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    """The body of `tools/list` for each toolset, with and without the code tools."""
    from server.settings import settings

    out: dict[str, bytes] = {}
    for code in (False, True):
        monkeypatch.setattr(settings, "mcp_code_tools", code)
        for toolset in TOOLSETS:
            r = await client.post(
                f"/mcp?toolset={toolset}",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                headers={
                    "Authorization": f"Bearer {bearer}",
                    "Accept": "application/json, text/event-stream",
                    "Mcp-Session-Id": uuid.uuid4().hex,
                },
                timeout=60.0,
            )
            assert r.status_code == 200 and "error" not in r.json(), r.text[:300]
            assert r.json()["result"]["tools"], toolset
            out[f"{toolset} code={code}"] = r.content
    return out


async def test_adding_a_source_leaves_every_listing_byte_identical(
    served: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import background
    from server.core.ch import own_write_reads
    from server.knowledge.app import source_probes
    from server.knowledge.store import catalog as catalog_store

    monkeypatch.setattr(
        source_probes, "probe", AsyncMock(return_value=source_probes.Probe(documents=0, items=[]))
    )
    org, ns = unique_org("catalog-listing"), f"ledger-{uuid.uuid4().hex[:6]}"
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    viewer = token(mint_test_token, org, [ns], "viewer")
    r = await post(
        served,
        admin,
        "namespace.register",
        {"org": org, "namespace": ns, "owner_email": "test-suite"},  # the admin's subject
    )
    assert r.status_code == 200, r.text[:300]
    before = await _listings(served, viewer, monkeypatch)

    added = await post(
        served,
        admin,
        "knowledge.source.add",
        {
            "org": org,
            "namespace": ns,
            "name": NAME,
            "kind": "notion",
            "items": [{"type": "page", "id": str(uuid.uuid4())}],
            "credential": "read-only-source-credential",
            "description": DESCRIPTION,
        },
    )
    assert added.status_code == 200, added.text[:300]
    # The index refresh the add started beside its answer.
    assert await background.drain_task_sets(timeout_s=60)
    with own_write_reads():
        index, _ = await catalog_store.read_index(org, ns)
    assert [(key, entry.removed) for key, entry in index.items()] == [(("source", NAME), False)]

    listed = await post(served, viewer, "knowledge.catalog", {"org": org, "namespace": ns})
    assert listed.status_code == 200, listed.text[:300]
    assert [card["name"] for card in listed.json()["sources"]] == [NAME]
    found = await post(served, viewer, "search.query", {"org": org, "namespace": ns, "query": NAME})
    assert found.status_code == 200, found.text[:300]
    first = found.json()["catalog"]["results"][0]
    assert (first["type"], first["name"], first["namespace"]) == ("source", NAME, ns)

    after = await _listings(served, viewer, monkeypatch)
    assert after == before
    for body in after.values():
        assert NAME.encode() not in body and DESCRIPTION.encode() not in body
