"""A source's retention against a running server and a real ClickHouse: a deleting change
is previewed, refused without the source's name or with a stale hash, confirmed as a
pending change a viewer sees without its values, cancelled, and once its hour has passed
applied by the governance pass, which removes the documents past retention and leaves
the rest. The transcripts are written in-process as the sync worker writes them, and the
pass runs in-process (`knowledge_source_governance`'s `run_pass`)."""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._payloads import _post
from tests.integration._resources import unique_org
from tests.integration._sources import due_now, live

ORG = unique_org("src-retention")
NAME = "board-calls"
OP = "knowledge.source.set_retention"


def _seed(
    ch_client: Any, ns: str, source_id: str, *, name: str = NAME, mode: str = "shared"
) -> None:
    """A recording source, as an add stores it (an add needs a reachable store); a
    `connected` one keeps its copies with each reader."""
    config = {"provider": "zoom", "ids": ["84512345678"]}
    row = [ORG, ns, name, source_id, "recording", json.dumps(config), "not-sealed", "ana", True]
    ch_client.insert(
        "loom.knowledge_sources",
        [[*row, mode]],
        column_names=[
            "org",
            "namespace",
            "name",
            "source_id",
            "kind",
            "config_json",
            "credential_enc",
            "created_by",
            "active",
            "credential_mode",
        ],
    )


async def _write(ns: str, uri: str, at: datetime) -> None:
    """One transcript as a recording turn writes it, with its meeting's start as its item
    time."""
    from server.knowledge.app import source_sync
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import sources as store
    from server.memory.domain.provenance import pipeline_actor

    src = await store.get_source(ORG, ns, NAME)
    assert src is not None
    item = {"id": uri.rsplit("/", 1)[-1], "name": uri, "modifiedTime": at.isoformat()}
    with pipeline_actor(SYNC_WORKER_ACTOR):
        written = await source_sync.write_document(
            src,
            item,
            uri,
            f"Speaker 1: the board reviewed item {uri}.",
            ingested_format="transcript",
            extra_metadata={"source_item_type": "meeting_transcript"},
            source_date=at.isoformat(),
        )
    assert written


