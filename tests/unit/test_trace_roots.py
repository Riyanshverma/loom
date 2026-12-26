"""Each entry point opens exactly one trace root, which names its origin when it starts;
every other root a process exports is marked and counted as an orphan, and work that can
touch private sources exports no span at all. The chat route's root:
`test_trace_roots_chat.py`."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections import Counter
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry import context, trace
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.trace import NonRecordingSpan, SpanContext, SpanKind, TraceFlags

from server.auth.jwt import AuthInfo
from server.core.diagnostics import private_work
from server.memory.app import embedder_calibration
from server.observability import invocation, otel, roots
from server.operations.base import Role
from server.workers import status
from tests.fixtures.live.audit import audit_rows
from tests.fixtures.live.engine import ScriptedEngine
from tests.fixtures.live.registrations import leg, reach, registration
from tests.fixtures.span_capture import Capture, capture
from tests.unit.clock_fake import ManualClock
from tests.unit.test_answer_judge import JUDGE_MODEL, _item
from tests.unit.test_answer_judge import world as world
from tests.unit.test_http_idempotency_after_auth import BODY
from tests.unit.test_http_idempotency_after_auth import client as client
from tests.unit.test_invocation import capture_lookups as capture_lookups
from tests.unit.test_invocation import grant_consent as grant_consent
from tests.unit.test_shared_calibration import env as env

_SAMPLED = TraceFlags(TraceFlags.SAMPLED)
# What an MCP call's root names: its origin and the MCP semantic conventions' attributes.
_MCP_KEYS = (
    "loom.root",
    "mcp.method.name",
    "gen_ai.operation.name",
    "gen_ai.tool.name",
    "jsonrpc.request.id",
    "mcp.session.id",
)


def _mcp_app(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    from server.settings import settings
    from server.transport import mcp

    monkeypatch.setattr(settings, "identity_provider", "single-user")
    app = FastAPI()
    mcp.attach(app)
    return app


def _tool_call(request_id: Any, name: str = "loom_op") -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": {"op": "help"}},
    }


def _envelopes(cap: Capture) -> list[Any]:
    return [s for s in cap.roots() if s.kind is SpanKind.SERVER]


# --- entry points ----------------------------------------------------------------------


def test_an_http_op_has_one_root_beside_its_envelope(
    monkeypatch: pytest.MonkeyPatch, client: Any, capture_lookups: Any
) -> None:
    http_client, _rows, _ran = client
    with capture(monkeypatch, http_client.app) as cap:
        response = http_client.post(
            "/v1/memory.unlock", json=BODY, headers={"Authorization": "Bearer alice"}
        )
    assert response.status_code == 200
    (root,) = cap.unit_roots()
    (envelope,) = _envelopes(cap)
    assert (root.name, root.attributes["loom.root"]) == ("loom.http", "http")
    assert sorted(s.name for s in cap.roots()) == sorted([root.name, envelope.name])
    assert cap.orphans() == [] and roots.orphan_roots_last_hour() == 0


def test_an_mcp_call_carries_the_conventions_mcp_attributes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _mcp_app(monkeypatch)
    with capture(monkeypatch, app) as cap, TestClient(app) as http:
        r = http.post("/mcp", json=_tool_call(7), headers={"Mcp-Session-Id": "session-1"})
    assert r.status_code == 200 and not r.json()["result"]["isError"]
    (root,) = cap.unit_roots()
    assert root.name == "mcp.tool"
    assert {k: root.attributes.get(k) for k in _MCP_KEYS} == {
        "loom.root": "mcp",
        "mcp.method.name": "tools/call",
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": "loom_op",
        "jsonrpc.request.id": "7",
        "mcp.session.id": "session-1",
    }
    assert cap.orphans() == []


def test_an_id_or_session_that_could_carry_text_stays_off_the_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _mcp_app(monkeypatch)
    with capture(monkeypatch, app) as cap, TestClient(app) as http:
        http.post("/mcp", json=_tool_call("x" * 200), headers={"Mcp-Session-Id": "a b"})
        http.post("/mcp", json=_tool_call(8, name="not-a-real-tool"))
    long_id, unknown = cap.unit_roots("mcp")
    assert "jsonrpc.request.id" not in long_id.attributes
    assert "mcp.session.id" not in long_id.attributes
    # A tool no registry entry resolved names no tool.
    assert "gen_ai.tool.name" not in unknown.attributes
    assert unknown.attributes["jsonrpc.request.id"] == "8"


def test_each_call_of_a_batch_has_its_own_root_and_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _mcp_app(monkeypatch)
    batch = [_tool_call(1), {"jsonrpc": "2.0", "id": 2, "method": "ping"}, _tool_call(3)]
    with capture(monkeypatch, app) as cap, TestClient(app) as http:
        assert http.post("/mcp", json=batch).status_code == 200
    calls = cap.unit_roots("mcp")
    assert len(calls) == 2
    assert len({s.context.trace_id for s in calls}) == 2
    assert len(_envelopes(cap)) == 1 and len(cap.roots()) == 3
    assert cap.orphans() == []


def test_a_worker_pass_is_one_root_over_what_it_opens(monkeypatch: pytest.MonkeyPatch) -> None:
    with capture(monkeypatch) as cap:
        with status.record_pass("probe"):
            with otel.traced("inner"):
                pass
    (root,) = cap.roots()
    (inner,) = cap.named("inner")
    assert (root.name, root.attributes["loom.root"]) == ("worker.probe.pass", "worker")
    assert inner.parent.span_id == root.context.span_id
    assert cap.orphans() == []


async def test_an_untraced_pass_exports_nothing_it_opens(monkeypatch: pytest.MonkeyPatch) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    with capture(monkeypatch) as cap:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            HTTPXClientInstrumentor.instrument_client(http, tracer_provider=cap.provider)
            with status.record_pass("probe", trace_pass=False):
                with otel.traced("inner"):
                    pass
                trace.get_tracer("loom.handlers").start_span("bare").end()
                await http.get("https://upstream.example.com/items")
            # The same request outside the pass is exported: the client is instrumented.
            await http.get("https://upstream.example.com/items")
    assert [s.kind for s in cap.spans()] == [SpanKind.CLIENT]
    assert cap.orphans() == cap.spans()  # an outbound call alone is an orphan root


# --- a call that outlives its block -------------------------------------------------


def test_an_open_call_ends_once_and_a_client_that_left_has_no_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from starlette.requests import ClientDisconnect

    with capture(monkeypatch) as cap:
        call = invocation.open_call(
            "assistant.chat", {}, "assistant.ask", origin="chat", transport="http"
        )
        with call.current() as span:
            assert trace.get_current_span() is span
            assert invocation.call_transport() == "http"
        assert span.is_recording()  # leaving the block never ends it
        call.end(ClientDisconnect())
        call.end(None)
    (root,) = cap.spans()
    assert "loom.call.outcome" not in root.attributes
    assert root.attributes["loom.root"] == "chat"


# --- queues and background work --------------------------------------------------------


def _under_one_background_root(cap: Capture, name: str, inner: str) -> None:
    """`cap` holds one root, `background.<name>`, and each span named `inner` (one at
    least) is its child."""
    (root,) = cap.roots()
    assert (root.name, root.attributes[roots.ROOT_ATTR]) == (f"background.{name}", "background")
    assert {s.parent.span_id for s in cap.named(inner)} == {root.context.span_id}
    assert cap.orphans() == []


async def _drain(queue: Any, item: Any) -> None:
    q = queue.ensure()
    q.put_nowait(item)
    await asyncio.wait_for(q.join(), timeout=5)
    await queue.stop_worker()
    queue.reset()


async def _generation(_item: Any) -> None:
    from server.observability import genai

    async def answered() -> None:
        return None

    with genai.provider_call(provider="fake", model="judge-model") as call:
        await call.send(answered())


async def test_each_retrieval_judgment_is_a_background_root_over_its_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.observability import retrieval_judge

    monkeypatch.setattr(retrieval_judge, "_judge_one", _generation)
    with capture(monkeypatch) as cap:
        await _drain(retrieval_judge._q, {"item": 1})
        await _drain(retrieval_judge._q, {"item": 2})
    background = cap.unit_roots("background")
    assert [s.name for s in background] == ["background.retrieval-judge"] * 2
    generations = [s for s in cap.spans() if s.name.startswith("llm.")]
    assert [g.parent.span_id for g in generations] == [s.context.span_id for s in background]
    assert cap.orphans() == []


async def test_each_answer_judgment_is_a_background_root_over_its_generations(
    monkeypatch: pytest.MonkeyPatch, world: Any
) -> None:
    """Driven as its worker drives it: consent `all`, a passing readiness and a model
    whose every call is a generation."""
    from server.assistant.app import answer_judge
    from server.observability import genai

    class Generating:
        async def complete(self, system: str, user: str, **kw: Any) -> Any:
            with genai.provider_call(provider="fake", model=JUDGE_MODEL) as call:
                return await call.send(world.judge.complete(system, user, **kw))

    monkeypatch.setattr(answer_judge, "get_llm_client_without_fallback", lambda _: Generating())
    with capture(monkeypatch) as cap:
        await _drain(answer_judge._q, _item(run_id="run-1"))
        await _drain(answer_judge._q, _item(run_id="run-2"))
    assert len(world.rows) == 2  # both passed the gate and were graded
    background = cap.unit_roots("background")
    assert [s.name for s in background] == ["background.answer-judge"] * 2
    calls = Counter(s.parent.span_id for s in cap.spans() if s.name.startswith("llm."))
    assert calls == {s.context.span_id: len(answer_judge.CRITERIA) for s in background}
    assert cap.orphans() == []


async def test_a_score_post_exports_no_span(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.observability import langfuse_scores

    async def post(_item: Any) -> None:
        trace.get_tracer("opentelemetry.instrumentation.httpx").start_span("POST").end()

    monkeypatch.setattr(langfuse_scores._q, "_handle", post)
    with capture(monkeypatch) as cap:
        await _drain(langfuse_scores._q, {"score": 1})
    assert cap.spans() == [] and roots.orphan_roots_last_hour() == 0


async def test_a_calibration_refresh_roots_only_its_probe(
    monkeypatch: pytest.MonkeyPatch, env: Any
) -> None:
    """The tick that probes again is one background root over the probe; the tick that
    reads the shared row it published opens no span."""
    probe = embedder_calibration.calibrate_embedder

    async def embedding_probe() -> Any:
        with otel.traced("embed.compute"):
            return await probe()

    monkeypatch.setattr(embedder_calibration, "calibrate_embedder", embedding_probe)
    with capture(monkeypatch) as cap:
        await embedder_calibration.refresh_shared()  # no calibration and no row: probes
        await embedder_calibration.refresh_shared()  # holds the row it published
    _under_one_background_root(cap, "embedder_calibration", "embed.compute")


async def test_the_calibration_refresh_loop_holds_no_span_of_what_started_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Started inside the boot probe's root (or an op's call), the process-long loop does
    not make that span the parent of every span it opens."""
    monkeypatch.setattr(embedder_calibration, "_refresh_task", None)
    with capture(monkeypatch), roots.background("provider_probe") as probe:
        assert probe.get_span_context().is_valid
        task = embedder_calibration.start_refresh_loop()
    try:
        held = task.get_context().run(trace.get_current_span)
        assert not held.get_span_context().is_valid
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_a_capabilities_refresh_roots_only_a_read_that_goes_out(
    monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    """The tick that reads the extractor is one background root over the read; a tick with
    no extractor configured, or one read within the minute, opens no span."""
    from server.knowledge.app import extractors

    def answer(request: httpx.Request) -> httpx.Response:
        trace.get_tracer("opentelemetry.instrumentation.httpx").start_span("GET").end()
        body = {"contract_version": extractors.SCHEMA_VERSION, "formats": [], "max_bytes": 1}
        # A stream: the client reads the answer raw.
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(body).encode()))

    monkeypatch.setattr(extractors, "transport", httpx.MockTransport(answer))
    monkeypatch.setattr(extractors, "_declared", {})
    monkeypatch.setattr(extractors, "_hidden_routes", None)
    settings_override(document_extractor_url="", document_extractors_json="{}")
    with capture(monkeypatch) as cap:
        await extractors.refresh_hidden_text_routes()  # no extractor configured
        assert extractors.hidden_text_routes() == () and cap.spans() == []
        settings_override(document_extractor_url="https://extractor.example.com")
        await extractors.refresh_hidden_text_routes()  # reads it
        await extractors.refresh_hidden_text_routes()  # holds the read
    _under_one_background_root(cap, "extractor_capabilities", "GET")


