"""A sync request's marker in ClickHouse, and the request worker's pass over it: the
marker `knowledge.source.sync_now` writes, the scan that finds it, the turn one pass of
the worker starts from it, a request whose turn died with its leader, and the turns a
run of verified change notifications starts.

The server under test runs no workers, so each pass runs here, in the test's process,
against the same ClickHouse, with a shared-folder store answered by a mock transport.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from tests.integration._resources import unique_org
from tests.integration._sources import seed_source
from tests.integration.test_knowledge_sources import DESIGN, FOLDER, _post, _query
from tests.integration.test_knowledge_sources import _ch_connected as _ch_connected  # the fixture

NS = "team-requests"
KEY = '{"type": "service_account", "client_email": "a@b", "private_key": "k"}'


def _state_rows(ch: Any, org: str, key: str) -> list[dict[str, Any]]:
    return _query(
        ch,
        "SELECT org, namespace, state_key, state_value, detail, "
        "toUnixTimestamp(updated_at) AS updated, version FROM loom.code_index_state FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND state_key = {key:String}",
        org=org,
        ns=NS,
        key=key,
    )


def _requested(ch: Any, org: str, name: str) -> str:
    [row] = _state_rows(ch, org, f"knowledge_source:{name}")
    return str(json.loads(row["detail"]).get("requested_at") or "")


def _marker(ch: Any, org: str, name: str) -> str:
    [row] = _state_rows(ch, org, f"knowledge_source_request:{name}")
    return str(row["state_value"])


@pytest.mark.asyncio
async def test_a_marker_row_reads_back_with_every_column(
    ch_client: Any, _ch_connected: Any
) -> None:
    """Fails when the marker's row is not the one the scan and the keyed read find: a
    column left to a default that hides it, a cleared marker still scanned, or another
    key's `pending` taken for a marker."""
    from server.knowledge.store import source_requests as store

    org, name = unique_org("ksreq"), f"decks-{uuid.uuid4().hex[:6]}"
    mine = (org, NS, name)
    assert await store.read(*mine) is False
    await store.write(*mine, pending=True)
    [row] = _state_rows(ch_client, org, f"knowledge_source_request:{name}")
    assert {k: row[k] for k in ("org", "namespace", "state_key", "state_value", "detail")} == {
        "org": org,
        "namespace": NS,
        "state_key": f"knowledge_source_request:{name}",
        "state_value": "pending",
        "detail": "",
    }
    assert row["version"] > 0
    assert abs(row["updated"] - datetime.now(UTC).timestamp()) < 120
    # Rows of the same table that are no marker, each reading `pending`.
    ch_client.insert(
        "loom.code_index_state",
        [
            [org, NS, f"knowledge_source:{name}", "pending"],
            [org, NS, "knowledge_source_retire:00000000-0000-0000-0000-000000000001", "pending"],
        ],
        column_names=["org", "namespace", "state_key", "state_value"],
    )
    assert await store.read(*mine) is True
    assert [m for m in await store.page(("", "", "")) if m[0] == org] == [mine]
    assert mine not in await store.page(mine)
    await store.write(*mine, pending=False)
    assert await store.read(*mine) is False
    assert _marker(ch_client, org, name) == ""
    assert [m for m in await store.page(("", "", "")) if m[0] == org] == []


class _Drive:
    """A shared-folder store holding one native document. With `hold`, its listing
    never answers: `listing` is set once a turn is waiting on it. With `edited`, the
    document was edited before every listing."""

    def __init__(self, file_id: str) -> None:
        self.file_id = file_id
        self.hold = False
        self.edited = False
        self.listing = asyncio.Event()
        self.listings = 0
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.answer))

    async def answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/drive/v3/files/{FOLDER}":
            return httpx.Response(200, json={"mimeType": "application/vnd.google-apps.folder"})
        if path == "/drive/v3/files":
            self.listings += 1
            if self.hold:
                self.listing.set()
                await asyncio.Event().wait()
            edit = self.listings if self.edited else 0
            listed = {
                "id": self.file_id,
                "name": "Join design",
                "mimeType": "application/vnd.google-apps.document",
                "modifiedTime": f"2026-01-01T00:{edit // 60:02d}:{edit % 60:02d}.000Z",
                "webViewLink": f"https://docs.example.com/document/d/{self.file_id}/edit",
            }
            return httpx.Response(200, json={"files": [listed]})
        if path == f"/drive/v3/files/{self.file_id}/export":
            title = f"Join order {self.listings}" if self.edited else "Join order"
            return httpx.Response(200, text=DESIGN.format(title=title))
        return httpx.Response(404)


