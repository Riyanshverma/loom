"""The upstream API version a mapping was reviewed against: where the upstream reports
the version it serves, the turn that ends when it reports another, and what the worker
tells the server about it. No test sends a request over the network."""

from __future__ import annotations

import asyncio
import copy
import json
from typing import Any

import httpx
import pytest
from loom_source_worker.mapping import load
from loom_source_worker.readers.http_mapped import HttpSite
from loom_source_worker.readers.mcp_mapped import McpSite
from loom_source_worker.service_backend import parse_profile
from loom_source_worker.sync import CONSECUTIVE_TRANSIENT_MAX, SyncLimits, TurnReport, run_turn
from loom_source_worker.sync_types import ReaderError, SourceReader
from mapped_fakes import (
    DIGEST,
    HTTP_MAPPING,
    PAGE_TOOLS,
    PATH,
    Bound,
    Origin,
    PagesApi,
    PageTools,
    ToolServer,
    binding,
    bound_to,
    json_answer,
    profile,
    tool_mapping,
)
from turn_fakes import Loom

_HEADER = {"value": "2026-01", "header": "x-api-version", "request_header": "x-api-version"}


def _soon() -> float:
    return asyncio.get_running_loop().time() + 30


class _Versioned:
    """`PagesApi` whose answers report `version`: in the `x-api-version` header, or in
    the `api` member of a fetch's JSON body when `in_body`. A listing page's body reports
    `listed` in its `api` member, unless it is None."""

    def __init__(self, version: Any, *, in_body: bool = False, listed: Any = None) -> None:
        self.pages = PagesApi(["one", "two"])
        self.version, self.in_body, self.listed = version, in_body, listed

    def __call__(self, request: httpx.Request) -> httpx.Response:
        answer = self.pages(request)
        if not self.in_body:
            answer.headers["x-api-version"] = self.version
            return answer
        listing = request.url.path == "/v1/pages"
        if answer.status_code != 200 or (listing and self.listed is None):
            return answer
        reported = self.listed if listing else self.version
        return json_answer({**json.loads(answer.content), "api": reported})


def _http_reader(site: Origin, version: dict[str, Any]) -> SourceReader:
    raw = {**copy.deepcopy(HTTP_MAPPING), "api_version": version}
    held = profile("http_mapped", raw)
    return HttpSite(held, **site.options()).reader(bound_to("http_mapped", raw))


async def _turn(reader: SourceReader, features: list[str] | None) -> tuple[Loom, TurnReport]:
    loom = Loom(reader="mapped")
    loom.features = features
    report = await run_turn(
        loom,
        Bound(reader),
        readers=["mapped"],
        digests=[DIGEST],
        limits=SyncLimits(),
        now=asyncio.get_running_loop().time,
    )
    return loom, report


def _last(loom: Loom) -> dict[str, Any]:
    (last,) = [commit for commit in loom.sent("commit") if commit["done"]]
    return last


async def test_an_upstream_that_serves_the_approved_version_is_read() -> None:
    """Fails when a request does not ask for the approved version, or an answer that
    reports it ends the turn."""
    site = Origin(_Versioned("2026-01"))
    _, report = await _turn(_http_reader(site, _HEADER), ["api_version_hold"])
    assert report.error == "" and report.counts["uploaded"] == 2
    assert {request.headers["x-api-version"] for request in site.requests} == {"2026-01"}


@pytest.mark.parametrize(
    ("features", "error", "observed"),
    [
        (["api_version_hold"], "api_version_changed", "2026-07"),
        (["upstream_disabled"], "mapping_changed", None),
        (None, "mapping_changed", None),
    ],
)
async def test_another_version_ends_the_turn_and_names_it_to_a_server_that_holds(
    features: list[str] | None, error: str, observed: str | None
) -> None:
    """Fails when an answer that reports another version is read on, or a server that
    does not list `api_version_hold` is sent an error it would refuse or the version
    seen."""
    site = Origin(_Versioned("2026-07"))
    loom, report = await _turn(_http_reader(site, _HEADER), features)

    assert report.error == error and report.counts["uploaded"] == 0
    assert site.targets() == ["/v1/pages"]
    last = _last(loom)
    assert last["error"] == error
    assert last.get("observed_api_version") == observed