async def _traced(*_: Any) -> None:
    with otel.traced("inner"):
        pass


async def test_the_boot_provider_probe_is_one_background_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server import boot

    steps = ("provider_report", "probe_vector_capabilities", "calibrate_similarity_gates")
    for step in steps:
        monkeypatch.setattr(boot, step, _traced)
    with capture(monkeypatch) as cap:
        await boot.probe_providers(None)
    assert len(cap.named("inner")) == len(steps)
    _under_one_background_root(cap, "provider_probe", "inner")


async def test_a_mirror_job_is_one_background_root(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.index import bootstrap

    async def job(_cfg: Any) -> str:
        await _traced()
        return ""

    with capture(monkeypatch) as cap:
        assert await bootstrap._logged("refresh", job, SimpleNamespace(label="acme/app")) == ""
    _under_one_background_root(cap, "code_mirror_refresh", "inner")


async def test_a_card_probe_is_one_background_root(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import catalog_probe

    monkeypatch.setattr(catalog_probe, "run", _traced)
    with capture(monkeypatch) as cap:
        await catalog_probe._run_noted(SimpleNamespace())
    _under_one_background_root(cap, "catalog_probe", "inner")


async def test_the_shared_conventions_read_is_one_background_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app import review_brief, review_brief_reading

    async def conventions(op: str, _body: Any) -> dict[str, Any]:
        await _traced()
        return {"rules": []}

    monkeypatch.setattr(review_brief, "call_code_op", conventions)
    key = ("acme", "acme-app", "head", "c" * 40)
    with capture(monkeypatch) as cap:
        got, noted = await review_brief_reading._read_conventions(key, {})
    assert (got.by_path, noted) == ({}, [])
    _under_one_background_root(cap, "review_brief_conventions", "inner")


async def test_a_coverage_import_pass_is_one_worker_root_over_its_fetches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index.coverage_import import CoverageImportResult
    from server.code.domain.index import repos
    from server.code.workers import coverage_import
    from server.settings import settings

    async def fetched(org: str, namespace: str) -> CoverageImportResult:
        await _traced()
        return CoverageImportResult(namespace=namespace)

    monkeypatch.setattr(settings, "code_coverage_namespaces", "code-x")
    monkeypatch.setattr(
        repos, "configured_repos", lambda: [SimpleNamespace(org="acme", namespace="code-x")]
    )
    monkeypatch.setattr(coverage_import, "import_from_settings", fetched)
    with capture(monkeypatch) as cap:
        await coverage_import.run_pass()
    (root,) = cap.roots()
    (fetch,) = cap.named("inner")
    assert (root.name, root.attributes[roots.ROOT_ATTR]) == (
        "worker.code_coverage_import.pass",
        "worker",
    )
    assert fetch.parent.span_id == root.context.span_id
    assert cap.orphans() == []


async def test_an_adoption_report_exports_no_span(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.insights.workers import adoption_telemetry

    report = {"installation_id": "acme-1", "observed_at": "2026-01-01T00:00:00+00:00"}

    def acknowledge(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"stored": True, **report})

    with capture(monkeypatch) as cap:
        async with httpx.AsyncClient(transport=httpx.MockTransport(acknowledge)) as http:
            HTTPXClientInstrumentor.instrument_client(http, tracer_provider=cap.provider)
            monkeypatch.setattr(adoption_telemetry, "get_http_client", lambda: http)
            assert await adoption_telemetry._send_report(report, "observed_at")
            assert cap.spans() == []
            # The same post outside the report is exported: the client is instrumented.
            await http.post("https://collector.example.com/")
    assert [s.kind for s in cap.spans()] == [SpanKind.CLIENT]


async def test_background_work_is_a_root_of_its_own_inside_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with capture(monkeypatch) as cap:
        with trace.get_tracer("loom.handlers").start_as_current_span(
            "request", attributes={roots.ROOT_ATTR: "http"}
        ):
            with roots.background("probe"):
                with otel.traced("inner"):
                    pass
    (unit,) = cap.unit_roots("background")
    (inner,) = cap.named("inner")
    assert unit.name == "background.probe" and unit.parent is None
    assert inner.parent.span_id == unit.context.span_id
    assert cap.orphans() == []


def _keys_client() -> httpx.AsyncClient:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"keys": []})

    return httpx.AsyncClient(transport=httpx.MockTransport(answer))


