"""ops.incidents over the transport against the real store: the caller org's failing
document sources, with the repositories a failing one could not read, and its sources
with a channel waiting too long for its notice, read from their sync states, and nothing
of another org's; under auth,
nothing for a member and no collection the caller holds no grant for; and the org's
objectives from the SLI rollup on a ClickHouse-only server, none under the Postgres
authority; and, in this process, a rate limiter that raises while `ratelimit_on_error`
admits the call, listed as an `admission` entry that names no org or namespace."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio

from tests.integration import _in_process
from tests.integration._resources import unique_org
from tests.integration._sources import seed_source

NS = "team-incidents"
BOARD = "col-board"


def _sync_state(
    ch: Any, org: str, name: str, status: str, synced_at: str, ns: str = NS, **more: Any
) -> None:
    detail = json.dumps({"status": status, "last_synced_at": synced_at, **more}, sort_keys=True)
    ch.insert(
        "loom.code_index_state",
        [[org, ns, f"knowledge_source:{name}", detail]],
        column_names=["org", "namespace", "state_key", "detail"],
    )


def _sources(url: str, org: str, token: str) -> dict[str, Any]:
    resp = httpx.post(
        f"{url}/v1/ops.incidents",
        json={"org": org},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["sources"]


def test_the_answer_lists_the_callers_failing_sources_only(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    org, other = unique_org("incidents"), unique_org("incidents")
    for each in (org, other):
        for name in ("decks", "notes", "wiki"):
            seed_source(ch_client, each, NS, name)
    # The repositories its turns could not read are named with it.
    _sync_state(
        ch_client,
        org,
        "decks",
        "credential_invalid",
        "2026-01-02T00:00:00+00:00",
        no_access=["acme/api"],
    )
    _sync_state(ch_client, org, "wiki", "rate_limited", "2026-01-03T00:00:00+00:00")
    # A channel has waited for its notice since long before the incident bound.
    oldest = {"id": "C0123API0", "name": "eng-api", "since": "2026-01-01T00:00:00+00:00"}
    _sync_state(
        ch_client, org, "notes", "ok", "2026-01-04T00:00:00+00:00", follow_pending_oldest=oldest
    )
    _sync_state(
        ch_client,
        other,
        "notes",
        "failed",
        "2026-01-05T00:00:00+00:00",
        follow_pending_oldest=oldest,
    )
    admin = mint_test_token(org=org, roles=["org_admin"], subject="incidents-admin")

    assert _sources(control_plane_url, org, admin) == {
        "failing": 2,
        "sample": [
            {"namespace": NS, "name": "wiki", "status": "rate_limited", "no_access": []},
            {
                "namespace": NS,
                "name": "decks",
                "status": "credential_invalid",
                "no_access": ["acme/api"],
            },
        ],
        "notice_waiting": 1,
        "notice_waiting_sample": [
            {
                "namespace": NS,
                "name": "notes",
                "channel_id": "C0123API0",
                "channel_name": "eng-api",
                "waiting_since": "2026-01-01T00:00:00+00:00",
                "status": "source_notice_waiting",
            }
        ],
        "catalogues_held": 0,
        "catalogues_held_sample": [],
        "read": "read",
    }


def test_a_member_reads_none_and_an_ungranted_collection_is_left_out(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    if httpx.post(f"{control_plane_url}/v1/ops.incidents", json={}, timeout=30).status_code != 401:
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    org = unique_org("incidents")
    seed_source(ch_client, org, NS, "wiki")
    seed_source(ch_client, org, BOARD, "minutes")
    _sync_state(ch_client, org, "wiki", "failed", "2026-01-02T00:00:00+00:00")
    _sync_state(ch_client, org, "minutes", "failed", "2026-01-03T00:00:00+00:00", ns=BOARD)
    admin = mint_test_token(org=org, roles=["org_admin"], subject="incidents-admin")
    member = mint_test_token(org=org, roles=["viewer"], subject="incidents-member")

    # An org admin reaches a collection only through a grant, and holds none on the board.
    assert _sources(control_plane_url, org, admin) == {
        "failing": 1,
        "sample": [{"namespace": NS, "name": "wiki", "status": "failed", "no_access": []}],
        "notice_waiting": 0,
        "notice_waiting_sample": [],
        "catalogues_held": 0,
        "catalogues_held_sample": [],
        "read": "read",
    }
    assert _sources(control_plane_url, org, member) == {
        "failing": 0,
        "sample": [],
        "notice_waiting": 0,
        "notice_waiting_sample": [],
        "catalogues_held": 0,
        "catalogues_held_sample": [],
        "read": "not_permitted",
    }


def test_the_answer_reports_the_orgs_objectives_on_a_clickhouse_only_server(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    org = unique_org("incidents")
    authority = httpx.get(f"{control_plane_url}/v1/health", timeout=30).json()["storage_authority"]
    # 100 write calls a minute for 70 minutes: 2 failed on the server, 20 of the 98 ok
    # ones over their budget.
    ch_client.command(
        "INSERT INTO loom_telemetry.sli_minute (minute, slo_class, operation, transport, "
        "traffic_class, org, requests, server_errors, client_errors, slow) "
        "SELECT toStartOfMinute(now() - toIntervalMinute(number)), 'write', 'memory.set', "
        "'http', 'agent', {org:String}, 100, 2, 0, 20 FROM numbers(71)",
        parameters={"org": org},
    )
    admin = mint_test_token(org=org, roles=["org_admin"], subject="incidents-admin")

    resp = httpx.post(
        f"{control_plane_url}/v1/ops.incidents",
        json={"org": org},
        headers={"Authorization": f"Bearer {admin}"},
        timeout=30.0,
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["requests"] == "read"
    assert not [i for i in body["incidents"] if i["kind"] == "requests"]
    if authority == "postgres":
        assert body["objectives"] is None
        return
    faults, write = body["objectives"]
    # A minute can turn between the insert and the read: 60 or 61 minutes in the hour.
    minutes = faults["calls"] // 100
    assert minutes in (60, 61)
    assert faults == {
        "objective": "server_faults",
        "slo_class": "",
        "calls": minutes * 100,
        "missed": minutes * 2,
        "burn": 20.0,
        "state": "fast_burn",
    }
    assert write == {
        "objective": "latency",
        "slo_class": "write",
        "calls": minutes * 98,
        "missed": minutes * 20,
        "burn": 20.41,
        "state": "fast_burn",
    }


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    """The real operations, gates and handlers on a server that requires a token, in this
    process, beside this process's ClickHouse client, with no limiter error recorded."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.auth import revocation
    from server.auth.context import set_current_auth
    from server.core import limiter_errors
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport.request_scope import HTTPApplication

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(limiter_errors, "_gates", {})
    monkeypatch.setattr(limiter_errors, "_totals", {})
    async with _in_process.stores():
        await revocation.refresh()
        app = HTTPApplication()
        http_transport.attach(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    set_current_auth(None)


@pytest.mark.asyncio
async def test_a_limiter_that_raises_under_admit_is_listed_with_no_tenant(
    served: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, mint_test_token: Any
) -> None:
    from server.core.ratelimit import get_limiter
    from server.settings import settings

    def _boom(*_a: Any, **_k: Any) -> Any:
        raise OSError("bucket table unreadable")

    org = unique_org("incidents")
    monkeypatch.setattr(settings, "ratelimit_on_error", "admit")
    monkeypatch.setattr(get_limiter(), "check_caller", _boom)
    monkeypatch.setattr(get_limiter(), "check", _boom)
    admin = mint_test_token(org=org, roles=["org_admin"], subject="incidents-admin")

    # The call's own early charge raises, is admitted, and the answer lists it: a call
    # that names no namespace draws no namespace tier.
    resp = await served.post(
        "/v1/ops.incidents", json={"org": org}, headers={"Authorization": f"Bearer {admin}"}
    )

    assert resp.status_code == 200, resp.text
    found = [i for i in resp.json()["incidents"] if i["kind"] == "admission"]
    assert [(i["subject"], i["severity"], i["detail"]) for i in found] == [
        ("early", "error", "rate limiter failed: 1 admitted, 0 refused (admit); last OSError")
    ]
    assert org not in json.dumps(found) and NS not in json.dumps(found)