@pytest.mark.parametrize(
    ("reported", "shown"),
    [
        (3, "3"),
        ("v" * 80, "v" * 64),
        ("v3\u0007", "unprintable"),
        ("v3\u00e9", "unprintable"),
        (None, ""),
        ({"major": 3}, ""),
    ],
)
async def test_a_reported_version_leaves_the_worker_bounded(reported: Any, shown: str) -> None:
    """Fails when the version an upstream reports is carried longer than 64 characters,
    with a character that is no visible ASCII, or as anything but a string or a number
    read as JSON writes it."""
    site = Origin(_Versioned(reported, in_body=True))
    version = {"value": "2", "path": "$.api", "binding": "fetch"}
    reader = _http_reader(site, version)
    with pytest.raises(ReaderError) as refused:
        await reader.fetch("one", deadline=_soon())
    assert (refused.value.code, refused.value.detail) == ("api_version_changed", shown)


async def test_a_json_path_is_read_in_the_first_success_of_its_binding_alone() -> None:
    """Fails when a listing page or an error answer is read for the version, or a later
    fetch of the turn is held to it."""
    versioned = _Versioned("2", in_body=True)
    site = Origin(versioned)
    reader = _http_reader(site, {"value": "2", "path": "$.api", "binding": "fetch"})
    with pytest.raises(ReaderError, match="^not_found$"):
        await reader.fetch("gone", deadline=_soon())
    await reader.fetch("one", deadline=_soon())
    versioned.version = "3"
    document = await reader.fetch("two", deadline=_soon())
    assert document.title == "Page two"


@pytest.mark.parametrize(
    ("listed", "fetched", "error", "observed"),
    [("3", "2", "api_version_changed", "3"), ("2", "3", "", None)],
)
async def test_a_version_bound_to_the_listing_is_read_in_a_listing_page_alone(
    listed: str, fetched: str, error: str, observed: str | None
) -> None:
    """Fails when a listing page that reports another version than the one bound to
    `list` is read on, or a fetch answer is read for that version."""
    site = Origin(_Versioned(fetched, in_body=True, listed=listed))
    version = {"value": "2", "path": "$.api", "binding": "list"}
    loom, report = await _turn(_http_reader(site, version), ["api_version_hold"])

    assert report.error == error
    assert report.counts["uploaded"] == (0 if error else 2)
    last = _last(loom)
    assert last["error"] == error
    assert last.get("observed_api_version") == observed


@pytest.mark.parametrize(("value", "error"), [("1", ""), ("2", "api_version_changed")])
async def test_a_protocol_server_reports_its_version_when_its_session_opens(
    value: str, error: str
) -> None:
    """Fails when a protocol server that names another version in `serverInfo` has its
    tools listed or called."""
    server = ToolServer(list(PAGE_TOOLS), PageTools(["one", "two"]))
    raw = tool_mapping(api_version={"value": value, "server_info": True})
    reader = McpSite(profile("mcp_mapped", raw, path=PATH), **server.options()).reader(
        bound_to("mcp_mapped", raw)
    )
    loom, report = await _turn(reader, ["api_version_hold"])
    assert report.error == error
    if error:
        assert server.methods == ["initialize", "notifications/initialized"]
        assert _last(loom)["observed_api_version"] == "1"


async def test_a_session_that_does_not_open_ends_the_turn() -> None:
    """Fails when a session opened for the server's version and refused for a code of
    one document ends the turn other than as an outage does: it costs each document it
    is opened again for, and CONSECUTIVE_TRANSIENT_MAX of them in a row end the turn."""
    server_ids = ["one", "two", "three", "four"]
    server = ToolServer(list(PAGE_TOOLS), PageTools(server_ids))
    server.version = "2099-01-01"
    raw = tool_mapping(api_version={"value": "1", "server_info": True}, removed={"mode": "none"})
    del raw["list"]
    selected = binding("mcp_mapped", selection="selected", items=tuple(server_ids))
    reader = McpSite(profile("mcp_mapped", raw, path=PATH), **server.options()).reader(selected)
    _, report = await _turn(reader, ["api_version_hold"])
    assert report.error == "upstream_unavailable"
    assert report.counts["failed"] == CONSECUTIVE_TRANSIENT_MAX
    assert report.counts["uploaded"] == 0
    assert server.methods == ["initialize"] * CONSECUTIVE_TRANSIENT_MAX