def test_a_request_with_no_envelope_exports_no_undeclared_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The instrumentor opens no server span on an excluded URL (the health poll) or a
    sign-in route: an issuer key fetch or a token exchange made there would start a trace
    no entry point opened."""
    app = FastAPI()
    upstream = _keys_client()

    @app.get("/v1/health")
    @app.get("/oauth/callback")
    @app.get("/v1/elsewhere")
    async def fetch() -> dict[str, str]:
        await upstream.get("https://idp.example.com/keys")
        return {}

    app.add_middleware(otel.UnenvelopedRequests)
    excluded = otel._fastapi_excluded_urls()
    with capture(monkeypatch, app, excluded_urls=excluded) as cap:
        HTTPXClientInstrumentor.instrument_client(upstream, tracer_provider=cap.provider)
        with TestClient(app) as http:
            assert http.get("/v1/health").status_code == 200
            assert http.get("/oauth/callback?code=secret").status_code == 200
            assert cap.spans() == []
            assert http.get("/v1/elsewhere").status_code == 200
    (envelope,) = cap.roots()
    assert envelope.kind is SpanKind.SERVER
    assert [s.parent.span_id for s in cap.spans() if s.kind is SpanKind.CLIENT] == [
        envelope.context.span_id
    ]
    assert cap.orphans() == []


def test_an_op_on_an_excluded_url_still_records_its_call_root(
    monkeypatch: pytest.MonkeyPatch, client: Any, capture_lookups: Any
) -> None:
    from server.settings import settings

    http_client, _rows, _ran = client
    monkeypatch.setattr(settings, "otel_excluded_urls", "/v1/memory.unlock")
    http_client.app.add_middleware(otel.UnenvelopedRequests)
    excluded = otel._fastapi_excluded_urls()
    with capture(monkeypatch, http_client.app, excluded_urls=excluded) as cap:
        response = http_client.post(
            "/v1/memory.unlock", json=BODY, headers={"Authorization": "Bearer alice"}
        )
    assert response.status_code == 200
    (root,) = cap.roots()
    assert (root.name, root.attributes["loom.root"]) == ("loom.http", "http")
    assert cap.orphans() == []


def test_an_app_the_instrumentor_left_alone_exports_no_undeclared_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no traces backend the app is not instrumented, so no request has an envelope:
    an outbound call or a batch entry would start a trace, while each call of the batch
    keeps its root."""
    app = _mcp_app(monkeypatch)
    upstream = _keys_client()

    @app.get("/v1/elsewhere")
    async def fetch() -> dict[str, str]:
        await upstream.get("https://idp.example.com/keys")
        return {}

    app.add_middleware(otel.UnenvelopedRequests)
    with capture(monkeypatch) as cap:
        HTTPXClientInstrumentor.instrument_client(upstream, tracer_provider=cap.provider)
        with TestClient(app) as http:
            assert http.get("/v1/elsewhere").status_code == 200
            assert http.post("/mcp", json=[_tool_call(1), _tool_call(2)]).status_code == 200
    assert [s.name for s in cap.roots()] == ["mcp.tool", "mcp.tool"]
    assert cap.named("mcp.batch.entry") == [] and cap.orphans() == []


