"""Blacklist enforcement on memory.set + search.

Covered:
  - clear write (no matching pattern) succeeds
  - matching write is rejected with 422 BLACKLISTED, hit_count bumped
  - non-matching write still succeeds after pattern is in place
  - list returns the effective rule set (namespace + org + global)
  - remove flips the matching write back to succeeding
  - observe.record stores a matching step without its content once the check interval
    passed, and under Postgres neither request touches loom.blacklist_version
  - a write, a copy or a delete that lands inside a sweep, and a write in flight across one:
    the sweep counts the rows it deleted, no clean value is lost, and no vector outlives
    its memory

Live-verified at the SDK layer so transport + auth + cache invalidation
are all exercised. Blacklist write/remove require ADMIN; list is VIEWER. Each write is a
bot's that read nothing, so it declares its content from outside Loom (`labels=[]`).
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))


from server.core import pg  # noqa: E402
from server.core.ch import get_client  # noqa: E402
from server.memory import store as memory_repo  # noqa: E402
from server.memory.api.models_bulk import MemoryBulkSetInput  # noqa: E402
from server.memory.api.models_crud import (  # noqa: E402
    MemorySetInput,
    MemoryTouchInput,
    MemoryUnpinInput,
)
from server.memory.app import (  # noqa: E402
    blacklist_sweep,
    bulk_set,
    conflicts,
    drops,
    handlers,
    write,
)
from server.memory.store import lifecycle  # noqa: E402
from server.memory.store.pg_memory import SourceDeletedError  # noqa: E402
from server.settings import settings  # noqa: E402
from tests.integration import _in_process  # noqa: E402
from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import past_rate_limit, unique_org  # noqa: E402

ORG = unique_org("blacklist")


@pytest.fixture(autouse=True)
async def _stores_open():
    async with _in_process.stores():
        yield


@pytest.mark.asyncio
async def test_clear_write_succeeds_without_blacklist(
    control_plane_url,
    mint_test_token,
) -> None:
    from loom import Agent

    ns = f"bl-clear-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        r = await a.memory.set("k", "anything goes here", memory_type="semantic", labels=[])
        assert r["content_sha256"]


@pytest.mark.asyncio
async def test_matching_write_rejected_with_422(
    control_plane_url,
    mint_test_token,
) -> None:
    from loom import Agent
    from loom.errors import LoomError

    from tests.integration._eventually import eventually

    ns = f"bl-match-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        added = await a.blacklist.add(
            "medical",
            scope="namespace",
            reason="user opt-out",
            created_by="t",
        )
        # The control plane caches blacklist patterns in-process; the SDK
        # add path calls invalidate_cache() server-side, so the next call
        # sees the new pattern.
        with pytest.raises(LoomError) as excinfo:
            await a.memory.set(
                "med",
                "user is taking medical leave",
                memory_type="semantic",
                labels=[],
            )
        msg = str(excinfo.value)
        assert "BLACKLISTED" in msg, msg

        # Non-matching write still goes through
        ok = await a.memory.set("other", "unrelated content", memory_type="semantic", labels=[])
        assert ok["content_sha256"]

        # The hit counter is an asynchronous mutation.
        async def counted():
            rows = await a.blacklist.list()
            ours = [r for r in rows if r["pattern_id"] == added["pattern_id"]]
            assert len(ours) == 1
            return ours if int(ours[0]["hit_count"]) >= 1 else None

        ours = await eventually(counted, description="blacklist hit count to be published")
        assert len(ours) == 1
        assert int(ours[0]["hit_count"]) >= 1


@pytest.mark.asyncio
async def test_remove_unblocks_matching_writes(
    control_plane_url,
    mint_test_token,
) -> None:
    from loom import Agent
    from loom.errors import LoomError

    ns = f"bl-remove-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=tok
    ) as a:
        added = await a.blacklist.add(
            "secret",
            scope="namespace",
            reason="test",
        )
        # Matching write is rejected
        with pytest.raises(LoomError):
            await a.memory.set("s1", "this is a secret token", memory_type="semantic", labels=[])
        # Remove the pattern
        result = await a.blacklist.remove(added["pattern_id"], removed_by="t")
        assert result["removed"] is True
        # Same value now writes
        ok = await a.memory.set("s2", "this is a secret token", memory_type="semantic", labels=[])
        assert ok["content_sha256"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "memory_type,sensitivity", [("semantic", "low"), ("episodic", "low"), ("semantic", "high")]
)
async def test_restore_cannot_revive_a_value_blacklisted_after_delete(
    control_plane_url, mint_test_token, memory_type, sensitivity
) -> None:
    from loom import Agent
    from loom.errors import LoomError

    ns = f"bl-restore-{uuid.uuid4().hex[:10]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    pattern = f"refused-{uuid.uuid4().hex}"
    ch = get_client()

    async def persisted(table):
        return await ch.query_all(
            f"SELECT * FROM loom.{table} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND memory_key = 'blocked' ORDER BY version",
            {"org": ORG, "ns": ns},
        )

    async with Agent(
        org=ORG, namespace=ns, agent="t", base_url=control_plane_url, api_key=token
    ) as agent:
        await agent.call(
            "memory.set",
            memory_key="blocked",
            value=pattern,
            memory_type=memory_type,
            sensitivity=sensitivity,
            wait_for_verdict=True,
            labels=[],
        )
        await agent.memory.delete("blocked")
        before = [await persisted(table) for table in ("memory", "memory_embeddings")]
        assert before[0] and before[0][0]["tombstoned_at"] is not None
        assert before[0][0]["sensitivity"] == sensitivity
        await agent.blacklist.add(pattern, scope="namespace", reason="refuse future copies")

        with pytest.raises(LoomError, match="BLACKLISTED"):
            await agent.memory.restore("blocked")

        after = [await persisted(table) for table in ("memory", "memory_embeddings")]
        assert after == before, "a refusal changes no persisted memory or search field"
        await agent.memory.set("allowed", "unrelated value", memory_type="semantic", labels=[])
        from server.memory.api.models_crud import MemoryDeleteInput
        from tests.integration._memory import retire_reversibly

        await retire_reversibly(
            MemoryDeleteInput(
                org=ORG,
                namespace=ns,
                agent="t",
                memory_key="allowed",
            )
        )
        restored = await agent.memory.restore("allowed")
        assert restored["restored"] is True


async def _refused_observation(url: str, mint_test_token: Any) -> list[httpx.Response]:
    """blacklist.add of a namespace pattern, then, once the check interval passed, an
    observe.record whose tool output holds it. The web process that served the add may
    serve the record too, so this shows the refusal reaches observe.record, not that it
    crossed processes."""
    ns = f"bl-observe-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with httpx.AsyncClient(
        base_url=url, headers={"Authorization": f"Bearer {tok}"}, timeout=30
    ) as c:

        async def send(op: str, **body: Any) -> httpx.Response:
            payload = {"org": ORG, "namespace": ns, **body}
            r = await past_rate_limit(lambda: c.post(f"/v1/{op}", json=payload))
            assert r.status_code == 200, (op, r.text)
            return r

        added = await send("blacklist.add", pattern="glacier-vault-key", reason="no keys")
        await asyncio.sleep(settings.blacklist_version_check_interval_seconds + 0.5)
        recorded = await send(
            "observe.record", agent="t", tool_name="Bash", tool_output="the glacier-vault-key"
        )
    return [added, recorded]


@pytest.mark.asyncio
async def test_observe_record_stores_a_refused_step_without_its_content(
    control_plane_url, mint_test_token
) -> None:
    _, recorded = await _refused_observation(control_plane_url, mint_test_token)
    out = recorded.json()
    assert out["skipped_reason"] == "blacklisted", out
    assert out["file_paths"] == [], out


@pytest.mark.asyncio
@pytest.mark.skipif(not pg.enabled(), reason="the Postgres authority's blacklist generations")
async def test_under_postgres_a_blacklist_change_and_check_send_no_watermark_statement(
    control_plane_url, mint_test_token, ch_client
) -> None:
    """The add bumps its org's generation in Postgres, and the check compares generations:
    neither request sends a statement on loom.blacklist_version."""
    sent = await _refused_observation(control_plane_url, mint_test_token)
    assert sent[1].json()["skipped_reason"] == "blacklisted"
    rids = [r.headers["X-Request-Id"] for r in sent]
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    rows = ch_client.query(
        "SELECT splitByChar(' ', log_comment)[2] AS rid, count(),"
        " countIf(has(tables, 'loom.blacklist_version'))"
        " FROM system.query_log"
        " WHERE event_date >= yesterday() AND type = 'QueryFinish'"
        " AND rid IN {rids:Array(String)} GROUP BY rid",
        parameters={"rids": rids},
    ).result_rows
    counted = {rid: (n, watermark) for rid, n, watermark in rows}
    assert counted.get(rids[0], (0, 0))[0] > 0, "the add's pattern row carries its request id"
    assert all(watermark == 0 for _, watermark in counted.values()), counted


Call = Callable[..., Awaitable[dict[str, Any]]]
_NOTE = {"agent": "t", "memory_key": "k", "memory_type": "semantic"}


@asynccontextmanager
async def _server(url: str, mint_test_token: Any) -> AsyncIterator[tuple[str, Call]]:
    """A namespace of its own and an op caller on the running server, whose processes are
    other replicas to the sweep or the write a test runs in its own process."""
    ns = f"bl-race-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    async with httpx.AsyncClient(
        base_url=url, headers={"Authorization": f"Bearer {tok}"}, timeout=60
    ) as c:

        async def call(op: str, **body: Any) -> dict[str, Any]:
            payload = {"org": ORG, "namespace": ns, **body}
            r = await past_rate_limit(lambda: c.post(f"/v1/{op}", json=payload))
            assert r.status_code == 200, (op, r.text)
            return dict(r.json())

        yield ns, call


async def _live_text(call: Call) -> str | None:
    rows = (await call("memory.list", agent="t"))["entries"]
    texts = [str(row["value"]) for row in rows if row["memory_key"] == "k"]
    return texts[0] if texts else None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lands", "deleted", "keeps"),
    [
        ("rewrite", 0, True),
        ("refused_text", 1, False),
        ("pin", 1, False),
        ("touch", 1, False),
        ("delete", 0, False),
        ("second_sweep", 0, False),
    ],
)
async def test_a_sweep_counts_only_the_row_it_deleted_whatever_lands_inside_it(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    lands: str,
    deleted: int,
    keeps: bool,
) -> None:
    """The sweep has read and judged the row, and another process changes it before the
    tombstone lands. Fails when the tombstone lands over the change: a clean rewrite is lost
    or counted as deleted, a copy of the refused text stays live, or a row another call
    deleted is counted twice."""
    word = f"tok-{uuid.uuid4().hex[:10]}"
    async with _server(control_plane_url, mint_test_token) as (ns, call):
        await call("memory.set", **_NOTE, value=f"the {word} opens it", labels=[])
        landed: list[str] = []

        async def change() -> None:
            if landed:
                return
            landed.append(lands)
            if lands == "rewrite":
                await call("memory.set", **_NOTE, value="nothing opens it", labels=[])
            elif lands == "refused_text":
                await call("memory.set", **_NOTE, value=f"{word} again", labels=[])
            elif lands == "pin":
                await call("memory.pin", **_NOTE, value=f"the {word} opens it", labels=[])
            elif lands == "touch":
                await call("memory.touch", agent="t", memory_key="k", ttl_seconds=3600)
            elif lands == "delete":
                assert (await call("memory.delete", agent="t", memory_key="k"))["found"]
            else:
                assert (await call("blacklist.add", pattern=word, sweep=True))["swept"] == 1

        insert = lifecycle.insert_versions_over_heads

        async def after_the_change(*args: Any, **kw: Any) -> int:
            await change()
            return await insert(*args, **kw)

        monkeypatch.setattr(lifecycle, "insert_versions_over_heads", after_the_change)
        swept = await blacklist_sweep.sweep_pattern(
            org=ORG,
            namespace=ns,
            pattern_id="inside",
            pattern=word,
            pattern_type="substring",
            scope="namespace",
        )
        await drops.flush_drops()
        assert landed == [lands]
        assert (swept.matched, swept.tombstoned, swept.error) == (1, deleted, "")
        assert await _live_text(call) == ("nothing opens it" if keeps else None)

        def recorded() -> int:
            return int(
                ch_client.query(
                    "SELECT sum(n) FROM loom.memory_drops WHERE org = {o:String} AND "
                    "namespace = {n:String} AND reason = 'pattern:inside'",
                    parameters={"o": ORG, "n": ns},
                ).result_rows[0][0]
            )

        async def counted() -> bool:
            return recorded() == deleted

        await eventually(counted, max_wait=30.0, description="the drop row of the sweep")


@pytest.mark.asyncio
async def test_a_row_that_keeps_moving_leaves_the_rest_of_a_sweep_deleted(
    control_plane_url: str, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when one row another process touches at each try refuses the rows read beside
    it, is answered as deleted, or keeps the sweep going."""
    word = f"tok-{uuid.uuid4().hex[:10]}"
    async with _server(control_plane_url, mint_test_token) as (ns, call):
        for key in ("k", "k1", "k2", "k3"):
            note = {**_NOTE, "memory_key": key}
            await call("memory.set", **note, value=f"{key}: the {word} opens it", labels=[])
        insert, touched = lifecycle.insert_versions_over_heads, 0

        async def after_a_touch(rows: list[dict[str, Any]], *args: Any, **kw: Any) -> int:
            nonlocal touched
            if any(row["memory_key"] == "k" for row in rows):
                touched += 1
                await call("memory.touch", agent="t", memory_key="k", ttl_seconds=3600 + touched)
            return await insert(rows, *args, **kw)

        monkeypatch.setattr(lifecycle, "insert_versions_over_heads", after_a_touch)
        swept = await blacklist_sweep.sweep_pattern(
            org=ORG,
            namespace=ns,
            pattern_id="moving",
            pattern=word,
            pattern_type="substring",
            scope="namespace",
        )
        assert (swept.matched, swept.tombstoned) == (4, 3)
        assert swept.error.startswith("ADMISSION_CONTENDED")
        # With the three beside it, with one of them, and alone.
        assert touched == 2 + lifecycle.CONTENDED_TRIES
        rows = (await call("memory.list", agent="t"))["entries"]
        assert [row["memory_key"] for row in rows] == ["k"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["clean", "refused"])