@pytest.mark.asyncio
async def test_a_deleting_change_is_previewed_confirmed_cancelled_and_applied(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client
    from server.knowledge.workers import source_governance as worker

    ns = f"sr-{uuid.uuid4().hex[:8]}"
    url = control_plane_url
    admin = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"], subject="ana@acme.com")
    viewer = mint_test_token(org=ORG, namespaces=[ns], roles=["viewer"], subject="vic@acme.com")
    at = {"org": ORG, "namespace": ns, "name": NAME}
    _seed(ch_client, ns, str(uuid.uuid4()))
    now = datetime.now(UTC)
    old = [f"https://acme.zoom.us/rec/{ns}/old-{n}" for n in range(2)]
    recent = f"https://acme.zoom.us/rec/{ns}/recent"
    await get_client().connect()
    for uri in old:
        await _write(ns, uri, now - timedelta(days=40))
    await _write(ns, recent, now - timedelta(days=5))

    # Only an admin changes a source's retention.
    refused = _post(url, viewer, OP, {**at, "retention_days": 30, "dry_run": True})
    assert refused.status_code == 403, refused.text[:300]

    preview = _post(url, admin, OP, {**at, "retention_days": 30, "dry_run": True})
    assert preview.status_code == 200, preview.text[:300]
    would = preview.json()["would_delete"]
    assert (would["documents"], would["by_type"]["meeting_transcript"]) == (2, 2)
    assert would["restorable"] is False and len(would["preview_sha256"]) == 64
    assert preview.json()["changed"] is False

    unnamed = _post(url, admin, OP, {**at, "retention_days": 30})
    assert unnamed.status_code == 422, unnamed.text[:300]
    detail = unnamed.json()["detail"]
    assert detail["code"] == "CONFIRM_REQUIRED" and detail["would_delete"]["documents"] == 2
    assert detail["would_delete"]["preview_sha256"] == ""

    stale = _post(
        url, admin, OP, {**at, "retention_days": 30, "confirm": NAME, "preview_sha256": "0" * 64}
    )
    assert stale.status_code == 409, stale.text[:300]
    assert stale.json()["detail"]["reason"] == "preview_stale"

    confirm = {**at, "retention_days": 30, "confirm": NAME}
    opened = _post(url, admin, OP, {**confirm, "preview_sha256": would["preview_sha256"]})
    assert opened.status_code == 200, opened.text[:300]
    change = opened.json()["pending_change"]
    assert opened.json()["changed"] is True and change["documents"] == 2
    assert opened.json()["retention_days"] == 0  # in force only once the hour has passed

    # A viewer sees the pending change without its values; an admin sees them.
    listed = _post(url, viewer, "knowledge.source.list", {"org": ORG, "namespace": ns})
    [seen] = [s for s in listed.json()["sources"] if s["name"] == NAME]
    assert [c["id"] for c in seen["pending_changes"]] == [change["id"]]
    assert seen["pending_changes"][0].get("previous") is None
    shown = _post(url, admin, "knowledge.source.inspect", at).json()
    assert shown["pending_changes"][0]["next"]["retention_days"] == 30

    busy = _post(url, admin, OP, {**at, "retention_days": 20, "dry_run": True})
    assert busy.status_code == 409 and busy.json()["detail"]["reason"] == "change_pending"
    unknown = _post(url, admin, OP, {**at, "cancel_pending": "pc_999"})
    assert unknown.status_code == 404, unknown.text[:300]
    assert unknown.json()["detail"]["reason"] == "change_not_found"

    cancelled = _post(url, admin, OP, {**at, "cancel_pending": change["id"]})
    assert cancelled.status_code == 200, cancelled.text[:300]
    assert cancelled.json()["restored"] == "Retention goes back to none."
    assert _post(url, admin, "knowledge.source.inspect", at).json()["pending_changes"] == []

    # Confirmed again, and due: the pass applies it and removes what retention passed.
    again = _post(url, admin, OP, {**at, "retention_days": 30, "dry_run": True}).json()
    reopened = _post(
        url, admin, OP, {**confirm, "preview_sha256": again["would_delete"]["preview_sha256"]}
    )
    assert reopened.status_code == 200, reopened.text[:300]
    due_now(ch_client, ORG, ns, NAME, reopened.json()["pending_change"]["id"])
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and any(live(url, admin, ORG, ns, uri) for uri in old):
        await worker.run_pass()
    assert not any(live(url, admin, ORG, ns, uri) for uri in old)
    assert live(url, admin, ORG, ns, recent)
    after = _post(url, admin, "knowledge.source.inspect", at).json()
    assert (after["retention_days"], after["pending_changes"]) == (30, [])

    # A longer retention deletes nothing more and is in force at once; none is too.
    lengthened = _post(url, admin, OP, {**at, "retention_days": 60})
    assert lengthened.status_code == 200, lengthened.text[:300]
    assert lengthened.json()["previous"] == {
        "retention_days": 30,
        "retention_scope": "all",
        "follow_store": False,
    }
    off = _post(url, admin, OP, {**at, "retention_days": 0})
    assert off.status_code == 200 and off.json()["retention_days"] == 0


@pytest.mark.asyncio
async def test_a_connected_or_unknown_source_takes_no_retention(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    ns = f"sr-{uuid.uuid4().hex[:8]}"
    admin = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"], subject="ana@acme.com")
    at = {"org": ORG, "namespace": ns}
    missing = _post(control_plane_url, admin, OP, {**at, "name": "nope", "retention_days": 30})
    assert missing.status_code == 404, missing.text[:300]
    sent = {**at, "name": "nope", "cancel_pending": "pc_1", "retention_days": 30}
    alone = _post(control_plane_url, admin, OP, sent)
    assert alone.status_code == 422, alone.text[:300]
    # A connected source keeps its copies with each reader: nothing here to govern.
    _seed(ch_client, ns, str(uuid.uuid4()), name="my-calls", mode="connected")
    connected = _post(
        control_plane_url, admin, OP, {**at, "name": "my-calls", "retention_days": 30}
    )
    assert connected.status_code == 422, connected.text[:300]
    assert connected.json()["detail"]["reason"] == "not_governable"
    # Another org's admin learns nothing about the source.
    other = mint_test_token(org=unique_org("src-other"), namespaces=[ns], roles=["admin"])
    foreign = _post(control_plane_url, other, OP, {**at, "name": NAME, "retention_days": 30})
    assert foreign.status_code in (403, 404), foreign.text[:300]