def test_a_sign_in_routes_tenancy_check_exports_no_undeclared_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In a cell the tenancy check verifies a sign-in route's bearer before the route runs,
    with no envelope around it. Only the retirement middleware wraps `UnenvelopedRequests`,
    which wraps the check, so an issuer key fetch the check makes exports nothing."""
    from server.auth import jwt, tenancy
    from server.main import app as server
    from server.settings import settings
    from server.transport.retirement import RetirementMiddleware
    from server.transport.tenancy_gate import TenancyMiddleware

    upstream = _keys_client()

    async def authenticate(token: str, **_: Any) -> AuthInfo:
        await upstream.get("https://idp.example.com/keys")
        return AuthInfo(
            subject="alice",
            org="acme",
            namespaces=("ns",),
            roles=(Role.WRITER,),
            is_service_account=False,
        )

    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(jwt, "authenticate_token", authenticate)
    monkeypatch.setattr(tenancy, "acted_for_and_held", AsyncMock())
    app = FastAPI()

    @app.get("/v1/connect/{provider}/start")
    async def start(provider: str) -> dict[str, str]:
        return {}

    stack = server.user_middleware  # outermost first
    assert stack[0].cls is RetirementMiddleware and stack[1].cls is otel.UnenvelopedRequests
    app.user_middleware = [
        m for m in stack if m.cls in (otel.UnenvelopedRequests, TenancyMiddleware)
    ]
    excluded = otel._fastapi_excluded_urls()
    with capture(monkeypatch, app, excluded_urls=excluded) as cap:
        HTTPXClientInstrumentor.instrument_client(upstream, tracer_provider=cap.provider)
        with TestClient(app) as http:
            response = http.get("/v1/connect/acme/start", headers={"Authorization": "Bearer x"})
    assert response.status_code == 200 and cap.spans() == []


async def test_the_cell_router_reader_exports_no_span(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its reads, started at boot outside any request, are the cell gate's plumbing."""
    from server import boot
    from server.core import cell, cell_router, hosts, org_registry
    from server.settings import settings

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"cell": "eu-1", "state": "serving"})

    async def refreshed() -> bool:
        return True

    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(settings, "cell_router_url", "https://router.example.com")
    monkeypatch.setattr(settings, "cell_router_token", "router-token")
    monkeypatch.setattr(cell, "_view", cell._View(read_at=time.monotonic(), first=(True, "eu-1")))
    # Set by the boot and cleared by the first read, which is faked: restored afterwards.
    monkeypatch.setattr(cell, "_awaiting_first_read", False)
    monkeypatch.setattr(cell, "gated_by_state", lambda: True)
    monkeypatch.setattr(cell, "refresh", refreshed)
    monkeypatch.setattr(cell, "start_refresh_loop", lambda: None)
    monkeypatch.setattr(org_registry, "hold", lambda: None)
    monkeypatch.setattr(boot, "_require_cell_scim_settings", lambda: None)
    with capture(monkeypatch) as cap:

        def instrumented() -> httpx.AsyncClient:
            http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
            HTTPXClientInstrumentor.instrument_client(http, tracer_provider=cap.provider)
            return http

        monkeypatch.setattr(hosts, "egress_client", instrumented)
        _refresh, reader = await boot.start_cell_gate()
        await reader
        assert cell_router._serving and cap.spans() == []
        # The same read outside the reader is exported: the client is instrumented.
        async with instrumented() as http:
            await cell_router.read_once(http)
    assert [s.kind for s in cap.spans()] == [SpanKind.CLIENT]
    assert cap.orphans() == cap.spans()