def test_the_approved_version_is_in_the_profile_digest() -> None:
    raw = {**copy.deepcopy(HTTP_MAPPING), "api_version": _HEADER}
    newer = {**raw, "api_version": {**_HEADER, "value": "2026-07"}}
    digests = {
        parse_profile(
            json.dumps(
                {"reader": "http_mapped", "origin": "https://pages.example.com", "mapping": m}
            ).encode()
        ).digest
        for m in (HTTP_MAPPING, raw, newer)
    }
    assert len(digests) == 3


# A fetch whose answer is read as text: no JSON path of it is ever read.
_TEXT_FETCH = {
    "http": {"path": ["v1", "pages", {"$value": "document_id"}], "result": "text"},
    "result": "text",
    "media_type": "text/markdown",
}


@pytest.mark.parametrize(
    ("version", "fetch"),
    [
        ({"value": "2026-01"}, None),
        (
            {"value": "2026-01", "header": "x-api-version", "path": "$.api", "binding": "fetch"},
            None,
        ),
        ({"value": "2026-01", "path": "$.api"}, None),
        ({"value": "2026-01", "header": "x-api-version", "binding": "fetch"}, None),
        ({"value": "2026-01", "server_info": True}, None),
        ({"value": "2026-01", "header": "x-api-version", "request_header": "Authorization"}, None),
        ({"value": "2026 01", "header": "x-api-version"}, None),
        ({"value": "2026-01", "header": "x-api version"}, None),
        ({"value": "2026-01", "path": "$.api", "binding": "fetch"}, _TEXT_FETCH),
    ],
)
def test_an_http_mapping_names_one_place_its_version_is_reported(
    version: dict[str, Any], fetch: dict[str, Any] | None
) -> None:
    """Fails when a mapping names no place or two places the version is read, a place
    its transport has none of, a path in an answer read as text, a version header that
    is a credential, or a version a qualification report would write otherwise."""
    raw = {**HTTP_MAPPING, "api_version": version}
    if fetch is not None:
        raw["fetch"] = fetch
    with pytest.raises(ValueError, match="api_version"):
        load(json.dumps(raw).encode())


@pytest.mark.parametrize(
    "version",
    [
        {"value": "1", "header": "x-api-version"},
        {"value": "1", "server_info": True, "request_header": "x-api-version"},
    ],
)
def test_a_tool_mapping_reads_its_version_in_server_info(version: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="api_version"):
        load(json.dumps(tool_mapping(api_version=version)).encode())


@pytest.mark.parametrize("bound", ["fetch", "list", None])
def test_the_version_is_read_in_the_call_its_binding_names(bound: str | None) -> None:
    """Fails when `version_call`, which both the validation and the HTTP binder read,
    names another call than the one the binding names."""
    version = {"value": "2", "path": "$.api", "binding": bound} if bound else _HEADER
    mapping = load(json.dumps({**HTTP_MAPPING, "api_version": version}).encode())
    assert mapping.listing is not None
    named = {"fetch": mapping.fetch.call(), "list": mapping.listing.call(), None: None}
    assert mapping.version_call == named[bound]


def test_a_mapping_with_no_listing_reads_its_version_in_the_fetch() -> None:
    raw = {key: value for key, value in HTTP_MAPPING.items() if key != "list"}
    raw["removed"] = {"mode": "none"}
    load(
        json.dumps(
            {**raw, "api_version": {"value": "2", "path": "$.api", "binding": "fetch"}}
        ).encode()
    )
    with pytest.raises(ValueError, match="api_version"):
        load(
            json.dumps(
                {**raw, "api_version": {"value": "2", "path": "$.api", "binding": "list"}}
            ).encode()
        )