@pytest.mark.parametrize("op", ["memory.set", "memory.bulk_set"])
async def test_a_write_in_flight_across_a_sweep_is_checked_again(
    control_plane_url: str,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
    op: str,
    text: str,
) -> None:
    """The write reads its key and checks its text, and while it embeds another process adds
    a pattern and sweeps the key. Fails when the write is hidden under the sweep's
    tombstone, or when it lands the text the pattern now refuses above it: this process has
    read the watermark inside its check interval."""
    word = f"tok-{uuid.uuid4().hex[:10]}"
    value = "nothing opens it" if text == "clean" else f"{word} again"
    async with _server(control_plane_url, mint_test_token) as (ns, call):
        first = await call("memory.set", **_NOTE, value=f"the {word} opens it", labels=[])
        embedder, embeds = write.get_embedder(), 0

        class Held:
            model_name, dim = embedder.model_name, embedder.dim
            max_input_tokens = embedder.max_input_tokens

            def count_tokens(self, sent: str) -> int:
                return embedder.count_tokens(sent)

            async def embed(self, sent: str) -> list[float]:
                return await embedder.embed(sent)

            async def embed_many(self, texts: list[str]) -> list[list[float]]:
                nonlocal embeds
                embeds += 1
                if embeds == 1:
                    added = await call("blacklist.add", pattern=word, sweep=True)
                    assert added["swept"] == 1, added
                return await embedder.embed_many(texts)

        monkeypatch.setattr(write, "get_embedder", Held)
        monkeypatch.setattr(bulk_set, "get_embedder", Held)
        scope = {"org": ORG, "namespace": ns, "agent": "t"}
        entry = {"memory_key": "k", "value": value, "memory_type": "semantic"}
        stored = ""
        if op == "memory.bulk_set":
            out = await bulk_set.handle_memory_bulk_set(
                MemoryBulkSetInput.model_validate({**scope, "entries": [entry]})
            )
            assert out.skipped_blacklisted == ([] if text == "clean" else ["k"])
            stored = "".join(str(r.memory_id) for r in out.written)
        elif text == "clean":
            done = await write.handle_memory_set(
                MemorySetInput.model_validate({**scope, **entry, "wait_for_verdict": True})
            )
            stored = str(done.memory_id)
        else:
            with pytest.raises(HTTPException) as refused:
                await write.handle_memory_set(MemorySetInput.model_validate({**scope, **entry}))
            assert refused.value.status_code == 422
            assert dict(refused.value.detail)["code"] == "BLACKLISTED"  # type: ignore[call-overload]
        assert embeds >= 1
        if text == "clean":
            assert await _live_text(call) == value
            assert stored and stored != first["memory_id"], "a write after a delete is new"
        else:
            assert await _live_text(call) is None