# --- the census ------------------------------------------------------------------------


class _Counter:
    def __init__(self) -> None:
        self.added: list[tuple[int, dict[str, str]]] = []

    def add(self, n: int, attributes: dict[str, str]) -> None:
        self.added.append((n, attributes))


def test_a_stray_root_is_marked_counted_and_named_by_its_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counter = _Counter()
    with capture(monkeypatch) as cap:
        monkeypatch.setattr(roots, "_counter", counter)
        trace.get_tracer("loom.handlers").start_span("stray", context=context.Context()).end()
        trace.get_tracer("some.library").start_span("other", context=context.Context()).end()
    stray, other = cap.orphans()
    assert stray.attributes[roots.ORPHAN_ATTR] is True and other.name == "other"
    assert roots.orphan_roots_last_hour() == 2
    assert counter.added == [(1, {"scope": "loom.handlers"}), (1, {"scope": "other"})]


def test_every_scope_starts_at_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each scope's series is exported from the start, so a process's first orphan moves
    increase(): the alert rule's test series starts at 0 too."""
    counter = _Counter()
    monkeypatch.setattr(roots, "_counter", None)  # restored after register() sets it
    roots.register(SimpleNamespace(create_counter=lambda **_: counter))
    scopes = sorted(attributes["scope"] for _, attributes in counter.added)
    assert scopes == sorted({*roots.KNOWN_SCOPES, "other"})
    assert {n for n, _ in counter.added} == {0}


