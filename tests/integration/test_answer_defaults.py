"""A namespace's default answer set decides what an answer reads when its request names no
namespaces, against a live server with auth on and the assistant on its offline provider.

An org admin stores a default set on `docs` that names `docs` itself, a namespace the
asker reads and one it does not. The set is stored without `docs`; the asker's
`namespace.get` serves only the member it reads, and the admin's the whole set. An answer
with no `namespaces` reads `docs` and the readable member and counts the other as unread;
`namespaces: []` reads `docs` alone, and so does an answer after the set is cleared.

The test asks questions, so it runs only where `LOOM_TEST_ASSISTANT_OFFLINE=1` states that
the server answers with its offline provider (`LOOM_ASSISTANT_PROVIDER=fake`).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration._eventually import acl_change_adopted_async
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.asyncio

OFFLINE_SWITCH = "LOOM_TEST_ASSISTANT_OFFLINE"
# Longer than the longest an answer may run (`assistant_answer_ttl_s`, at most 3600 s):
# the assistant refuses a token that would expire before its answer could.
TOKEN_TTL_S = 2 * 3600


async def test_an_answer_naming_no_namespaces_reads_the_default_set_within_the_askers_reach(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    if os.environ.get(OFFLINE_SWITCH) != "1":
        pytest.skip(
            f"asks the assistant a question: set {OFFLINE_SWITCH}=1 for a server whose "
            "assistant answers with its offline provider (LOOM_ASSISTANT_PROVIDER=fake)"
        )
    org, tag = unique_org("answer-defaults"), uuid.uuid4().hex[:6]
    docs, public, restricted = f"docs-{tag}", f"docs-public-{tag}", f"docs-restricted-{tag}"
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"], subject="ops")
    asker = mint_test_token(
        org=org,
        namespaces=[docs, public],
        roles=["viewer"],
        subject="asker",
        ttl_seconds=TOKEN_TTL_S,
    )
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=180.0) as client:

        async def ok(op: str, body: dict[str, Any], as_: str) -> dict[str, Any]:
            headers = {"Authorization": f"Bearer {as_}"}
            r = await past_rate_limit(
                lambda: client.post(f"/v1/{op}", json={"org": org, **body}, headers=headers)
            )
            assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
            return dict(r.json())

        async def read(namespaces: list[str] | None) -> tuple[list[str], int]:
            body: dict[str, Any] = {"namespace": docs, "question": "When do deploys freeze?"}
            if namespaces is not None:
                body["namespaces"] = namespaces
            answer = await ok("assistant.ask", body, asker)
            return answer["namespaces_read"], answer["namespaces_unread_count"]

        def register(defaults: list[str]) -> dict[str, Any]:
            return {
                "namespace": docs,
                "owner_email": "ops",  # the admin's subject
                "assistant_default_namespaces": defaults,
            }

        # An answer reads under a token delegated from its asker's, which is capped by the
        # asker's grants.
        for ns in (docs, public):
            await ok(
                "grants.create", {"namespace": ns, "subject": "asker", "role": "viewer"}, admin
            )
        written = await ok("namespace.register", register([docs, public, restricted]), admin)
        assert "assistant_default_namespaces" not in (written.get("ignored_args") or [])
        await acl_change_adopted_async()

        seen = await ok("namespace.get", {"namespace": docs}, asker)
        assert seen["assistant_default_namespaces"] == [public]
        assert seen["assistant_max_namespaces"] >= 3
        whole = await ok("namespace.get", {"namespace": docs}, admin)
        assert whole["assistant_default_namespaces"] == [public, restricted]

        assert await read(None) == ([docs, public], 1)
        assert await read([]) == ([docs], 0)
        # A list sent reads that list; the default is not read beside it.
        assert await read([restricted]) == ([docs], 1)

        await ok("namespace.register", register([]), admin)
        assert (await ok("namespace.get", {"namespace": docs}, admin))[
            "assistant_default_namespaces"
        ] == []
        assert await read(None) == ([docs], 0)
