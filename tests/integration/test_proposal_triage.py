"""`memory.proposals` reads one pending proposal by its key, with who proposed it."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

import httpx

from server.memory.domain.proposal_advice import REASON_TITLES
from tests.integration._eventually import eventually
from tests.integration._resources import minted_identity


async def test_a_proposal_is_read_by_key_with_its_proposer(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    who = minted_identity(mint_test_token, "proposal-triage")
    scope = {"org": who["org"], "namespace": who["namespace"]}
    headers = {"Authorization": f"Bearer {who['token']}"}

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as client:

        async def post(op: str, body: dict[str, Any]) -> dict[str, Any]:
            r = await client.post(f"/v1/{op}", json=body, headers=headers)
            assert r.status_code == 200, r.text
            answer: dict[str, Any] = r.json()
            return answer

        async def propose(key: str, value: str) -> dict[str, Any]:
            wrote = await post(
                "memory.set",
                {
                    **scope,
                    "agent": "release-bot",
                    "memory_key": key,
                    "value": value,
                    "tags": ["triage"],
                    "labels": [],
                    "proposed": True,
                },
            )
            assert wrote["status"] == "proposed", wrote
            return wrote

        asked = await propose("deploy_window", "Deploys run on Tuesday mornings before ten")
        await propose("standup_time", "The weekly planning call starts at half past nine")

        async def both_listed() -> bool:
            counted = await post("memory.proposals", {**scope, "count_only": True})
            return bool(counted["total"] == 2)

        # Under the Postgres authority a proposal is listed once its write is published.
        # Under the ClickHouse authority the write stored it, and the listing is read once.
        if (await client.get("/v1/health")).json()["storage_authority"] == "postgres":
            await eventually(both_listed, description="the two proposals listed")

        both = await post("memory.proposals", scope)
        assert sorted(p["memory_key"] for p in both["proposals"]) == [
            "deploy_window",
            "standup_time",
        ]

        listed = await post("memory.proposals", {**scope, "memory_keys": ["deploy_window"]})
        assert listed["total"] == 1
        [row] = listed["proposals"]
        whole = await post("memory.get_by_id", {"org": who["org"], "memory_id": asked["memory_id"]})
        assert whole["found"] and whole["actor"] == f"process:{who['subject']}"
        assert whole["value"] == "Deploys run on Tuesday mornings before ten"
        assert datetime.fromisoformat(row.pop("created_at")) == datetime.fromisoformat(
            whole["created_at"]
        ).replace(tzinfo=None, microsecond=0)
        assert row == {
            "memory_key": "deploy_window",
            "memory_id": asked["memory_id"],
            "version_text": str(asked["version"]),
            "content_sha256": asked["content_sha256"],
            "agent": "release-bot",
            "actor": whole["actor"],
            "memory_type": whole["memory_type"],
            # The preview is cut from the value as stored, which is JSON.
            "value_preview": json.dumps(whole["value"]),
            "sensitivity": whole["sensitivity"],
            "tags": ["triage"],
            "graded_passes": 0,
            "graded_fails": 0,
            "last_graded_at": "",
            # No graded run relied on the key before this text was written.
            "graded_set_aside": 0,
            "used_count": 0,
            "harm_count": 0,
            "ready": "",
            "conflict_with": [],
            # No graded run relied on it; the title comes from the server's table of reasons.
            "advice": "",
            "advice_reasons": [{"code": "untested", "title": REASON_TITLES["untested"]}],
            # No regression suite covers the key.
            "checks": None,
            # Written into the namespace, not copied into it.
            "copied_from": "",
            "source_class": "",
            "copy_rule": "",
            # It cites no document.
            "citation_check": None,
            # Its write carried no trace, so there is no source to look up.
            "source": {
                "source_class": "asserted",
                "kind": "manual",
                "refs": [],
                "state": "not_recorded",
            },
            # The other proposal holds another text.
            "same_text_keys": [],
            "same_text_total": 0,
            # The call did not ask for mine, so no keep's tags are served.
            "kept_tags": [],
            # Said once. It is no session memory and contradicts no row, so a keep of it
            # replaces and flags nothing.
            "seen_count": 1,
            "replaces": [],
            "replaces_total": 0,
            "flagged_total": 0,
            # The call did not ask for mine, so none is expiring.
            "expiring": False,
            # Its tags name no role and no coding client, and it is no decision record, so
            # it carries no stage and prints no label.
            "said_by": "",
            "stage": "",
            "label": "",
        }

        counted = await post(
            "memory.proposals", {**scope, "memory_keys": ["deploy_window"], "count_only": True}
        )
        assert counted["total"] == 1 and counted["proposals"] == []
