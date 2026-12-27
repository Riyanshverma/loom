# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""The evidence pack's residency and upstream hosts against a live server: the residency
file is the same bytes in two orgs' packs, a statement row first and then the stores,
endpoints and trace destinations the deployment's settings name, each host alone, never a
URL's user, path or query; an org's governance file names its own source with its kind's API host,
and nothing of another org's source; and, on the server in this process, a live
registration's host is named to its namespace's admin alone, as `live.source.list` shows
it."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.clients import gdrive
from server.insights.domain.compliance import Window, host_of
from tests.integration._live_targets import LiveTargets, live_targets  # noqa: F401
from tests.integration._resources import past_rate_limit, unique_org
from tests.integration._sources import seed_source
from tests.integration.fixtures_live import (  # noqa: F401 — fixtures named in signatures
    NAME,
    NAMESPACE,
    admin_token,
    live_app,
    registered,
)
from tests.integration.test_compliance_export import (  # noqa: F401 — fixtures named in signatures
    ORG,
    SHAPE_ORG,
    _export,
    _rows,
    _window,
    audit_key,
    org_shape,
    tokens,
)


def test_the_residency_file_is_the_same_in_every_orgs_pack(
    control_plane_url: str, org_shape: dict[str, str], tokens: dict[str, str], tmp_path: Path
) -> None:
    files = []
    for org, token in ((SHAPE_ORG, org_shape["org_admin"]), (ORG, tokens["org_admin"])):
        body = {"org": org, "sections": ["residency"], **_window(1)}
        out = tmp_path / org
        out.mkdir()
        _, pack = _export(control_plane_url, token, body, out)
        files.append(pack["residency.jsonl"])
    assert files[0] == files[1]
    rows = _rows(files[0])
    assert rows[0]["kind"] == "statement"
    assert {r["kind"] for r in rows[1:]} <= {"provider", "store", "telemetry"}
    for row in rows[1:]:
        assert row["setting"] and set(row) - {"kind", "setting"} in ({"host"}, {"region"}), row
        assert not any(c in row.get("host", "") for c in "/@?:"), row
    assert any(r["setting"] == "ch_host" for r in rows[1:])


def test_an_orgs_governance_names_its_own_source_and_its_kinds_api_host(
    control_plane_url: str, org_shape: dict[str, str], ch_client: Any, tmp_path: Path
) -> None:
    """A source registered on the org's collection is listed under the collection with
    its kind's API host as its upstream; a source another org registered at the same time
    appears in no file of the pack."""
    name, elsewhere = f"decks-{uuid.uuid4().hex[:8]}", f"decks-{uuid.uuid4().hex[:8]}"
    seed_source(ch_client, SHAPE_ORG, org_shape["c1"], name)
    seed_source(ch_client, unique_org("evidence-elsewhere"), "team", elsewhere)
    body = {"org": SHAPE_ORG, "sections": ["governance"], **_window(1)}
    _, files = _export(control_plane_url, org_shape["org_admin"], body, tmp_path)
    [row] = [r for r in _rows(files["governance.jsonl"]) if r.get("name") == name]
    assert (row["namespace"], row["kind"], row["upstream_host"]) == (
        org_shape["c1"],
        "gdrive",
        host_of(gdrive.ORIGIN),
    )
    assert "held_by" not in row
    assert not any(elsewhere.encode() in data for data in files.values())


async def _governance_row(token: str, org: str, name: str) -> dict[str, Any]:
    """The governance file's row of source `name`, as the pack's reader reads it for the
    caller `token` names."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import verify_token
    from server.insights.app.compliance_sections import READERS

    window = Window(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC))
    set_current_auth(verify_token(token))
    try:
        pages = [page async for page in READERS["governance"].pages(org, window)]
    finally:
        set_current_auth(None)
    [row] = [r for page in pages for r in page if r.get("name") == name]
    return row


@pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user")
async def test_a_live_registrations_host_is_named_to_its_namespaces_admin_alone(
    live_app: httpx.AsyncClient, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    """A live source registered and approved on a namespace: its admin's governance row
    names the host `live.source.list` shows that admin; an org admin whose token's write
    claim leaves the namespace out, so who is no admin of it, gets the row without
    `upstream_host`, as the listing withholds the host from it."""
    from server.auth.jwt import mint_token

    org = unique_org("evidence-live")
    admin = admin_token(mint_test_token, org)
    registration = await past_rate_limit(
        lambda: live_app.post(
            "/v1/namespace.register",
            json={"org": org, "namespace": NAMESPACE, "owner_email": ""},
            headers={"Authorization": f"Bearer {admin}"},
            timeout=60.0,
        )
    )
    assert registration.status_code == 200, registration.text[:800]
    source = await registered(
        live_app, admin, org, NAMESPACE, name=NAME, spec="spec_parity.json", targets=live_targets
    )
    assert source["host"]
    auditor = mint_token(
        subject="auditor@example.com",
        org=org,
        namespaces=["personal"],
        roles=["org_admin"],
        write_namespaces=["personal"],
        is_service_account=False,
        ttl_seconds=600,
    )

    own = await _governance_row(admin, org, NAME)
    assert (own["namespace"], own["upstream_host"]) == (NAMESPACE, host_of(source["host"]))
    other = await _governance_row(auditor, org, NAME)
    assert other["namespace"] == NAMESPACE
    assert "upstream_host" not in other
