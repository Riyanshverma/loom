"""Deletion refuses later intake while preserving unrelated identities and values. A
withdrawal (`memory.delete_version` with `withdraw_version`) removes a version and refuses
nothing."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest

from server.core import pg
from tests.integration._resources import unique_org


@pytest.mark.asyncio
async def test_wildcard_forgetting_refuses_only_the_requested_users_value(
    control_plane_url: str, mint_test_token
) -> None:
    org = unique_org("refusal-users")
    token = mint_test_token(org=org, namespaces=["facts"], roles=["writer"])
    identity = {"org": org, "namespace": "facts", "agent": "writer"}
    values = {"alice": "A copper lark stays near the lake", "bob": "A silver heron stays upstream"}
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=120
    ) as client:
        for uid, value in values.items():
            wrote = await client.post(
                "/v1/memory.set",
                json={
                    **identity,
                    "user_id": uid,
                    "memory_key": "shared-key",
                    "value": value,
                    "memory_type": "episodic",
                },
            )
            assert wrote.status_code == 200, wrote.text
        deleted = await client.post(
            "/v1/memory.delete",
            json={
                **identity,
                "agent": "*",
                "user_id": "alice",
                "memory_key": "shared-key",
            },
        )
        assert deleted.status_code == 200 and deleted.json()["tombstoned"], deleted.text
        for uid, expected in (("alice", 422), ("bob", 200)):
            got = await client.post(
                "/v1/memory.get",
                json={
                    **identity,
                    "user_id": uid,
                    "memory_key": "shared-key",
                },
            )
            assert got.status_code == 200, got.text
            assert bool(got.json()["found"]) is (uid == "bob")
            replay = await client.post(
                "/v1/memory.set",
                json={
                    **identity,
                    "user_id": uid,
                    "memory_key": "replayed",
                    "value": values[uid],
                    "memory_type": "episodic",
                },
            )
            assert replay.status_code == expected, replay.text


@pytest.mark.asyncio
async def test_deleted_content_cannot_return_through_another_intake(
    control_plane_url: str, mint_test_token
) -> None:
    org = unique_org("refusal")
    ns = "facts"
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    identity = {"org": org, "namespace": ns, "agent": "writer", "user_id": "subject"}
    value = f"The retired phrase is copper lark {uuid.uuid4().hex}"
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=120
    ) as client:

        async def call(op: str, **fields):
            return await client.post(f"/v1/{op}", json={**identity, **fields})

        wrote = await call("memory.set", memory_key="source", value=value)
        assert wrote.status_code == 200, wrote.text
        deleted = await call("memory.delete", memory_key="source")
        assert deleted.status_code == 200 and deleted.json()["tombstoned"], deleted.text
        restored = await call("memory.restore", memory_key="source")
        assert restored.status_code == 422, restored.text
        assert restored.json()["detail"]["reason"] == "forgotten"
        for new_value in (value, f"Reminder: {value.upper()}.", {"wrapped": value}):
            refused = await call("memory.set", memory_key="returned", value=new_value)
            assert refused.status_code == 422, refused.text
            assert refused.json()["detail"]["reason"] == "forgotten"
        deferred = await call(
            "memory.set_from_messages",
            defer=True,
            messages=[{"role": "user", "content": value}],
        )
        assert deferred.status_code == 422, deferred.text
        unrelated = await call(
            "memory.set", memory_key="unrelated", value="A separate current fact"
        )
        assert unrelated.status_code == 200, unrelated.text
        other = await call("memory.set", memory_key="other", user_id="another", value=value)
        assert other.status_code == 200, other.text

        # A transcript that passes intake while an extracted fact states a deleted value.
        # The fake extractor's first fact carries the prompt's header, so deleting it
        # refuses a literal no transcript holds, and the same sentence extracts it again.
        async def extract(content: str):
            return await call(
                "memory.set_from_messages",
                observation_date="2026-01-05",
                pipeline_steps=[{"step_id": "loom.llm_extract"}, {"step_id": "loom.bulk_write"}],
                messages=[{"role": "user", "content": content}],
            )

        first = await extract("The orchard gate closes at dusk.")
        assert first.status_code == 200, first.text
        if first.json()["llm_provider"] != "fake":
            pytest.skip("only the fake extractor states its first fact word for word again")
        [stated] = first.json()["written"]
        deleted = await call("memory.delete", memory_key=stated["memory_key"])
        assert deleted.status_code == 200 and deleted.json()["tombstoned"], deleted.text
        again = await extract("The orchard gate closes at dusk. The cellar door opens at dawn.")
        assert again.status_code == 200, again.text
        assert again.json()["refused"] == [
            {"memory_key": stated["memory_key"], "verdict": "forgotten"}
        ]
        [kept] = again.json()["written"]
        assert kept["version"] > 0 and kept["memory_key"] != stated["memory_key"]


@pytest.mark.asyncio
async def test_a_withdrawn_version_refuses_no_text_and_comes_back(
    control_plane_url: str, mint_test_token
) -> None:
    """A withdrawn version leaves no refusal: `memory.restore` brings it back, and the
    same text is written again under the same key and by another agent. The same op
    without the field still refuses the text it removes."""
    org = unique_org("withdraw")
    ns = "facts"
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    identity = {"org": org, "namespace": ns, "agent": "mirror"}
    mark = uuid.uuid4().hex
    copied = f"The harbour pilot boards at the outer buoy {mark}"
    deleted = f"The night ferry leaves from the east pier {mark}"
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=120
    ) as client:

        async def call(op: str, expect: int = 200, **fields):
            answer = await client.post(f"/v1/{op}", json={**identity, **fields})
            assert answer.status_code == expect, answer.text
            return answer.json()

        async def head(key: str) -> dict:
            return await call("memory.get", memory_key=key)

        async def withdraw(key: str) -> None:
            version = (await head(key))["version"]
            out = await call(
                "memory.delete_version", memory_key=key, version=version, withdraw_version=True
            )
            assert out["tombstoned"] is True and "ignored_args" not in out, out
            assert (await head(key))["found"] is False

        await call("memory.set", memory_key="copy", value=copied, memory_type="episodic")
        await withdraw("copy")
        restored = await call("memory.restore", memory_key="copy")
        assert restored["restored"] is True, restored
        assert (await head("copy"))["value"] == copied

        await withdraw("copy")
        again = await call("memory.set", memory_key="copy", value=copied, memory_type="episodic")
        assert again["memory_key"] == "copy", again
        assert (await head("copy"))["value"] == copied
        other = await call(
            "memory.set", agent="local", memory_key="copy", value=copied, memory_type="episodic"
        )
        assert other["memory_key"] == "copy", other

        await call("memory.set", memory_key="plain", value=deleted, memory_type="episodic")
        version = (await head("plain"))["version"]
        out = await call("memory.delete_version", memory_key="plain", version=version)
        assert out["tombstoned"] is True, out
        for refused in (
            await call(
                "memory.set", 422, memory_key="plain", value=deleted, memory_type="episodic"
            ),
            await call("memory.restore", 422, memory_key="plain"),
        ):
            assert refused["detail"]["reason"] == "forgotten", refused


@pytest.mark.asyncio
async def test_a_long_deleted_value_is_refused_inside_later_text(
    control_plane_url: str, mint_test_token
) -> None:
    """A deleted value of more than eight tokens is found through its anchor."""
    org = unique_org("refusal-long")
    token = mint_test_token(org=org, namespaces=["facts"], roles=["writer"])
    identity = {"org": org, "namespace": "facts", "agent": "writer", "user_id": "subject"}
    value = f"The east orchard gate is locked every night at nine by {uuid.uuid4().hex}"
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=120
    ) as client:

        async def call(op: str, **fields):
            return await client.post(f"/v1/{op}", json={**identity, **fields})

        wrote = await call("memory.set", memory_key="source", value=value)
        assert wrote.status_code == 200, wrote.text
        deleted = await call("memory.delete", memory_key="source")
        assert deleted.status_code == 200 and deleted.json()["tombstoned"], deleted.text
        refused = await call("memory.set", memory_key="returned", value=f"Note: {value.upper()}.")
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["reason"] == "forgotten"
        # The first eight tokens match the anchor; the rest of the passage does not follow.
        anchor_only = " ".join(value.split()[:8]) + " on Sundays only"
        kept = await call("memory.set", memory_key="kept", value=anchor_only)
        assert kept.status_code == 200, kept.text


@pytest.mark.asyncio
async def test_a_dry_run_of_a_deleted_value_answers_the_refusal_of_the_write(
    control_plane_url: str, mint_test_token
) -> None:
    """A dry run inserts no row, so no commit checks its value: it asks the commit's
    check itself. `memory.set` and `memory.import` answer a deleted text the same 422 with
    `dry_run` as without, for an embedded type and a type that is not, and store nothing;
    a dry run of another text still answers."""
    org = unique_org("refusal-dry-run")
    token = mint_test_token(org=org, namespaces=["facts"], roles=["writer"])
    identity = {"org": org, "namespace": "facts", "agent": "writer", "user_id": "subject"}
    value = f"The lighthouse keeper rows out at dusk {uuid.uuid4().hex}"
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=120
    ) as client:

        async def call(op: str, **fields):
            return await client.post(f"/v1/{op}", json={**identity, **fields})

        def refusal(answer: httpx.Response) -> tuple[int, str, str]:
            detail = answer.json()["detail"]
            return answer.status_code, detail["code"], detail["reason"]

        wrote = await call("memory.set", memory_key="source", value=value)
        assert wrote.status_code == 200, wrote.text
        deleted = await call("memory.delete", memory_key="source")
        assert deleted.status_code == 200 and deleted.json()["tombstoned"], deleted.text

        forgotten = (422, "VALIDATION_FAILED", "forgotten")
        for memory_type in ("semantic", "episodic"):
            for dry_run in (True, False):
                refused = await call(
                    "memory.set",
                    memory_key="returned",
                    value=f"Reminder: {value}",
                    memory_type=memory_type,
                    dry_run=dry_run,
                )
                assert refusal(refused) == forgotten, (memory_type, dry_run, refused.text)
        for dry_run in (True, False):
            refused = await call("memory.import", entries=[{"value": value}], dry_run=dry_run)
            assert refusal(refused) == forgotten, (dry_run, refused.text)

        other = await call(
            "memory.set", memory_key="returned", value="A separate current fact", dry_run=True
        )
        assert other.status_code == 200, other.text
        answer = other.json()
        assert (answer["dry_run"], answer["noop"], answer["version"]) == (True, True, 0), answer
        # No call above stored a row: the deleted key is the scope's only one, and it is gone.
        listed = await call("memory.list")
        assert listed.status_code == 200, listed.text
        assert listed.json()["entries"] == [], listed.text


@pytest.mark.asyncio
async def test_structured_deleted_values_are_refused_canonically(
    control_plane_url: str, mint_test_token
) -> None:
    org = unique_org("refusal-object")
    token = mint_test_token(org=org, namespaces=["facts"], roles=["writer"])
    identity = {"org": org, "namespace": "facts", "agent": "writer", "user_id": "subject"}
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=120
    ) as client:
        for op, fields, expected in (
            ("memory.set", {"memory_key": "source", "value": {"a": "one", "b": "two"}}, 200),
            ("memory.delete", {"memory_key": "source"}, 200),
            ("memory.set", {"memory_key": "returned", "value": {"b": "two", "a": "one"}}, 422),
        ):
            result = await client.post(f"/v1/{op}", json={**identity, **fields})
            assert result.status_code == expected, result.text


@pytest.mark.asyncio
@pytest.mark.skipif(
    pg.enabled(), reason="ClickHouse-only: under Postgres a demote decides in its own transaction"
)
@pytest.mark.parametrize("scope_type", ["user_id", "namespace"])
@pytest.mark.parametrize("residue", [False, True])
async def test_delayed_shared_retirement_cannot_recreate_erased_content(
    control_plane_url, mint_test_token, scope_type, residue
):
    from server.core.ch import get_client
    from server.core.datetimes import naive_utc_now
    from server.memory.store import shared
    from server.memory.store.rows import next_version

    org, namespace = unique_org("refusal-shared-retirement"), "facts"
    token = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    identity = {"org": org, "namespace": namespace, "agent": "writer", "user_id": "alice"}
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=120
    ) as client:
        for op, fields in (
            (
                "memory.set",
                {"memory_key": "source", "value": f"Private copper lark {uuid.uuid4().hex}"},
            ),
            ("memory.promote", {"memory_key": "source"}),
        ):
            result = await client.post(f"/v1/{op}", json={**identity, **fields})
            assert result.status_code == 200, result.text
        ch = get_client()
        await ch.connect()
        try:
            original = await shared.fetch_shared(org, namespace, "source", strong=True, ch=ch)
            assert original is not None
            original = {
                "superseded_by": None,
                **original,
                "org": org,
                "namespace": namespace,
                "memory_key": "source",
            }
            erased = await client.post(
                "/v1/erasure.request",
                json={
                    "org": org,
                    "scope_type": "user_id" if scope_type == "user_id" else "namespace_list",
                    "scope_value": "alice"
                    if scope_type == "user_id"
                    else json.dumps({"namespaces": [namespace], "purge": True}),
                    "requester": "operator",
                    "purge": True,
                },
            )
            assert erased.status_code == 200 and erased.json()["status"] == "completed", erased.text
            assert await shared.fetch_shared(org, namespace, "source", strong=True, ch=ch) is None
            if residue:
                # An old writer's admitted send leaves a copy for the retirement to remove.
                await ch.insert("loom.shared", [original], settings={"async_insert": 0})
            await shared.insert_shared_row(
                {**original, "version": next_version(), "tombstoned_at": naive_utc_now()}, ch=ch
            )
            assert await shared.fetch_shared(org, namespace, "source", strong=True, ch=ch) is None
            # The view copied the old writer's row into the history of shared copies:
            # the retirement removes it there too, so no read of the past serves it.
            held = await ch.query_all(
                "SELECT count() AS n FROM loom.shared_versions WHERE org = {org:String}"
                " AND namespace = {namespace:String} AND memory_key = 'source'",
                {"org": org, "namespace": namespace},
            )
            assert int(held[0]["n"]) == 0
        finally:
            await ch.disconnect()
