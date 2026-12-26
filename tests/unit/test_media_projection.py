"""The transcription a dry run of an add and a check project
(server/knowledge/app/media_projection.py): the hours of audio and video one window
transcribes, whether the namespace's daily quota covers them, the first sync or backfill
at that quota, what a priced remote transcriber charges, the route it goes to, and the
floor it answers when the probe's bound or a rate limit cuts its count. A Drive source's
store answers through stubbed client functions; a recording source's through the meeting
store of tests/fixtures/recording_store.py."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.clients import gdrive, recording
from server.clients._vendor import RateLimited, Unreachable
from server.core import instances
from server.knowledge.api.models_sources import KnowledgeSourceTranscription
from server.knowledge.app import (
    extractors,
    media_projection,
    source_controls,
    source_probes,
    source_rules,
)
from server.knowledge.domain import media, rolling
from server.knowledge.domain import source_controls as controls_domain
from server.knowledge.domain.source_controls import ControlsUnreadable
from server.knowledge.domain.source_rules import Rule, RuleSet, RulesUnreadable, parse_rule
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import settings
from tests.fixtures.recording_store import RecordingStore

ORG, NS = "acme", "eng"
HOUR_MS = 3_600_000
# A file the store gives no length for, of half an hour at the assumed bitrate.
HALF_HOUR_BYTES = media_projection.ASSUMED_BYTES_PER_S * 1800
ZOOM_KEY = '{"account_id": "acc", "client_id": "zc", "client_secret": "zs"}'
# The route reading the fixture `routed` stands in for.
MEDIA_ROUTE = extractors.media_route


@pytest.fixture(autouse=True)
def routed(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Every replica transcribes a source's media (`gate`; None: the replicas cannot be
    read), and a route takes each format: the backend it answers (`backend`; None: no
    route) and the longest media it takes (`max_s`), or ExtractorUnavailable (`down`).
    `slow` makes the replicas' read a request, which a bound already passed cuts."""
    state: dict[str, Any] = {
        "gate": True,
        "backend": "local",
        "max_s": 43_200,
        "down": False,
        "slow": False,
        "asked": [],
    }

    async def fleet_state(migration: int) -> bool | None:
        assert migration == media.SOURCE_MEDIA_MIGRATION
        if state["slow"]:
            await asyncio.sleep(0)
        gate: bool | None = state["gate"]
        return gate

    async def media_route(fmt: str, media_type: str = "") -> Any:
        state["asked"].append((fmt, media_type))
        if state["down"]:
            raise extractors.ExtractorUnavailable("capabilities unread")
        if state["backend"] is None:
            return None
        return SimpleNamespace(backend=state["backend"], max_media_seconds=state["max_s"])

    monkeypatch.setattr(instances, "fleet_state_cached", fleet_state)
    monkeypatch.setattr(extractors, "media_route", media_route)
    monkeypatch.setattr(settings, "knowledge_stt_daily_audio_seconds", 3600)
    monkeypatch.setattr(settings, "knowledge_stt_price_per_minute_usd", None)
    return state