@pytest.mark.asyncio
@pytest.mark.skipif(pg.enabled(), reason="under Postgres the publication sends row and vector")
@pytest.mark.parametrize("op", ["memory.set", "memory.bulk_set"])
async def test_a_write_swept_between_its_row_and_its_vector_leaves_no_vector(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    op: str,
) -> None:
    """Another process sweeps the row a write of a new key has just inserted, after the
    vector's insert read the head and before it is sent, so the sweep's read of the key's
    vectors misses it. Fails when that vector stays live under the deleted memory."""
    word = f"tok-{uuid.uuid4().hex[:10]}"
    value = f"the {word} opens it"
    async with _server(control_plane_url, mint_test_token) as (ns, call):
        client, swept = get_client(), []
        insert = client.insert

        async def after_a_sweep(table: str, *args: Any, **kw: Any) -> Any:
            if table == "loom.memory_embeddings" and not swept:
                swept.append((await call("blacklist.add", pattern=word, sweep=True))["swept"])
            return await insert(table, *args, **kw)

        monkeypatch.setattr(client, "insert", after_a_sweep)
        scope = {"org": ORG, "namespace": ns, "agent": "t"}
        entry = {"memory_key": "k", "value": value, "memory_type": "semantic"}
        if op == "memory.set":
            await write.handle_memory_set(
                MemorySetInput.model_validate({**scope, **entry, "wait_for_verdict": True})
            )
        else:
            await bulk_set.handle_memory_bulk_set(
                MemoryBulkSetInput.model_validate({**scope, "entries": [entry]})
            )
        assert swept == [1]
        assert await _live_text(call) is None
        live = ch_client.query(
            "SELECT version FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
            "AND namespace = {n:String} AND memory_key = 'k' AND tombstoned_at IS NULL",
            parameters={"o": ORG, "n": ns},
        ).result_rows
        assert live == []


