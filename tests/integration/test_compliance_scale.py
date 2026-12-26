# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""The evidence pack's access sections against a live server: activity in
another org, its namespaces, grants and a bot with a key (a credential) made between two
exports, leaves every file of a platform admin's pack the same bytes, its manifest too but
for `created_at`."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from tests.integration._eventually import acl_change_adopted
from tests.integration._resources import unique_org
from tests.integration.test_compliance_export import (  # noqa: F401 — fixtures named in signatures
    SHAPE_ORG,
    Mint,
    _export,
    _post,
    audit_key,
    org_shape,
)

ACCESS = ["grants", "bots", "credentials", "governance", "residency"]


def _undated(files: dict[str, bytes]) -> dict[str, Any]:
    manifest = {k: v for k, v in json.loads(files["manifest.json"]).items() if k != "created_at"}
    rest = {name: data for name, data in files.items() if not name.startswith("manifest.")}
    return {**rest, "manifest.json": manifest}


def test_another_orgs_activity_leaves_every_file_the_same(
    control_plane_url: str, org_shape: dict[str, str], mint_test_token: Mint, tmp_path: Path
) -> None:
    # A future cutoff moves with each export. The access sections list current state.
    until = datetime.now(UTC)
    body = {
        "org": SHAPE_ORG,
        "sections": ACCESS,
        "since": (until - timedelta(days=1)).isoformat(),
        "until": until.isoformat(),
    }
    (tmp_path / "before").mkdir()
    _, before = _export(control_plane_url, org_shape["platform"], body, tmp_path / "before")
    other = unique_org("evidence-busy")
    owner = mint_test_token(
        org=other, roles=["writer", "admin", "org_admin"], subject="busy-owner@example.com"
    )
    namespaces = [f"col-busy-{i}-{uuid.uuid4().hex[:6]}" for i in range(5)]
    for namespace in namespaces:
        for op, sent in (
            ("collection.create", {"namespace": namespace}),
            (
                "grants.create",
                {"namespace": namespace, "subject": "busy@example.com", "role": "viewer"},
            ),
        ):
            made = _post(control_plane_url, owner, f"/v1/{op}", {"org": other, **sent})
            assert made.status_code == 200, (op, made.text)
    # A bot with a key: `credentials.list` lists its key, and `bots.list` the bot.
    operator = mint_test_token(
        org="*",
        namespaces=["*"],
        roles=["platform_admin"],
        subject="busy-ops@example.com",
        is_service_account=False,
    )
    bot = {
        "name": f"b{uuid.uuid4().hex[:8]}",
        "org": other,
        "namespace_roles": [f"{namespaces[0]}=viewer"],
        "generate_key": True,
    }
    made = _post(control_plane_url, operator, "/v1/admin/bots.create", bot)
    assert made.status_code == 200, made.text
    acl_change_adopted()
    (tmp_path / "after").mkdir()
    _, after = _export(control_plane_url, org_shape["platform"], body, tmp_path / "after")
    assert _undated(after) == _undated(before)
    assert not any(other.encode() in data for data in after.values())