@pytest.fixture(autouse=True)
def governed(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The stored source's retention controls and exclusion rules, as a check's
    projection reads them: a Drive source's defaults and no rule, or the error a read
    raises (`error`); `reads` counts the reads."""
    state: dict[str, Any] = {
        "controls": controls_domain.defaults("gdrive", "src-calls"),
        "rules": [],
        "error": None,
        "reads": 0,
    }

    async def controls_of(src: KnowledgeSource) -> controls_domain.Controls:
        state["reads"] += 1
        if isinstance(state["error"], ControlsUnreadable):
            raise state["error"]
        return state["controls"]

    async def rules_of(src: KnowledgeSource) -> RuleSet:
        if isinstance(state["error"], RulesUnreadable):
            raise state["error"]
        return RuleSet(tuple(state["rules"]), kind=src.kind)

    monkeypatch.setattr(source_controls, "controls_of", controls_of)
    monkeypatch.setattr(source_rules, "rules_of", rules_of)
    return state


def _project(
    src: KnowledgeSource,
    *,
    left_s: float = 30.0,
    credential: str = "key",
    governance: tuple[controls_domain.Controls, RuleSet] | None = None,
    **probe: Any,
) -> KnowledgeSourceTranscription | None:
    """The projection after a probe that found `probe` and left `left_s` of its bound."""

    async def run() -> KnowledgeSourceTranscription | None:
        deadline = asyncio.get_running_loop().time() + left_s
        found = source_probes.Probe(documents=0, deadline=deadline, **probe)
        return await media_projection.project(src, credential, found, governance)

    return asyncio.run(run())


def _answered(src: KnowledgeSource, *, credential: str = "key", **probe: Any) -> tuple[Any, bool]:
    """What an add dry run or a check answers of `src` after a probe that found `probe`:
    its `transcription` and `transcription_unread`."""
    from server.knowledge.app import sources

    async def run() -> tuple[Any, bool]:
        deadline = asyncio.get_running_loop().time() + 30
        found = source_probes.Probe(documents=0, deadline=deadline, **probe)
        return await sources._transcription(src, credential, found)

    return asyncio.run(run())


# ---- a Drive source --------------------------------------------------------------------


def _drive(include: list[str] | None = None, **kw: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="calls",
        kind="gdrive",
        source_id="src-calls",
        config={"folder_ids": ["f1"], "include": include or ["audio", "video"]},
        items=kw.pop("items", [{"type": "folder", "id": "f1"}]),
        credential_enc="",
        **kw,
    )


def _video(file_id: str, millis: int, **f: str) -> dict[str, Any]:
    return {
        "id": file_id,
        "mimeType": "video/mp4",
        "videoMediaMetadata": {"durationMillis": str(millis)},
        **f,
    }


def _audio(file_id: str, size: int | None = HALF_HOUR_BYTES, **more: str) -> dict[str, Any]:
    f: dict[str, Any] = {"id": file_id, "mimeType": "audio/mpeg", **more}
    if size is not None:
        f["size"] = str(size)
    return f


def _days_ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rule(kind: str, value: dict[str, str]) -> Rule:
    rule_kind, stored, keys = parse_rule("gdrive", kind, value, "")
    return Rule("r_1", rule_kind, stored, keys, "", "", datetime.now(UTC))


class Drive:
    """What the stubbed Drive client answers: each listing query's files and whether the
    store searched them whole, each file item's metadata, and an error any read raises."""

    def __init__(self) -> None:
        self.files: list[dict[str, Any]] = []
        self.whole = True
        self.items: dict[str, dict[str, Any]] = {}
        self.error: Exception | None = None
        self.queries: list[tuple[str, str, int | None]] = []
        self.after: list[str] = []  # each listing's `modified_after`
        self.looked_up: list[str] = []


@pytest.fixture
def drive(monkeypatch: pytest.MonkeyPatch) -> Drive:
    d = Drive()

    async def access_token(account: Any) -> str:
        return "tok"

    async def list_query(
        token: Any,
        query: str,
        *,
        drive_id: str = "",
        modified_after: str = "",
        limit: int | None = None,
        **kw: Any,
    ) -> tuple[list[dict[str, Any]], bool]:
        await asyncio.sleep(0)  # a request: the bound may end here
        if d.error is not None:
            raise d.error
        d.queries.append((query, drive_id, limit))
        d.after.append(modified_after)
        assert "videoMediaMetadata(durationMillis)" in kw["fields"]
        return list(d.files), d.whole

    async def file_meta(token: Any, file_id: str, *, fields: str) -> dict[str, Any]:
        assert "trashed" not in fields.split(","), "file_meta asks for trashed itself"
        d.looked_up.append(file_id)
        if file_id not in d.items:
            raise gdrive.NotFound(f"file {file_id}: http_404")
        return d.items[file_id]

    monkeypatch.setattr(gdrive, "parse_service_account", lambda credential: credential)
    monkeypatch.setattr(gdrive, "access_token", access_token)
    monkeypatch.setattr(gdrive, "list_query", list_query)
    monkeypatch.setattr(gdrive, "file_meta", file_meta)
    return d


def test_three_drive_files_project_two_hours_a_window_estimated_by_size(drive: Drive) -> None:
    """A video of its own length and two audio files of their size: 2.0 h of files,
    estimated, each transcribed again every 26 days (the default 48 h margin), so 2.2 h a
    28-day window, which a quota of an hour a day covers and the first sync takes two
    days of."""
    drive.files = [_video("v1", HOUR_MS), _audio("a1"), _audio("a2")]
    got = _project(_drive())
    assert got is not None
    assert (got.audio_hours_per_window, got.window_days) == (2.2, rolling.DEFAULT_DAYS)
    assert (got.files_counted, got.estimated, got.cut) == (3, True, False)
    assert (got.daily_quota_hours, got.fits) == (1.0, True)
    assert (got.backfill_hours, got.backfill_days, got.backfill_days_at_quota) == (2.0, None, 2)
    assert (got.route, got.cost_usd_per_window, got.backfill_cost_usd) == ("local", None, None)
    [(query, drive_id, limit)] = drive.queries
    assert "'f1' in parents" in query and "audio/" in query and "video/" in query
    assert (drive_id, limit) == ("", media_projection.PROJECTION_FILES)


@pytest.mark.parametrize(("files", "fits", "window"), [(27, True, 28.0), (28, False, 30.2)])
def test_the_files_fit_when_the_quota_transcribes_them_before_a_copy_expires(
    drive: Drive,
    routed: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    files: int,
    fits: bool,
    window: float,
) -> None:
    """Fails when the quota is held against the window rather than a copy's life: at an
    hour a day, a 28-day window's copies expire at 27 days, so 27 hours of video fit and
    28 do not. Fails too when files that fit are projected and priced at their 26-day
    re-derive age, 29.1 hours a window, past the 28 the quota transcribes in it: a job the
    quota holds waits, so the window transcribes those 28. Files that do not fit are
    projected at the hours they ask for."""
    routed["backend"] = "openai_compatible"
    monkeypatch.setattr(settings, "knowledge_stt_price_per_minute_usd", 0.006)
    drive.files = [_video(f"v{n}", HOUR_MS) for n in range(files)]
    got = _project(_drive())
    assert got is not None and (got.backfill_days_at_quota, got.fits) == (files, fits)
    assert got.audio_hours_per_window == window
    assert got.cost_usd_per_window == round(window * 60 * 0.006, 2)


def test_a_window_the_quota_cannot_transcribe_does_not_fit(
    drive: Drive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """30 hours of video against an hour a day over a 28-day window does not fit; at a
    quota of 0 nothing fits and the first sync never ends."""
    drive.files = [_video(f"v{n}", HOUR_MS) for n in range(30)]
    got = _project(_drive())
    assert got is not None and (got.audio_hours_per_window, got.fits) == (32.3, False)
    assert (got.estimated, got.backfill_days_at_quota) == (False, 30)
    monkeypatch.setattr(settings, "knowledge_stt_daily_audio_seconds", 0)
    got = _project(_drive())
    assert got is not None and (got.daily_quota_hours, got.fits) == (0.0, False)
    assert got.backfill_days_at_quota is None


def test_a_two_day_window_transcribes_each_file_every_twelve_hours(drive: Drive) -> None:
    """Fails when a 2-day window is projected as transcribing each file once in it: its
    copies are derived again at half their 24-hour life, so 1.5 h of audio is 6.0 h a
    window, and at an hour a day the copies expire before they are transcribed again."""
    drive.files = [_video("v1", HOUR_MS), _audio("a1")]
    got = _project(_drive(kind_options={rolling.DAYS_KEY: 2}))
    assert got is not None
    assert (got.audio_hours_per_window, got.window_days, got.backfill_hours) == (6.0, 2, 1.5)
    assert (got.backfill_days_at_quota, got.fits) == (2, False)


def test_the_widest_margin_transcribes_each_file_every_three_weeks(
    drive: Drive, routed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the rolling margin is left out: at 168 hours a 28-day window's copies
    are derived again at 21 days, so 3.0 h of video is 4.0 h a window, which costs 1.44
    USD at 0.006 USD a minute, and the first sync 1.08."""
    routed["backend"] = "openai_compatible"
    monkeypatch.setattr(settings, "knowledge_stt_price_per_minute_usd", 0.006)
    monkeypatch.setattr(settings, "knowledge_source_rolling_margin_hours", 168)
    drive.files = [_video(f"v{n}", HOUR_MS) for n in range(3)]
    got = _project(_drive())
    assert got is not None and (got.audio_hours_per_window, got.fits) == (4.0, True)
    assert (got.cost_usd_per_window, got.backfill_cost_usd) == (1.44, 1.08)


def test_the_window_is_the_sources_rolling_days(drive: Drive) -> None:
    drive.files = [_video("v1", HOUR_MS)]
    got = _project(_drive(kind_options={rolling.DAYS_KEY: 14}))
    assert got is not None and got.window_days == 14


@pytest.mark.parametrize(
    "kind_options",
    [
        {rolling.DAYS_KEY: 14, rolling.REDERIVE_KEY: False},
        {rolling.ATTESTATION_KEY: {"at": "2026-01-01T00:00:00+00:00", "sha256": "0" * 64}},
    ],
    ids=["strict", "not-rolling"],
)
def test_a_source_whose_copies_are_not_derived_again_projects_its_first_sync_alone(
    drive: Drive, monkeypatch: pytest.MonkeyPatch, kind_options: dict[str, Any]
) -> None:
    """Fails when a strict window's source, whose copies are removed at their window's end
    and not transcribed again, or a source that is not rolling, whose copies are kept, is
    projected as transcribing every file each window and warned that its copies expire
    first: each file is transcribed once, so only the first sync counts."""
    monkeypatch.setattr(settings, "knowledge_stt_price_per_minute_usd", 0.006)
    drive.files = [_video(f"v{n}", HOUR_MS) for n in range(30)]
    got = _project(_drive(kind_options=kind_options))
    assert got is not None
    assert (got.audio_hours_per_window, got.window_days, got.fits) == (None, None, True)
    assert (got.backfill_hours, got.backfill_days_at_quota) == (30.0, 30)
    assert got.cost_usd_per_window is None


@pytest.mark.parametrize("cut_by", ["incomplete", "recursive", "bound"])
def test_a_count_it_could_not_finish_is_a_floor(
    drive: Drive, monkeypatch: pytest.MonkeyPatch, cut_by: str
) -> None:
    """A search the store did not finish, a recursive folder's subfolders it does not
    walk, or more files than one projection counts: the hours counted, marked cut."""
    drive.files = [_video(f"v{n}", HOUR_MS) for n in range(3)]
    items = [{"type": "folder", "id": "f1", "recursive": cut_by == "recursive"}]
    drive.whole = cut_by != "incomplete"
    if cut_by == "bound":
        monkeypatch.setattr(media_projection, "PROJECTION_FILES", 2)
    got = _project(_drive(items=items))
    assert got is not None and got.cut
    counted = 2 if cut_by == "bound" else 3
    assert (got.files_counted, got.backfill_hours) == (counted, float(counted))


def test_a_listing_stopped_short_is_a_floor_when_its_files_were_already_counted(
    drive: Drive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a listing that stopped past what was left of the bound, all of whose
    files an earlier listing counted (a folder inside a listed shared drive), is answered
    whole: its pages left are unread."""
    monkeypatch.setattr(media_projection, "PROJECTION_FILES", 4)
    drive.files = [_video(f"v{n}", HOUR_MS) for n in range(3)]
    items = [{"type": "folder", "id": "f1"}, {"type": "shared_drive", "id": "d1"}]
    got = _project(_drive(items=items))
    assert got is not None
    assert [(drive_id, limit) for _, drive_id, limit in drive.queries] == [("", 4), ("d1", 1)]
    assert (got.files_counted, got.cut) == (3, True)


def test_file_items_are_read_one_by_one_and_only_media_counts(drive: Drive) -> None:
    """A listed file is counted once; a file item out of a listing is read on its own, a
    trashed one, one of another kind and one the account no longer sees count nothing,
    a file the store gives no length for counts by its size, estimated, and one it gives
    neither a length nor a size for counts as none, a floor."""
    drive.files = [_video("v1", HOUR_MS)]
    drive.items = {
        "v1": _video("v1", HOUR_MS),
        "a1": _audio("a1"),
        "a2": _audio("a2", size=None),
        "t1": {**_audio("t1"), "trashed": True},
        "d1": {"id": "d1", "mimeType": "application/pdf", "size": "9000"},
    }
    items = [{"type": "folder", "id": "f1"}] + [
        {"type": "file", "id": i} for i in ("v1", "a1", "a2", "t1", "d1", "gone")
    ]
    got = _project(_drive(items=items))
    assert got is not None
    assert drive.looked_up == ["a1", "a2", "t1", "d1", "gone"]
    assert (got.files_counted, got.backfill_hours, got.estimated, got.cut) == (3, 1.5, True, True)


def test_a_source_that_transcribes_nothing_projects_nothing(
    drive: Drive, routed: dict[str, Any]
) -> None:
    assert _answered(_drive(include=["docs", "pdf"])) == (None, False)
    assert _answered(_drive(credential_mode="crawl")) == (None, False)
    assert drive.queries == [] and routed["asked"] == []


@pytest.mark.parametrize(
    ("backend", "price", "gate", "down", "route"),
    [
        ("local", 0.006, True, False, "local"),
        ("openai_compatible", 0.006, True, False, "remote"),
        ("openai_compatible", None, True, False, "unpriced"),
        (None, 0.006, True, False, "none"),
        ("local", 0.006, False, False, "none"),
        ("local", 0.006, None, False, "unread"),  # the replicas cannot be read
        ("local", 0.006, True, True, "unread"),
    ],
)
def test_the_route_decides_the_cost(
    drive: Drive,
    routed: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    backend: str | None,
    price: float | None,
    gate: bool | None,
    down: bool,
    route: str,
) -> None:
    """Ten hours at 0.006 USD a minute cost 3.60 on a priced remote route, and the 10.8
    hours a window transcribes 3.89; nothing is said of cost on any other route, and the
    hours are counted whatever the route."""
    routed.update(backend=backend, gate=gate, down=down)
    monkeypatch.setattr(settings, "knowledge_stt_price_per_minute_usd", price)
    drive.files = [_video(f"v{n}", HOUR_MS) for n in range(10)]
    got = _project(_drive())
    assert got is not None and (got.route, got.backfill_hours) == (route, 10.0)
    assert got.audio_hours_per_window == 10.8
    remote = route == "remote"
    assert (got.cost_usd_per_window, got.backfill_cost_usd) == (
        (3.89, 3.6) if remote else (None, None)
    )
    if gate and not down:
        assert routed["asked"] == [("audio", ""), ("video", "")]


# Fails when a file a turn never transcribes is counted: one past the byte bound is given
# up `too_large` before any job, and a job fails one past the length bound `too_long`.
def test_a_file_past_a_transcription_bound_counts_nothing(
    drive: Drive, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_stt_max_media_bytes", HALF_HOUR_BYTES)
    monkeypatch.setattr(settings, "knowledge_stt_max_media_seconds", 2 * 3600)
    drive.files = [
        _video("v1", HOUR_MS),
        _video("v2", 3 * HOUR_MS),  # past the length bound
        _audio("a1"),
        _audio("a2", HALF_HOUR_BYTES + 1),  # past the byte bound
    ]
    got = _project(_drive())
    assert got is not None and (got.files_counted, got.backfill_hours) == (2, 1.5)


# Fails when a file is counted at the setting's length bound alone: a job takes no media
# longer than its route declares either, so a 3-hour video a 2-hour route takes counts
# nothing. With no route read, the setting's bound holds.
def test_a_file_past_its_routes_length_bound_counts_nothing(
    drive: Drive, routed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_stt_max_media_seconds", 4 * 3600)
    routed["max_s"] = 2 * 3600
    drive.files = [_video("v1", HOUR_MS), _video("v2", 3 * HOUR_MS)]
    got = _project(_drive())
    assert got is not None and (got.files_counted, got.backfill_hours) == (1, 1.0)
    routed["down"] = True
    got = _project(_drive())
    assert got is not None and (got.route, got.files_counted, got.backfill_hours) == (
        "unread",
        2,
        4.0,
    )


# Fails when a shared drive the account left makes the whole projection unread: a turn
# notes that item and lists the others. Fails too when a folder listing it does not find
# counts nothing, which fails a turn.
def test_a_shared_drive_the_account_left_counts_nothing_and_the_rest_are_counted(
    drive: Drive, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = gdrive.list_query

    async def list_query(token: Any, query: str, *, drive_id: str = "", **kw: Any) -> Any:
        if drive_id == "d-left":
            raise gdrive.NotFound("shared drive d-left: http_404")
        return await listed(token, query, drive_id=drive_id, **kw)

    monkeypatch.setattr(gdrive, "list_query", list_query)
    drive.files = [_video("v1", HOUR_MS)]
    items = [{"type": "folder", "id": "f1"}, {"type": "shared_drive", "id": "d-left"}]
    got = _project(_drive(items=items))
    assert got is not None and (got.files_counted, got.backfill_hours) == (1, 1.0)
    drive.error = gdrive.NotFound("folder f1: http_404")
    assert _project(_drive(items=items)) is None


def test_a_media_type_route_takes_a_drive_sources_kind(
    drive: Drive, routed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a Drive source's kinds are routed by their format alone: a transcriber
    keyed by `audio/mpeg` takes every MP3 a turn lists, so the projection reads its route
    and does not answer `none`."""

    async def capabilities(url: str) -> extractors.Capabilities:
        assert url == "https://stt.example.com"
        media_caps: Any = SimpleNamespace(backend="local", max_media_seconds=7200)
        return extractors.Capabilities("stt", frozenset({"audio"}), 1, media={"audio": media_caps})

    monkeypatch.setattr(extractors, "media_route", MEDIA_ROUTE)
    monkeypatch.setattr(extractors, "capabilities", capabilities)
    monkeypatch.setattr(
        settings, "document_extractors_json", '{"audio/mpeg": "https://stt.example.com"}'
    )
    drive.files = [_audio("a1")]
    got = _project(_drive())
    assert got is not None and (got.route, got.files_counted) == ("local", 1)


def test_files_past_the_retention_are_neither_listed_nor_counted(
    drive: Drive, governed: dict[str, Any]
) -> None:
    """Fails when the count takes files the source's retention keeps out of every turn:
    under 30 days over every item, the listing asks for files changed since the cutoff
    and a file item older than it counts nothing. Under a Drive source's default scope,
    discussions, a media file is not kept out, so every file counts."""
    governed["controls"] = dataclasses.replace(
        governed["controls"], retention_days=30, retention_scope="all"
    )
    drive.files = [_video("v1", HOUR_MS, modifiedTime=_days_ago(2))]
    drive.items = {
        "a1": _audio("a1", modifiedTime=_days_ago(40)),
        "a2": _audio("a2", modifiedTime=_days_ago(3)),
    }
    items = [{"type": "folder", "id": "f1"}] + [{"type": "file", "id": i} for i in ("a1", "a2")]
    got = _project(_drive(items=items))
    assert got is not None and (got.files_counted, got.backfill_hours) == (2, 1.5)
    [after] = drive.after
    assert _days_ago(30.001) < after < _days_ago(29.999)
    governed["controls"] = dataclasses.replace(governed["controls"], retention_scope="discussions")
    drive.after.clear()
    got = _project(_drive(items=items))
    assert got is not None and (got.files_counted, drive.after) == (3, [""])


def test_files_an_exclusion_rule_keeps_out_are_not_counted(
    drive: Drive, governed: dict[str, Any]
) -> None:
    """Fails when the count takes the files a title rule keeps out of every turn, listed
    or a file item: a check counts by the stored rules, a dry run of an add by the rules
    it sets, with no stored one read."""
    drive.files = [
        _video("v1", HOUR_MS, name="Salary review.mp4"),
        _video("v2", HOUR_MS, name="Standup.mp4"),
    ]
    drive.items = {"a1": _audio("a1", name="salary-2026.mp3")}
    items = [{"type": "folder", "id": "f1"}, {"type": "file", "id": "a1"}]
    rule = _rule("title_contains", {"text": "salary"})
    governed["rules"] = [rule]
    got = _project(_drive(items=items))
    assert got is not None and (got.files_counted, got.backfill_hours) == (1, 1.0)
    governed.update(rules=[], reads=0)
    added = (controls_domain.defaults("gdrive", ""), RuleSet((rule,), kind="gdrive"))
    got = _project(_drive(items=items), governance=added)
    assert got is not None and (got.files_counted, governed["reads"]) == (1, 0)


@pytest.mark.parametrize(
    "error",
    [ControlsUnreadable("the controls could not be read"), RulesUnreadable("r_2 does not decode")],
    ids=["controls", "rules"],
)
def test_a_gate_it_cannot_read_answers_no_projection(
    drive: Drive, governed: dict[str, Any], error: Exception
) -> None:
    """Fails when stored retention or rules that cannot be read are taken for none: no turn
    runs past them, so the count is unread."""
    governed["error"] = error
    drive.files = [_video("v1", HOUR_MS)]
    assert _answered(_drive()) == (None, True)


def test_a_failed_listing_answers_none_and_a_rate_limit_or_the_bound_a_floor(
    drive: Drive,
) -> None:
    drive.files = [_video("v1", HOUR_MS)]
    drive.error = Unreachable("listing: no answer")
    assert _project(_drive()) is None
    drive.error = RateLimited("listing: http_429", status=429)
    got = _project(_drive())
    assert got is not None and got.cut and got.files_counted == 0
    drive.error = None
    got = _project(_drive(), left_s=-1.0)
    assert got is not None and got.cut


def test_an_answer_tells_a_projection_it_could_not_read_from_none(drive: Drive) -> None:
    """Fails when a source that transcribes, whose listing failed, answers as one that
    transcribes nothing: `transcription_unread` tells them apart."""
    drive.files = [_video("v1", HOUR_MS)]
    drive.error = Unreachable("listing: no answer")
    assert _answered(_drive()) == (None, True)
    assert _answered(_drive(include=["docs"])) == (None, False)
    drive.error = None
    got, unread = _answered(_drive())
    assert got is not None and got.backfill_hours == 1.0 and not unread


# ---- a recording source ------------------------------------------------------------------

USERS = [f"person{n}@example.com" for n in range(50)]


def _recording(**config: Any) -> KnowledgeSource:
    base = {"provider": "zoom", "scope": "users", "users": USERS, "transcribe": True}
    return KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="team-calls",
        kind="recording",
        source_id="src-team-calls",
        config=base | config,
        credential_enc="",
    )


def _meeting(store: RecordingStore, uuid: str, minutes: int, **kw: Any) -> dict[str, Any]:
    return store.meeting(uuid, _days_ago(3), **kw) | {"duration": minutes}


class Recordings:
    """The meeting store, answered with `latency_s` a request, and each meeting
    instance's recording by uuid, which the store fake leaves out."""

    def __init__(self, store: RecordingStore) -> None:
        self.store = store
        self.instances: dict[str, dict[str, Any]] = {}

    async def answer(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.removeprefix("/v2/").split("/")
        if (
            request.url.host == "api.zoom.us"
            and parts[0] == "meetings"
            and parts[-1] == ("recordings")
        ):
            await asyncio.sleep(self.store.latency_s)
            self.store.requests.append(request)
            uuid = parts[1]
            found = self.instances.get(uuid)
            return httpx.Response(200, json=found) if found else httpx.Response(404, json={})
        return await self.store.answer_slowly(request)

    def instance_reads(self) -> list[str]:
        return [
            r.url.path.split("/")[3]
            for r in self.store.requests
            if r.url.path.startswith("/v2/meetings/") and r.url.path.endswith("/recordings")
        ]


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, draw_scope: Any) -> Iterator[Recordings]:
    s = RecordingStore()
    for n, email in enumerate(USERS):
        s.add_user(f"u-{n}", email)
    held = Recordings(s)
    client = httpx.AsyncClient(transport=httpx.MockTransport(held.answer))
    monkeypatch.setattr(recording, "get_client", lambda: client)
    yield held


def test_a_scope_of_fifty_people_read_twenty_scales_their_hours(store: Recordings) -> None:
    """The probe listed the first person's newest month; the projection lists the next
    19, never the first again and never the store's users, and scales the 20 people's
    hours to the 50 the scope reads: estimated, since 30 were not read, and not cut, since
    no count stopped."""
    s = store.store
    for n, email in enumerate(USERS[:20]):
        s.add_meeting(email, _meeting(s, f"m-{n}", 60, transcript=False))
    first = [_meeting(s, "m-0", 60, transcript=False)]
    source = _recording()
    got = _project(source, credential=ZOOM_KEY, listed=first, users=50, scope_users=USERS[:20])
    assert got is not None
    assert [user for user, *_ in s.listings()] == USERS[1:20]
    assert s.user_listings() == []
    assert (got.files_counted, got.audio_hours_per_window) == (20, 50.0)
    assert (got.cut, got.estimated, got.window_days, got.backfill_days) == (False, True, 30, 30)


def test_a_scope_whose_people_were_not_read_is_cut_and_not_scaled(store: Recordings) -> None:
    """Fails when hours read from no one are scaled or answered as an estimate: the probe
    read none of the scope's three people, so the answer is what was counted, a floor."""
    got = _project(_recording(), credential=ZOOM_KEY, listed=[], users=3, scope_users=[])
    assert got is not None and store.store.requests == []
    assert (got.files_counted, got.audio_hours_per_window) == (0, 0.0)
    assert (got.cut, got.estimated) == (True, False)


def test_a_meeting_the_probe_listed_with_no_length_or_size_makes_a_floor(
    store: Recordings,
) -> None:
    """Fails when a meeting of the probe's own listing that names neither a length nor a
    file size is answered as counted whole: it counts as none, so the hours are a floor."""
    s = store.store
    listed = [_meeting(s, "m-0", 60, transcript=False), _meeting(s, "m-1", 0, transcript=False)]
    got = _project(
        _recording(users=USERS[:1]),
        credential=ZOOM_KEY,
        listed=listed,
        users=1,
        scope_users=USERS[:1],
    )
    assert got is not None and s.requests == []
    assert (got.files_counted, got.audio_hours_per_window) == (2, 1.0)
    assert (got.cut, got.estimated) == (True, False)


def test_a_first_listing_the_probe_cut_makes_a_floor(store: Recordings) -> None:
    """Fails when the first person's month, which the probe's page bound cut, is answered
    as whole."""
    s = store.store
    listed = [_meeting(s, "m-0", 60, transcript=False)]
    source = _recording(users=USERS[:1])
    got = _project(
        source,
        credential=ZOOM_KEY,
        listed=listed,
        listed_cut=True,
        users=1,
        scope_users=USERS[:1],
    )
    assert got is not None and got.cut and s.requests == []
    assert (got.files_counted, got.audio_hours_per_window) == (1, 1.0)


def test_a_meeting_with_a_transcript_or_no_media_is_not_counted(store: Recordings) -> None:
    """A meeting whose store transcript is done needs no transcriber; one with no audio
    or video has nothing to send; one with no listed length counts its file's size."""
    s = store.store
    sized = s.meeting("m-3", _days_ago(2), transcript=False)
    sized["recording_files"][0]["file_size"] = HALF_HOUR_BYTES
    transcribed = _meeting(s, "m-1", 60)
    transcribed["recording_files"].append({"id": "v-m-1", "file_type": "MP4"})
    listed = [
        transcribed,
        {**_meeting(s, "m-2", 60, transcript=False), "recording_files": []},
        sized,
    ]
    source = _recording(users=USERS[:1])
    got = _project(source, credential=ZOOM_KEY, listed=listed, users=1, scope_users=USERS[:1])
    assert got is not None and s.requests == []
    assert (got.files_counted, got.audio_hours_per_window, got.estimated) == (1, 0.5, True)
    assert not got.cut


def test_a_meeting_past_a_transcription_bound_counts_nothing(
    store: Recordings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a meeting a turn never transcribes is counted: one past the byte bound
    is given up `too_large` before any job, and a job fails one past the length bound
    `too_long`, as for a file."""
    monkeypatch.setattr(settings, "knowledge_stt_max_media_bytes", HALF_HOUR_BYTES)
    monkeypatch.setattr(settings, "knowledge_stt_max_media_seconds", 2 * 3600)
    s = store.store
    large = _meeting(s, "m-2", 0, transcript=False)
    large["recording_files"][0]["file_size"] = HALF_HOUR_BYTES + 1
    listed = [
        _meeting(s, "m-0", 60, transcript=False),
        _meeting(s, "m-1", 3 * 60, transcript=False),  # past the length bound
        large,  # past the byte bound
    ]
    source = _recording(users=USERS[:1])
    got = _project(source, credential=ZOOM_KEY, listed=listed, users=1, scope_users=USERS[:1])
    assert got is not None and s.requests == []
    assert (got.files_counted, got.audio_hours_per_window) == (1, 1.0)


def test_the_bound_stops_the_listings_and_scales_from_the_people_read(
    store: Recordings,
) -> None:
    """Each request takes 0.5 s and 1.75 s of the probe's bound is left, less than the
    token exchange and the four more people's listings take: the listings stop, and the
    hours of the people read, whoever finished in time, stand for the five the scope reads,
    estimated and not cut, since the people not read may hold more or less than those
    read."""
    s = store.store
    s.latency_s = 0.5
    for n, email in enumerate(USERS[:5]):
        s.add_meeting(email, _meeting(s, f"m-{n}", 60, transcript=False))
    first = [_meeting(s, "m-0", 60, transcript=False)]
    got = _project(
        _recording(users=USERS[:5]),
        credential=ZOOM_KEY,
        left_s=1.75,
        listed=first,
        users=5,
        scope_users=USERS[:5],
    )
    assert got is not None and (got.cut, got.estimated) == (False, True)
    listed = [user for user, *_ in s.listings()]
    assert len(listed) < 4 and listed == USERS[1 : 1 + len(listed)]
    assert (got.files_counted, got.audio_hours_per_window) == (1 + len(listed), 5.0)


def test_a_bound_already_passed_answers_from_what_the_probe_listed(store: Recordings) -> None:
    s = store.store
    first = [_meeting(s, "m-0", 90, transcript=False), _meeting(s, "m-1", 30)]
    got = _project(
        _recording(users=USERS[:4]),
        credential=ZOOM_KEY,
        left_s=-1.0,
        listed=first,
        users=4,
        scope_users=USERS[:4],
    )
    assert got is not None and (got.cut, got.estimated) == (False, True) and s.requests == []
    assert (got.files_counted, got.audio_hours_per_window) == (1, 6.0)


# Fails when the probe's own listing goes uncounted once the bound cuts the route's read:
# it is never listed again, so it counts at the setting's length bound.
def test_a_bound_that_cuts_the_routes_read_still_counts_the_probes_listing(
    store: Recordings, routed: dict[str, Any]
) -> None:
    routed.update(slow=True, max_s=3600)
    s = store.store
    first = [_meeting(s, "m-0", 90, transcript=False)]
    got = _project(
        _recording(users=USERS[:1]),
        credential=ZOOM_KEY,
        left_s=-1.0,
        listed=first,
        users=1,
        scope_users=USERS[:1],
    )
    assert got is not None and s.requests == []
    assert (got.route, got.cut, got.files_counted) == ("unread", True, 1)
    assert got.audio_hours_per_window == 1.5


# Fails when a meeting is counted at the setting's length bound alone: its route takes
# none past its own.
def test_a_meeting_past_its_routes_length_bound_counts_nothing(
    store: Recordings, routed: dict[str, Any]
) -> None:
    routed["max_s"] = 3600
    s = store.store
    first = [_meeting(s, "m-0", 90, transcript=False), _meeting(s, "m-1", 30, transcript=False)]
    got = _project(
        _recording(users=USERS[:1]),
        credential=ZOOM_KEY,
        listed=first,
        users=1,
        scope_users=USERS[:1],
    )
    assert got is not None and (got.files_counted, got.audio_hours_per_window) == (1, 0.5)


def test_a_scaled_scope_whose_listing_stopped_at_its_page_bound_is_an_estimate(
    store: Recordings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a scaled scope answers `cut` because a person's listing stopped at its
    page bound: the scaling stands for the people not read, so the hours are an estimate,
    not a floor."""
    s = store.store
    s.page_size = 1
    monkeypatch.setattr(media_projection, "_PAGES", 1)
    s.add_meeting(USERS[1], _meeting(s, "m-1", 60, transcript=False))
    s.add_meeting(USERS[1], _meeting(s, "m-2", 60, transcript=False))
    first = [_meeting(s, "m-0", 60, transcript=False)]
    got = _project(
        _recording(users=USERS[:2]),
        credential=ZOOM_KEY,
        listed=first,
        users=4,
        scope_users=USERS[:2],
    )
    assert got is not None and [user for user, *_ in s.listings()] == [USERS[1]]
    assert (got.files_counted, got.audio_hours_per_window) == (2, 4.0)
    assert (got.cut, got.estimated) == (False, True)


def test_a_backfill_is_the_window_s_hours_over_its_days(
    store: Recordings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Four hours in the newest month of a 90-day backfill: 12 hours to backfill, six days
    at two hours a day; at a quota of 0 the backfill never ends."""
    s = store.store
    listed = [_meeting(s, f"m-{n}", 60, transcript=False) for n in range(4)]
    source = _recording(users=USERS[:1], backfill_days=90)
    monkeypatch.setattr(settings, "knowledge_stt_daily_audio_seconds", 7200)
    got = _project(source, credential=ZOOM_KEY, listed=listed, users=1, scope_users=USERS[:1])
    assert got is not None and not got.cut
    assert (got.audio_hours_per_window, got.window_days, got.fits) == (4.0, 30, True)
    assert (got.backfill_hours, got.backfill_days, got.backfill_days_at_quota) == (12.0, 90, 6)
    monkeypatch.setattr(settings, "knowledge_stt_daily_audio_seconds", 0)
    got = _project(source, credential=ZOOM_KEY, listed=listed, users=1, scope_users=USERS[:1])
    assert got is not None and got.backfill_days_at_quota is None and not got.fits


def test_a_newest_window_shorter_than_a_month_stands_for_a_month(store: Recordings) -> None:
    s = store.store
    listed = [_meeting(s, "m-0", 60, transcript=False)]
    source = _recording(users=USERS[:1], backfill_days=10)
    got = _project(source, credential=ZOOM_KEY, listed=listed, users=1, scope_users=USERS[:1])
    assert got is not None
    assert (got.audio_hours_per_window, got.backfill_hours, got.backfill_days) == (3.0, 1.0, 10)


def test_a_priced_remote_route_costs_each_hour(
    store: Recordings, routed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    s = store.store
    routed["backend"] = "openai_compatible"
    monkeypatch.setattr(settings, "knowledge_stt_price_per_minute_usd", 0.006)
    listed = [_meeting(s, f"m-{n}", 60, transcript=False) for n in range(10)]
    source = _recording(users=USERS[:1])
    got = _project(source, credential=ZOOM_KEY, listed=listed, users=1, scope_users=USERS[:1])
    assert got is not None and got.route == "remote"
    assert (got.audio_hours_per_window, got.cost_usd_per_window, got.backfill_cost_usd) == (
        10.0,
        3.6,
        3.6,
    )
    assert routed["asked"] == list(recording.MEDIA_FILE_TYPES.values())


def test_an_id_list_reads_each_listed_meeting_once(store: Recordings) -> None:
    """An id list's probe lists its instances without their recordings: each is read on
    its own, a meeting not recorded counting nothing."""
    s = store.store
    store.instances = {
        "i-1": _meeting(s, "i-1", 48, transcript=False),
        "i-2": _meeting(s, "i-2", 48),
    }
    ids = {"provider": "zoom", "ids": ["84512345678"], "transcribe": True}
    source = dataclasses.replace(_recording(), config=ids)
    got = _project(source, credential=ZOOM_KEY, listed_ids=["i-1", "i-2", "i-3"])
    assert got is not None and store.instance_reads() == ["i-1", "i-2", "i-3"]
    assert (got.files_counted, got.audio_hours_per_window, got.cut) == (1, 0.8, False)
    assert (got.window_days, got.backfill_days, got.backfill_hours) == (30, 30, 0.8)


def test_a_person_the_store_does_not_know_counts_as_read(store: Recordings) -> None:
    s = store.store
    s.gone.add(USERS[1])
    s.add_meeting(USERS[2], _meeting(s, "m-2", 60, transcript=False))
    listed = [_meeting(s, "m-0", 60, transcript=False)]
    source = _recording(users=USERS[:3])
    got = _project(source, credential=ZOOM_KEY, listed=listed, users=3, scope_users=USERS[:3])
    assert got is not None and not got.cut
    assert (got.files_counted, got.audio_hours_per_window) == (2, 2.0)


def test_a_recording_source_without_transcribe_projects_nothing(store: Recordings) -> None:
    source = _recording()
    source.config.pop("transcribe")
    got = _answered(source, credential=ZOOM_KEY, users=50, scope_users=USERS[:20])
    assert got == (None, False) and store.store.requests == []


@pytest.mark.parametrize(
    ("transcripts", "missing", "kept"),
    [
        ("all", [], True),
        ("all", [{"feature": "meeting_transcripts", "scope": "cloud_recording:read"}], False),
        ("cloud", [], False),
    ],
    ids=["all-held", "all-scope-missing", "cloud"],
)
def test_a_source_keeping_the_stores_meeting_transcripts_says_so(
    store: Recordings, transcripts: str, missing: list[dict[str, str]], kept: bool
) -> None:
    """Fails when a source that keeps the store's own meeting transcripts, whose counted
    meetings may be written from one and not transcribed, is answered as transcribing
    each: only `transcripts: all` with the credential's scope for them does."""
    s = store.store
    listed = [_meeting(s, "m-0", 60, transcript=False)]
    source = _recording(users=USERS[:1], transcripts=transcripts)
    got = _project(
        source,
        credential=ZOOM_KEY,
        listed=listed,
        users=1,
        scope_users=USERS[:1],
        missing_scopes=missing,
    )
    assert got is not None and (got.files_counted, got.meeting_transcripts) == (1, kept)


# ---- the probe hands over what it read ------------------------------------------------------


def test_a_scoped_probe_hands_over_its_listing_and_the_people_it_reads(
    store: Recordings, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = store.store
    s.add_meeting(USERS[0], _meeting(s, "m-0", 60, transcript=False))
    monkeypatch.setattr(settings, "knowledge_source_probe_timeout_s", 5.0)
    config = _recording(users=USERS[:25]).config

    async def run() -> tuple[source_probes.Probe, float]:
        found = await source_probes.probe("recording", config, ZOOM_KEY, items=[])
        return found, asyncio.get_running_loop().time()

    found, after = asyncio.run(run())
    assert [m["uuid"] for m in found.listed] == ["m-0"]
    assert found.scope_users == USERS[: source_probes.PROJECTION_USERS]
    assert 0 < found.deadline - after <= 5.0
