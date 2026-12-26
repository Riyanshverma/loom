"""The first mirror a deployment makes sets its session-protection latch, so from then on
a client that does not declare session protection is refused session content, whatever
`LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` says (docs/architecture/document-sources.md,
The session rule). The case needs a server whose latch is absent and leaves it set: CI
runs it, under each storage authority, on a database that holds no mirror, after the
other cases that need the latch absent and before any case that makes a mirror, and
fails there when it finds the latch set. Its requests declare nothing unless they name
the header themselves (`_session_protection`).
"""

from __future__ import annotations

import os
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org
from tests.integration._session_protection import HEADER, UNDECLARED

pytestmark = [pytest.mark.usefixtures("ch_target_required"), pytest.mark.undeclared]


async def _mirror(org: str, namespace: str) -> tuple[str, bool]:
    """The namespace's mirror, made in-process as a mirrored source's first turn makes it,
    and whether the latch then reads as set in the store of the run's storage authority
    (the KeeperMap table, or the Postgres row under the Postgres authority)."""
    from server.core import pg
    from server.core.ch import get_client
    from server.knowledge.app.mirrors import ensure_mirror
    from server.knowledge.store import mirror_latch

    async def current() -> None:
        return None

    ch = get_client()
    try:
        await ch.connect()
        mirror = await ensure_mirror(org, namespace, still_current=current)
        return mirror, await mirror_latch.enabled(ch=ch)
    finally:
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()


async def test_an_undeclared_client_is_refused_session_content_once_a_mirror_exists(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org, namespace = unique_org("latch"), "team"
    token = mint_test_token(org=org, namespaces=[namespace], roles=["writer"])
    body = {"org": org, "namespace": namespace, "agent": "scout", "block_key": "todo"}
    auth = {"Authorization": f"Bearer {token}"}

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as client:

        async def undeclared() -> tuple[int, str]:
            r = await client.post(
                "/v1/working_memory.set", json=body, headers={**auth, **UNDECLARED}
            )
            detail = r.json().get("detail")
            return r.status_code, detail.get("code", "") if isinstance(detail, dict) else ""

        before = await undeclared()
        if before == (409, "SESSION_PROTECTION_REQUIRED"):
            # CI runs it where nothing set the latch: a set one there is a broken order.
            reason = "the latch is already set: run this case before any mirror is made"
            if os.environ.get("CI"):
                pytest.fail(reason)
            pytest.skip(reason)
        assert before[0] == 200, before

        mirror, latched = await _mirror(org, namespace)
        assert mirror.startswith("acl-") and latched, (mirror, latched)

        async def refused() -> bool:
            # A process that read the latch absent may keep that answer for 5 seconds.
            return await undeclared() == (409, "SESSION_PROTECTION_REQUIRED")

        await eventually(refused, max_wait=20, description="an undeclared call refused")
        declared = await client.post(
            "/v1/working_memory.set", json=body, headers={**auth, HEADER: "v1"}
        )
        assert declared.status_code == 200, declared.text