def test_a_remote_parent_makes_a_root_and_the_envelope_is_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote = SpanContext(0x1, 0x2, is_remote=True, trace_flags=_SAMPLED)
    under_remote = trace.set_span_in_context(NonRecordingSpan(remote))
    with capture(monkeypatch) as cap:
        trace.get_tracer("loom.handlers").start_span("continued", context=under_remote).end()
        envelope = trace.get_tracer(roots.ENVELOPE_SCOPE)
        envelope.start_span("POST /v1/op", context=under_remote, kind=SpanKind.SERVER).end()
    assert [s.name for s in cap.orphans()] == ["continued"]
    assert roots.orphan_roots_last_hour() == 1


def test_private_work_is_neither_exported_nor_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    with capture(monkeypatch) as cap:
        with private_work():
            trace.get_tracer("loom.handlers").start_span("private").end()
            with roots.unit_root("background", "background.private") as unit:
                assert unit is None
    assert cap.spans() == [] and roots.orphan_roots_last_hour() == 0


def test_the_count_covers_the_last_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = ManualClock(t=10_000.0)
    monkeypatch.setattr(roots, "_now", clock.monotonic)
    with capture(monkeypatch):
        trace.get_tracer("loom.handlers").start_span("stray", context=context.Context()).end()
        clock.advance(59 * 60)
        assert roots.orphan_roots_last_hour() == 1
        clock.advance(2 * 60)
        assert roots.orphan_roots_last_hour() == 0