@pytest.fixture
async def asked(
    control_plane_url: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch, _ch_connected: Any
) -> Any:
    """A source shared with its namespace, a sync request for it made through the
    server, and the store its turn reads: (org, name, drive, the op's answer)."""
    from server.clients import gdrive
    from server.core.secrets_at_rest import seal
    from server.knowledge.app import source_requests

    org, name = unique_org("ksreq"), f"decks-{uuid.uuid4().hex[:6]}"
    seed_source(ch_client, org, NS, name, credential=seal("knowledge_sources.credential", KEY))
    drive = _Drive(f"1{uuid.uuid4().hex}")

    async def _token(account: Any) -> str:
        return "tok"

    monkeypatch.setattr(gdrive, "access_token", _token)
    monkeypatch.setattr(gdrive, "get_client", lambda: drive.client)
    monkeypatch.setattr(source_requests, "_PROCESS", source_requests._Process())
    scan = source_requests.markers.page

    async def _own(after: tuple[str, str, str]) -> list[tuple[str, str, str]]:
        # The scan reads every org: a marker another test left on this ClickHouse is
        # not this test's to serve.
        return [m for m in await scan(after) if m[0] == org]

    monkeypatch.setattr(source_requests.markers, "page", _own)
    answer = _post(
        control_plane_url, "knowledge.source.sync_now", {"org": org, "namespace": NS, "name": name}
    )
    assert answer.status_code == 200, answer.text
    yield org, name, drive, answer.json()
    await drive.client.aclose()
    uri = f"https://docs.example.com/document/d/{drive.file_id}/edit"
    _post(control_plane_url, "knowledge.delete", {"org": org, "namespace": NS, "source_uri": uri})


def _documents(ch: Any, org: str) -> int:
    [row] = _query(
        ch,
        "SELECT count() AS n FROM loom.documents FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND superseded_at IS NULL",
        org=org,
        ns=NS,
    )
    return int(row["n"])


@pytest.mark.asyncio
async def test_sync_now_starts_the_turn_within_the_scan_interval(
    asked: Any, ch_client: Any
) -> None:
    """Fails when a request waits for the sync worker's pass: no marker written, the
    scan not finding it, or the worker's next pass not running the turn."""
    from server.knowledge.app import source_requests
    from server.workers.registry import worker_meta

    org, name, drive, answer = asked
    # The source was never synced: its turn may start at once.
    starts = datetime.fromisoformat(answer["starts_after"])
    assert abs(starts - datetime.now(UTC)) < timedelta(seconds=60)
    assert _marker(ch_client, org, name) == "pending" and _requested(ch_client, org, name)
    # One pass of the worker, which the supervisor runs every 60 seconds.
    assert worker_meta()["knowledge_source_requests"]["interval_seconds"] == 60
    result = await source_requests.run_once()
    assert (result.synced, result.changed, result.failed) == (1, 1, 0), result.errors
    assert _documents(ch_client, org) == 1 and drive.listings == 1
    assert _marker(ch_client, org, name) == "" and _requested(ch_client, org, name) == ""
    # Served: the next pass finds no marker and starts nothing.
    again = await source_requests.run_once()
    assert again.synced == 0 and drive.listings == 1