@pytest.mark.asyncio
@pytest.mark.parametrize("copy", ["memory.touch", "memory.unpin", "conflict_mark"])
async def test_a_copy_in_flight_across_a_sweep_does_not_bring_the_row_back(
    control_plane_url: str, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """The copy has read the row, and another process sweeps it before the copy lands. Fails
    when the refused text is live again above the tombstone, or when the conflict mark of a
    stored write is refused for the deleted row in place of leaving it out."""
    word = f"tok-{uuid.uuid4().hex[:10]}"
    async with _server(control_plane_url, mint_test_token) as (ns, call):
        write_op = "memory.pin" if copy == "memory.unpin" else "memory.set"
        note = await call(write_op, **_NOTE, value=f"the {word} opens it", labels=[])
        beside = {**_NOTE, "memory_key": "k1"}
        other = await call("memory.set", **beside, value="nothing opens it", labels=[])
        insert, swept = lifecycle.insert_versions_over_heads, []

        async def after_a_sweep(rows: list[dict[str, Any]], *args: Any, **kw: Any) -> int:
            if not swept and any(row["memory_key"] == "k" for row in rows):
                swept.append((await call("blacklist.add", pattern=word, sweep=True))["swept"])
            return await insert(rows, *args, **kw)

        monkeypatch.setattr(lifecycle, "insert_versions_over_heads", after_a_sweep)
        monkeypatch.setattr(memory_repo, "insert_versions_over_heads", after_a_sweep)
        scope = {"org": ORG, "namespace": ns, "agent": "t", "memory_key": "k"}
        if copy == "conflict_mark":
            verdict = await conflicts.mark_peers_conflicted(
                org=ORG,
                namespace=ns,
                new_memory_id=other["memory_id"],
                peer_ids=[note["memory_id"]],
            )
            assert verdict == "conflict"
        else:
            with pytest.raises(SourceDeletedError):
                if copy == "memory.touch":
                    await handlers.handle_memory_touch(MemoryTouchInput(**scope, ttl_seconds=3600))
                else:
                    await handlers.handle_memory_unpin(MemoryUnpinInput(**scope))
        assert swept == [1]
        assert await _live_text(call) is None