# --- the sampler -----------------------------------------------------------------------


def _sampled(sampler: Any, parent: Any = None) -> bool:
    result = sampler.should_sample(parent, 0xABC, "span")
    return bool(result.decision.is_sampled())


def test_the_sampler_keeps_the_deployments_choice_and_drops_untraced_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OTEL_TRACES_SAMPLER", raising=False)
    monkeypatch.delenv("OTEL_TRACES_SAMPLER_ARG", raising=False)
    inner = roots.env_sampler()
    assert inner.get_description().startswith("ParentBased{root:AlwaysOnSampler")
    sampler = roots.LoomSampler(inner)
    assert _sampled(sampler)
    with roots.untraced():
        assert not _sampled(sampler)
    kept = SpanContext(0x1, 0x2, is_remote=True, trace_flags=_SAMPLED)
    dropped = SpanContext(0x1, 0x2, is_remote=True, trace_flags=TraceFlags(TraceFlags.DEFAULT))
    assert _sampled(sampler, trace.set_span_in_context(NonRecordingSpan(kept)))
    assert not _sampled(sampler, trace.set_span_in_context(NonRecordingSpan(dropped)))


def test_a_deployments_ratio_still_applies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "traceidratio")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER_ARG", "0")
    sampler = roots.LoomSampler(roots.env_sampler())
    assert not _sampled(sampler)
    with roots.untraced():
        assert not _sampled(sampler)


# --- live legs -------------------------------------------------------------------------


async def test_each_live_leg_is_a_root_linked_to_its_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.live.app import broker

    audit_rows(monkeypatch)
    engine = ScriptedEngine()
    legs = [leg(registration(name), engine) for name in ("a", "b")]
    with capture(monkeypatch) as cap:
        with trace.get_tracer("loom.handlers").start_as_current_span(
            "loom.http", attributes={roots.ROOT_ATTR: "http"}
        ) as caller:
            await broker.run(legs, time.monotonic() + 2, reach())
    leg_roots = cap.unit_roots("live_leg")
    assert [s.name for s in leg_roots] == ["live.leg", "live.leg"]
    assert {s.attributes["loom.live.kind"] for s in leg_roots} == {"search"}
    assert len({s.context.trace_id for s in leg_roots}) == 2
    for root in leg_roots:
        assert [link.context.span_id for link in root.links] == [caller.get_span_context().span_id]
    assert cap.orphans() == []