@pytest.mark.recovery
@pytest.mark.asyncio
async def test_a_request_survives_a_dead_leader(
    asked: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The leader's pass is cancelled inside a prompt turn, after the turn's start
    cleared the marker. Fails when the next leader does not serve the request (it was
    lost with the marker), or serves it twice."""
    from server.knowledge.app import source_requests
    from server.knowledge.app.source_sync import run_sync

    org, name, drive, _ = asked
    drive.hold = True
    leader = asyncio.create_task(source_requests.run_once())
    await asyncio.wait_for(drive.listing.wait(), timeout=60)
    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader
    # The turn wrote nothing; its request outlives the marker it cleared.
    assert _documents(ch_client, org) == 0
    assert _marker(ch_client, org, name) == "" and _requested(ch_client, org, name)
    # The next leader: its request worker has no marker to start from, its sync pass
    # serves the request, and nothing after that runs the turn again.
    drive.hold = False
    monkeypatch.setattr(source_requests, "_PROCESS", source_requests._Process())
    assert (await source_requests.run_once()).synced == 0
    served = await run_sync(org=org, namespace=NS, only=name)
    assert (served.synced, served.changed, served.failed) == (1, 1, 0), served.errors
    assert _documents(ch_client, org) == 1 and _requested(ch_client, org, name) == ""
    listings = drive.listings
    assert (await source_requests.run_once()).synced == 0
    later = await run_sync(org=org, namespace=NS, only=name)
    assert (later.changed, later.failed) == (0, 0)
    assert _documents(ch_client, org) == 1 and drive.listings == listings + 1


@pytest.mark.asyncio
async def test_two_hundred_deliveries_in_ten_minutes_start_at_most_six_turns(
    ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two hundred verified notifications, three seconds apart on the worker's clock,
    each followed by a pass of the request worker, for a document edited before every
    turn. Fails when a delivery starts a turn inside the gap since the source's last
    one, when the deliveries start none, or when a turn costs more than its two marker
    rows (a row per delivery, or a clear per pass)."""
    from server.clients import gdrive, gdrive_push
    from server.knowledge.app import source_requests, source_sync
    from server.knowledge.store import source_requests as markers
    from server.settings import settings
    from tests.integration.test_source_push import _push_app

    org, name = unique_org("ksreq-push"), "decks"
    drive = _Drive(f"1{uuid.uuid4().hex}")
    drive.edited = True
    monkeypatch.setattr(gdrive, "access_token", AsyncMock(return_value="tok"))
    monkeypatch.setattr(gdrive, "get_client", lambda: drive.client)
    monkeypatch.setattr(gdrive_push, "member_drives", AsyncMock(return_value=set()))
    monkeypatch.setattr(gdrive_push, "stop", AsyncMock())

    async def _watch(token: str, **body: Any) -> dict[str, Any]:
        return {
            "id": body["channel_id"],
            "token": body["channel_token"],
            "resource_id": "resource",
            "drive_id": body["drive_id"],
            "expiration": time.time() + 3600,
        }

    monkeypatch.setattr(gdrive_push, "watch", _watch)
    # The worker's clock and the turns' wall clock, moved by the test; the event loop
    # and ClickHouse keep their own.
    start = datetime.now(UTC).replace(microsecond=0)
    clock = SimpleNamespace(t=0.0)
    monkeypatch.setattr(source_requests, "_PROCESS", source_requests._Process())
    monkeypatch.setattr(source_requests, "time", SimpleNamespace(monotonic=lambda: clock.t))
    monkeypatch.setattr(
        source_sync, "_now_iso", lambda: (start + timedelta(seconds=clock.t)).isoformat()
    )
    scan, write = markers.page, markers.write
    written: list[bool] = []

    async def _own(after: tuple[str, str, str]) -> list[tuple[str, str, str]]:
        return [m for m in await scan(after) if m[0] == org]

    async def _counted(org_: str, ns: str, name_: str, *, pending: bool) -> None:
        written.append(pending)
        await write(org_, ns, name_, pending=pending)

    monkeypatch.setattr(markers, "page", _own)
    monkeypatch.setattr(markers, "write", _counted)
    gap_s = settings.knowledge_source_sync_request_gap_seconds
    assert gap_s == 120  # ten minutes hold five gaps: six turns at most
    async with _push_app(mint_test_token, monkeypatch, org=org, namespace=NS) as admin:
        await admin.post("namespace.register", owner_email="test-suite")
        await admin.post(
            "knowledge.source.add",
            name=name,
            kind="gdrive",
            items=[{"type": "folder", "id": FOLDER}],
            credential=KEY,
        )
        setup = await admin.post("knowledge.source.push_configure", name=name)
        assert setup["status"] == "active" and setup["last_delivery_at"] == ""
        path = httpx.URL(setup["callback_url"]).raw_path.decode()
        registration = await admin.post("knowledge.source.push_status", name=name)
        assert registration["channels"] == 1
        from server.knowledge.app.source_push import _secrets
        from server.knowledge.store import source_push as push_store

        source_id = path.split("/")[-2]
        [channel] = _secrets(await push_store.get(org, NS, source_id))["channels"]
        proof = {
            "X-Goog-Channel-ID": channel["id"],
            "X-Goog-Channel-Token": channel["token"],
            "X-Goog-Resource-ID": channel["resource_id"],
            "X-Goog-Resource-State": "change",
        }
        turns = 0
        for delivery in range(200):
            clock.t = 3.0 * delivery
            answer = await admin.client.post(path, headers=proof)
            assert answer.status_code == 200, answer.text
            result = await source_requests.run_once()
            assert result.failed == 0, result.errors
            turns += result.synced
        clock.t = 600.0
        turns += (await source_requests.run_once()).synced
        # One turn per gap, each from one `pending` row and one clear.
        assert 2 <= turns <= 6 and drive.listings == turns
        assert len(written) <= 2 * turns and written.count(True) == turns
        assert _documents(ch_client, org) == 1
        status = await admin.post("knowledge.source.push_status", name=name)
        assert datetime.fromisoformat(status["last_delivery_at"]).tzinfo is not None
        sync = (await admin.post("knowledge.source.inspect", name=name))["sync"]
        assert sync["last_synced_at"] and sync["status"] == "ok"
        uri = f"https://docs.example.com/document/d/{drive.file_id}/edit"
        await admin.post("knowledge.delete", source_uri=uri)
    await drive.client.aclose()
