"""`GET /v1/health`: the multi-tier health answer; `/v1/health/live` and
`/v1/health/ready`: the probes a load balancer or orchestrator reads.

A composition module beside `server.main`: the answer reads ClickHouse, the
providers, the boot snapshot, calibration, the rate limiter and, on request,
the worker supervisor and the observability subsystems.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable
from typing import TYPE_CHECKING, Any, cast

from fastapi import APIRouter, Request
from fastapi.responses import Response

from server import __version__, boot
from server.core.errors import BackendTimeoutError, shown_unauthenticated
from server.operations.capabilities import SCHEMA_VERSION
from server.settings import OUTBOUND_HOSTS_MODE_SETTING, settings

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo
    from server.identity.domain.read_scope import ReadFilters
    from server.observability.egress import EgressRefusal

log = logging.getLogger(__name__)


def _shown_error(e: BaseException, where: str) -> str:
    """An error as `/v1/health` shows it: `/v1/health` answers without a token."""
    return shown_unauthenticated(log, f"health: {where}", e)


health_router = APIRouter()


async def _otel_unindexed_for_health(ch_ok: bool) -> tuple[str, ...] | None:
    """The metrics tables the erasure leg full-scans, for the
    `problems` list — cached an hour in the erasure store; `None` when the leg is
    off, ClickHouse is down or the read fails (the banner then says nothing)."""
    if not ch_ok or not settings.clickstack_database:
        return None
    try:
        from server.erasure.store import health as erasure_health

        return await erasure_health.otel_metrics_unindexed(settings.clickstack_database)
    except Exception:  # noqa: BLE001 — health never fails on a probe
        return None


async def _run_reads_shape_for_health(ch_ok: bool) -> str | None:
    """How loom.run_reads is stored, for the `problems` list: read at most once an hour;
    None while ClickHouse is down or when the read fails."""
    if not ch_ok:
        return None
    from server.memory.app import run_reads

    return await run_reads.durability_shape()


async def _egress_for_health(ch_ok: bool) -> tuple[tuple[EgressRefusal, ...], bool]:
    """The last hour's calls to unlisted hosts across replicas, and whether enforce waits
    for a process without the check, each read at most once a minute and neither raising;
    neither is read while ClickHouse is down."""
    from server.observability import egress

    if not ch_ok:
        return (), False
    return await egress.refusals_for_health(), await egress.egress_state() == "pending"


async def _platform_admin(request: Request) -> AuthInfo | None:
    """The caller's auth when its bearer token verifies as a platform admin's, who reads
    each code-index entry that is not restricted. No token, one that does not verify, a
    grants-only bot's or one bound to an audience, which no route outside the op endpoint
    serves, is an anonymous caller (None), and so is any token sent with an
    `X-Loom-Audience` header: `/v1/health` refuses no one."""
    from server.auth import bot_flags
    from server.auth.bearer import bearer_token
    from server.auth.jwt import TokenError, authenticate_token
    from server.auth.reach import header_names_audience
    from server.operations.base import Role

    if header_names_audience(request.headers):
        return None

    try:
        token = bearer_token(request.headers.get("Authorization"))
        if token is None:
            return None
        info = await authenticate_token(token)
    except TokenError:
        return None
    if bot_flags.refuses(info) or info.aud_principal or not info.has_role(Role.PLATFORM_ADMIN):
        return None
    return info


def _health_provider_fields(
    ch_ok: bool | None,
    otel_metrics_unindexed: tuple[str, ...] | None = None,
    *,
    ch_error: str | None = None,
    platform_admin: bool = False,
    egress: tuple[tuple[EgressRefusal, ...], bool] | None = None,
    run_reads_shape: str | None = None,
) -> dict[str, object]:
    """The provider block of `/v1/health` plus the shared problem list and the
    `status` derived from it.

    `fake_embedding` says no semantic embedder serves (a fake model, a provider whose
    key is missing, or the local embedder without `fastembed`, so nothing embeds);
    `fake_llm` says the LLM is the fake client (configured, or an LLM whose key is
    missing). `providers_degraded` also folds in the observed outcome of real calls
    (the `provider_health` breaker), because a total embedding outage leaves both
    false. `problems` is the same list `loom doctor` prints and the dashboard banner
    renders, each entry with a fix; `status` is `degraded` when ClickHouse is down or
    any entry outside `NOT_DEPLOYMENT_FAULTS` is an error — a configured fake is a warn
    unless LOOM_REQUIRE_REAL_PROVIDERS.
    """
    from server.assistant.app import answer_judge
    from server.assistant.app.service import assistant_state
    from server.auth import attempts, keyring, revocation, sealing
    from server.auth import claims as signin_claims
    from server.code.app.index import audience_config, ingest_trigger, tier_health
    from server.code.app.index.sandbox import LAYOUT_REFUSED, layout_refusal, sandbox_state
    from server.code.domain.index.repos import known_repo_count
    from server.core.ch import reader_user_error, reader_user_state
    from server.core.vectors import codes_state
    from server.embedding.embedder import (
        applied_saved_embedder,
        effective_embedding_dim,
        no_semantic_embedder,
    )
    from server.insights.app import provider_runtime, security_canary, sql_surface_pg
    from server.insights.app.analysis import analysis_state, doc_set_form
    from server.knowledge.app import anchor_lag, extractors, outbound_screen
    from server.llm import endpoint_posture
    from server.llm.client import llm_is_fake
    from server.memory.app import code_link_lag, event_coverage_gaps
    from server.observability import audit, provider_health, roots
    from server.observability import egress as _egress
    from server.observability import instance as _instance
    from server.observability.problems import HealthState, collect_problems, derive_status
    from server.workers import leader as _leader

    fake_embedding = no_semantic_embedder()
    sealed_unread = provider_runtime.sealed_configuration_unread()
    fake_llm = llm_is_fake()
    provider_status = provider_health.status()
    probed_dim = effective_embedding_dim()
    width_mismatches = codes_state.width_mismatches(probed_dim)
    lease = _leader.current()
    analysis_ok, analysis_error, analysis_fix = analysis_state()
    assistant_ok, assistant_error = assistant_state()
    judge_ready, judge_unready = answer_judge.readiness()
    from server.core import deployment_config, rmt_carry, secrets_at_rest, settings_overrides
    from server.insights.app import provider_barrier

    # The gauge passes no read: the last one stands.
    egress_refusals, egress_pending = egress or (_egress.last_refusals(), _egress.last_pending())
    problems = collect_problems(
        settings,
        HealthState(
            ch_ok=ch_ok,
            ch_error=ch_error or "",
            probed_dim=probed_dim,
            width_mismatches=width_mismatches,
            provider_status=provider_status,
            pending_migrations=boot.skipped_migrations(),
            worker_lease_held=bool(lease.held) if lease else None,
            worker_lease_error=lease.error if lease else "",
            worker_lease_given_up=lease.given_up if lease else "",
            worker_lease_holder_live=_leader.holder_live(),
            instance_label=_instance.instance_label(),
            otel_metrics_unindexed=otel_metrics_unindexed,
            run_reads_shape=run_reads_shape,
            revocation_age_s=revocation.snapshot_age_seconds(),
            keyring=keyring.status(),
            sealing_state=secrets_at_rest.sealing_state(),
            sealing_refusal=sealing.configuration_refusal(),
            # A drifted embedding endpoint's URL names a host: a platform admin's to read.
            config_drift=tuple(deployment_config.drift(hosts=platform_admin)),
            repo_sandbox=sandbox_state(),
            # The refusal names a host path; `/v1/health` answers without a token, so it
            # says what is wrong and `loom doctor` names the path.
            repo_sandbox_refusal=LAYOUT_REFUSED if layout_refusal() else "",
            ch_reader_ok=reader_user_state(),
            ch_reader_error=reader_user_error(),
            analysis_ok=analysis_ok,
            analysis_error=analysis_error,
            analysis_fix=analysis_fix,
            analysis_doc_set_form=doc_set_form(),
            assistant_ok=assistant_ok,
            assistant_error=assistant_error,
            # An off judge is never a problem, whatever it lacks.
            answer_judge_unready=(
                judge_unready if settings.answer_judge_sample_rate > 0 and not judge_ready else ""
            ),
            sql_surface_closed=sql_surface_pg.closed(),
            # The reason can name Postgres and ClickHouse hosts: deployment detail.
            sql_surface_cause_shown=platform_admin,
            oauth_signin_state_full=signin_claims.full(),
            # The device starts' bound is sign-in state's: reported above.
            auth_attempts_full=tuple(
                k for k in attempts.full_kinds() if k != signin_claims.DEVICE_STARTS
            ),
            stale_participants=provider_barrier.stale_participants(),
            carry_pinned=tuple(rmt_carry.pinned_overdue()),
            # The refusal can name the endpoint host off the gateway: as `endpoint_names`.
            refused_configuration=provider_runtime.refused_configuration(hosts=platform_admin),
            # A held configuration is graded as the doctor grades its envelope.
            models_served=provider_runtime.configuration_served(),
            models_unread=sealed_unread,
            # A saved configuration's embedder that cannot embed is named as the doctor
            # names it: the environment's key does not replace one it saves empty.
            saved_embedder=applied_saved_embedder(),
            code_tier_failures=tier_health.problem_rows(),
            code_tier_names="unrestricted" if platform_admin else "none",
            code_repos=known_repo_count(),
            code_repos_untriggered=ingest_trigger.untriggered(),
            memory_links_behind=code_link_lag.behind(),
            code_audience_drift=len(audience_config.drift()),
            document_anchors_behind=anchor_lag.behind(),
            audit_dropped=audit.stats()["by_event_type"],
            trace_orphans=roots.orphan_roots_last_hour() if roots.census_active() else None,
            extractor_hidden_text_missing=extractors.hidden_text_missing(),
            out_of_date_gaps=event_coverage_gaps.gaps(),
            model_endpoints_seen=endpoint_posture.observed(),
            # A host is deployment detail: only a platform admin's answer names it.
            endpoint_names="hosts" if platform_admin else "none",
            egress_refusals=egress_refusals,
            # The hosts a deployment calls are its operator's to read.
            egress_names="hosts" if platform_admin else "none",
            egress_pending=egress_pending,
            egress_mode_ignored=settings_overrides.ignored(OUTBOUND_HOSTS_MODE_SETTING),
            security_canary=security_canary.health(),
            # Whether a refusal holds, and whether the canary runs: a platform admin's to read.
            canary_shown=platform_admin,
            outbound_screen_unavailable=outbound_screen.recent_unavailable(),
        ),
    )
    return {
        # The gauge passes None (it does not ping) and reads only `problems`.
        "status": derive_status(ch_ok is not False, problems),
        "embedding_model": settings.embedding_model,
        "embedding_dim_configured": settings.embedding_dim,
        "embedding_dim_probed": probed_dim,
        "embedding_dim_mismatch": probed_dim != settings.embedding_dim,
        "llm_provider": settings.llm_provider,
        "llm_model": settings.llm_model,
        # False under LOOM_LLM_PROVIDER=none: no extraction, entity tagging, conflict
        # judging or answer synthesis runs; search, the code index and the embedder do.
        "llm_jobs_enabled": not settings.llm_disabled(),
        "providers_degraded": fake_embedding or fake_llm or provider_status["degraded"],
        "fake_embedding": fake_embedding,
        "fake_llm": fake_llm,
        # The deferred extraction worker writes the turns a client sends with `defer`, the
        # only past-session turns a namespace keeps with recording off.
        "extraction_queue_enabled": settings.extraction_queue_enabled,
        "providers": provider_status["providers"],
        "problems": [p.as_dict() for p in problems],
    }


def health_problems() -> list[dict[str, object]]:
    """This process's `/v1/health` problems without a ClickHouse round trip,
    for the `loom.health.problems` gauge."""
    return cast("list[dict[str, object]]", _health_provider_fields(ch_ok=None)["problems"])


async def _ping_clickhouse() -> tuple[bool, str | None]:
    """(answered, error): `SELECT 1`, the check that sets the status code. It runs under
    a readiness check's bound on both sides, as the statement's deadline and as the wait
    for the whole call, a reconnect included, so a store that stops answering fails the
    ping within that bound, not at the read deadline. Either cut is `BACKEND_TIMEOUT`:
    a store that is up and busy, or one that accepted no connection within the bound (a
    paused service, a network that drops packets), which the wait cuts ahead of the
    driver's own connect error. The `clickhouse_unreachable` problem names both."""
    from server.core.ch import get_client, statement_timeout

    bound = settings.readiness_check_timeout_s
    try:
        async with asyncio.timeout(bound) as wait:
            with statement_timeout(bound):
                row = await get_client().query_one("SELECT 1 AS one")
        return bool(row and row["one"] == 1), None
    except Exception as e:  # noqa: BLE001 — health reports any CH failure
        if isinstance(e, TimeoutError) and wait.expired():
            e = BackendTimeoutError(
                f"the ClickHouse ping did not answer in {bound:g} s",
                statement_class="read",
                timeout_s=bound,
            )
        return False, _shown_error(e, "the ClickHouse ping")


def _mode() -> str:
    """This deployment's tier: CH always; other integrations only when
    configured. Rendered by operators and the dashboard."""
    parts = ["ch"]
    if settings.langfuse_url and settings.langfuse_admin_token:
        parts.append("langfuse")
    if settings.clickstack_database or settings.otel_exporter:
        parts.append("clickstack")
    return "+".join(parts)


def _calibration_block(fake_embedding: bool) -> dict[str, object]:
    """The boot calibration's percentiles and derived thresholds, or why the
    gates fell back to the scalar settings. Calibration probes the embedder,
    so only the embedder can be the cause."""
    from server.memory.app.embedder_calibration import (
        calibration_ready,
        calibration_source,
        current_calibration_hash,
        get_calibration,
    )

    calibration = get_calibration()
    if calibration is None:
        return {
            "calibration_hash": None,
            "ready": calibration_ready(),
            "status": "calibration unavailable; using scalar settings",
            "likely_cause": (
                # `fake_embedding` is also true for a missing key or package (`problems` names it).
                "no embedder that embeds by meaning"
                if fake_embedding
                else "probe error — check boot logs"
            ),
        }
    return {
        "enabled": True,
        # Equal on every replica serving the same gates; "source" is "shared"
        # (loom.embedder_calibration) or "probe" (this replica's own).
        "calibration_hash": current_calibration_hash(),
        "source": calibration_source(),
        "ready": True,
        "embedder_model": calibration.embedder_model,
        "similar_p25": round(calibration.similar_p25, 4),
        "similar_p50": round(calibration.similar_p50, 4),
        "similar_p75": round(calibration.similar_p75, 4),
        "distractor_p90": round(calibration.distractor_p90, 4),
        "noise_floor": round(calibration.noise_floor, 4),
        "rerank_skip_above": round(calibration.rerank_skip_above, 4),
        "hyde_fallback_threshold": round(calibration.hyde_fallback_threshold, 4),
        "query_rewrite_threshold": round(calibration.query_rewrite_threshold, 4),
        "abstain_threshold": round(calibration.abstain_threshold, 4),
        "conflict_threshold": round(calibration.conflict_threshold, 4),
        "duplicate_threshold": round(calibration.duplicate_threshold, 4),
        "rule_paraphrase_p10": round(calibration.rule_paraphrase_p10, 4),
        "rule_distractor_p90": round(calibration.rule_distractor_p90, 4),
        "instruction_close_threshold": round(calibration.instruction_close_threshold, 4),
    }


def _ratelimit_block() -> dict[str, Any]:
    """Which backend holds the rate buckets: "shared" means the web workers of
    this server draw from one table; "per-process" means the rate is divided by
    replicas × workers and a keep-alive client sees 1/N."""
    try:
        from server.core.ratelimit import get_limiter

        return dict(get_limiter().backend_status())
    except Exception as e:  # noqa: BLE001 — health must not fail on the limiter
        return {"error": _shown_error(e, "the rate limiter's status")}


def _workers_blocks() -> dict[str, object]:
    from server.workers import leader as _leader

    out: dict[str, object] = {}
    try:
        from server.workers import child as _workers_child
        from server.workers.status import shown_worker_row

        # Without a token: a pass's text and outcome strings can name another org.
        out["workers"] = [shown_worker_row(r) for r in _workers_child.current_runner().status()]
    except Exception as e:  # noqa: BLE001 — health must not fail on workers
        out["workers"] = {"error": _shown_error(e, "the workers' status")}
    lease = _leader.current()
    out["workers_leader"] = {
        "held": bool(lease.held) if lease else True,
        "reason": lease.reason if lease else "lifespan not run",
        "pid": os.getpid(),
    }
    return out


def _langfuse_block() -> dict[str, object]:
    from server.observability import langfuse_scores, retrieval_judge
    from server.observability.otel import langfuse_processor_status

    return {
        "configured": bool(settings.langfuse_url and settings.langfuse_admin_token),
        "circuit": langfuse_scores.circuit_status(),
        # `span_processor.errors > 0` means telemetry is degraded while requests
        # are fine: every processor method swallows its exceptions so
        # observability never fails a request, so a silently broken processor
        # is the failure mode to watch for.
        "span_processor": langfuse_processor_status(),
        # What was posted, what failed, and what was dropped (queue full, breaker open,
        # shutdown; the judge also counts the searches it drops under
        # LOOM_LLM_PROVIDER=none).
        "scores": langfuse_scores.status(),
        "retrieval_judge": retrieval_judge.status(),
    }


def _events_block() -> dict[str, object]:
    from server.observability import audit, events_stream, get_emitter

    return {
        "agent_events": get_emitter().stats(),
        "stream": events_stream.stats(),
        "audit": audit.stats(),
    }


def _embedding_cache_block() -> object:
    from server.embedding._cache import stats

    return stats()


def _llm_cache_block() -> object:
    from server.llm.cache import stats

    return stats()


def _otel_block(platform_admin: bool) -> dict[str, object]:
    """The exporter's mode, and to a platform admin the collector it sends to: the
    hosts a deployment calls are its operator's to read."""
    out: dict[str, object] = {
        "mode": settings.otel_exporter
        or ("ch" if not settings.otel_exporter_otlp_endpoint else "otlp"),
    }
    if platform_admin:
        out["endpoint"] = settings.otel_exporter_otlp_endpoint or "(direct-CH)"
    return out


def _included_blocks(requested: set[str], *, platform_admin: bool) -> dict[str, object]:
    """The opt-in subsystems `?include=` names, each reported on its own."""
    out: dict[str, object] = {}
    if "workers" in requested:
        out.update(_workers_blocks())
    if "langfuse" in requested:
        out["langfuse"] = _langfuse_block()
    if "events" in requested:
        out["events"] = _events_block()
    if "embedding_cache" in requested:
        out["embedding_cache"] = _embedding_cache_block()
    if "llm_cache" in requested:
        out["llm_cache"] = _llm_cache_block()
    if "otel" in requested:
        out["otel"] = _otel_block(platform_admin)
    return out


async def _mirrors_block() -> dict[str, object]:
    """This host's git mirrors (ClickHouse's bootstrap_stage is deployment-wide).
    Walks every mirror's directory, so it is opt-in."""
    from server.code.app.index.mirrors import mirror_status
    from server.code.domain.index.repos import RegistryUnread

    try:
        return await asyncio.to_thread(mirror_status)
    except RegistryUnread:  # the state an operator reads this block to diagnose
        return {"registry": "unread"}


@health_router.get("/v1/health/live")
async def health_live() -> dict[str, object]:
    """Liveness: the process is up and its event loop answers. No ClickHouse
    call, so a ClickHouse outage never gets a healthy replica restarted."""
    return {"status": "ok"}


@health_router.get("/v1/health/deployment")
async def health_deployment(response: Response) -> dict[str, object]:
    """The deployment id this process verified at boot ('' before), from memory: no
    store is read and no credential asked, so `loom cell prepare` and attach can check
    which deployment a host or probe address reaches (`server.core.cell_probe`)."""
    from server.core import cell_probe

    response.headers["Cache-Control"] = "no-store"
    return cell_probe.answer()


@health_router.get("/v1/health/ready")
async def health_ready(response: Response) -> dict[str, object]:
    """Readiness: 200 only when every required check passes (ClickHouse, its
    version against Loom's floor, migrations, token state, warm-up loads,
    calibration, config drift, the sandbox, not draining); 503 with the failing
    checks otherwise. The ClickHouse and migrations checks are startup gates: read
    until they first pass, then not again in this process. A check that is reported
    and not required, such as `keeper` (whether a KeeperMap read answers), is
    listed with `required: false` and never turns the answer 503. Each check reads
    in-memory state or a cached answer, so a probe a second is cheap."""
    from server.core import readiness

    state = await readiness.evaluate()
    if not state.ready:
        response.status_code = 503
    response.headers["Cache-Control"] = "no-store"
    return state.as_dict()


@health_router.get("/v1/health")
async def health(
    request: Request,
    response: Response,
    include: str = "",
    capacity_org: str | None = None,
    capacity_namespace: str | None = None,
) -> dict[str, object]:
    """Multi-tier health.

    The status and alerting answer: pings CH (SELECT 1) and reports overall
    status. The JSON body always carries the detail; the status code says
    whether this process's ClickHouse ping answered: 200 when it answers, **503
    when it does not**, so a monitor that reads only the code (an uptime check,
    a blackbox probe) sees the outage. The ping waits at most a readiness check's
    bound (`readiness_check_timeout_s`) and the readiness checks run beside it, so a
    store that stops answering turns the answer 503 within that bound. A full pool
    fails the ping too, so it is no liveness probe: liveness is `/v1/health/live`
    and readiness `/v1/health/ready`, which the image's healthcheck reads.

    `?include=workers,langfuse,events,embedding_cache,llm_cache,otel,mirrors,postgres,capacity`
    opts in to per-subsystem checks, each reported independently: only `clickhouse` makes
    the whole response degraded. `capacity` answers only an unscoped platform admin.
    """
    from server.core import pg, readiness
    from server.core.provider_process import process_identity
    from server.observability import instance as _instance

    requested = {s.strip() for s in include.split(",") if s.strip()}
    # Side by side: under a store that stops answering, the ping and a check that reads
    # the store each wait the bound, and the answer comes after one bound, not their sum.
    (ch_ok, ch_error), ready = await asyncio.gather(_ping_clickhouse(), readiness.evaluate())
    admin = await _platform_admin(request)
    platform_admin = admin is not None
    prov = _health_provider_fields(
        ch_ok,
        await _otel_unindexed_for_health(ch_ok),
        ch_error=ch_error,
        platform_admin=platform_admin,
        egress=await _egress_for_health(ch_ok),
        run_reads_shape=await _run_reads_shape_for_health(ch_ok),
    )
    if platform_admin:
        # the answer names entries a caller without the token may not read
        response.headers["Cache-Control"] = "no-store"
    if not ch_ok:
        response.status_code = 503
    out: dict[str, object] = {
        # The server's release, which a coding-agent plugin compares with its
        # MIN_SERVER_VERSION (lib/server-version.mjs).
        "version": __version__,
        "schema_version": SCHEMA_VERSION,
        "build_commit": settings.build_commit or "unknown",
        # The process (hostname:pid) and the launcher's label, the same
        # stamps every ledger row and OTel resource from it carry.
        "instance": _instance.instance_id(),
        "instance_label": _instance.instance_label(),
        # What `loom participant retire --participant` takes if this process
        # dies without shutting down.
        "participant_id": str(process_identity()),
        "boot_migrate": bool(settings.boot_migrate),
        "pending_migrations": list(boot.skipped_migrations()),
        "ch_ok": ch_ok,
        "mode": _mode(),
        # Which store holds live memory; under postgres, whether it answers.
        "storage_authority": pg.authority(),
        # Whether the coding plugins call run.intent before a file's first edit; a
        # plugin reads a missing key (an older server) as off.
        "run_intent_hook": bool(settings.run_intent_hook_enabled),
        # Who sees a run's presence outside its namespace (`maintainers`, `readers`,
        # `off`), for a coding plugin's notice; a plugin reads a missing key as `off`.
        "run_presence_scope": settings.run_presence_scope,
        # Whether history policies are checked (`off`, `shadow`, `enforce`): the dashboard
        # lists its Policies page only while they are; a missing key (an older server) is off.
        "policy_mode": str(settings.policy_mode),
        **prov,
    }
    if pg.enabled():
        out["pg_ok"] = await _pg_ok()
        # The detail is opt-in: the default answer stays one ping for a monitor that polls it.
        if out["pg_ok"] and "postgres" in requested:
            out["postgres"] = await _postgres_block()
    out["deployment_config"] = _deployment_config_block(platform_admin)
    if ch_error:
        out["ch_error"] = ch_error
    if ch_ok:
        # Repo migrations the ledger lacks and ledger entries no file carries;
        # one ledger read per minute per process, fail-quiet.
        from server.core.schema.status import schema_status

        out["schema"] = await schema_status()
    # The same answer /v1/health/ready gives, with the reason for each check.
    out["readiness"] = ready.as_dict()
    out["adaptive_thresholds"] = _calibration_block(bool(prov["fake_embedding"]))
    from server.assistant.app import answer_judge

    # The fingerprint in force is what a calibration of the online judge must name.
    out["answer_judge"] = answer_judge.status()
    out["ratelimit"] = _ratelimit_block()
    if "mirrors" in requested and settings.code_intel_enabled:
        out["mirrors"] = await _mirrors_block()
    if "capacity" in requested and admin is not None:
        out["capacity"] = await _capacity_block(admin, capacity_org, capacity_namespace)
    out.update(_included_blocks(requested, platform_admin=platform_admin))
    return out


async def _capacity_block(
    auth: AuthInfo,
    org: str | None,
    namespace: str | None,
) -> dict[str, object]:
    from server.core import cell_router

    return {
        "placement": await cell_router.placement_capacity(),
        **await _capacity_observation(auth, org, namespace),
    }


async def _capacity_observation(
    auth: AuthInfo,
    org: str | None,
    namespace: str | None,
) -> dict[str, object]:
    """`auth` is the verified, unscoped platform admin `_platform_admin` returned; this
    optional diagnostic observes at most one scope."""
    from server.auth import authz, tenancy
    from server.auth.context import set_current_auth
    from server.identity.app.restricted_access import note_restricted_access
    from server.identity.domain.read_scope import resolve_read_filters
    from server.memory.app import capacity
    from server.operations.base import Role

    # As a transport binds its caller before any statement: one quota key for every
    # read, and the audit row's credential.
    set_current_auth(auth)
    if org is None and namespace is None:
        return await capacity.observe()
    # No enumeration, wildcard, arbitrary-size selector or implicit scope selection.
    if not capacity.selection_valid(org, namespace):
        return await capacity.observe(org, namespace)
    assert org is not None and namespace is not None

    async def authorized_scope() -> ReadFilters:
        # Called inside the single-observer guard, before any scope count. It
        # never places or records an org, even while the cell is recording.
        if not await tenancy.is_held(org):
            raise PermissionError("scope unavailable")
        await authz.check_authorized(auth, Role.VIEWER, org, namespace)
        scope = resolve_read_filters(requested=None, user_id=None, session_id=None, auth=auth)
        # The row the op gate writes for an admitted restricted namespace.
        await note_restricted_access(
            auth, op="health.capacity", org=org, namespace=namespace, transport="http"
        )
        return scope

    return await capacity.observe(org, namespace, authorize=authorized_scope)


async def _pg_ok() -> bool:
    from server.core import pg

    return bool(await _bounded(pg.answers(), False))


async def _postgres_block() -> dict[str, object]:
    """How commits are acknowledged (`pg_profile.standby_now`); the deliveries, audit
    rows, knowledge document deliveries and security mirror deliveries ClickHouse kept
    refusing past the attempt cap; and each source's backlog (`_backlog`); each None
    when unread."""
    from server.core import pg_mirrors, pg_profile
    from server.knowledge.store import pg_documents
    from server.memory.store import pg_memory

    standby, deliveries, audits, documents, mirrors, backlog = await asyncio.gather(
        _bounded(pg_profile.standby_now(), None),
        _bounded(pg_memory.parked_count(), None),
        _bounded(pg_memory.parked_audits_count(), None),
        _bounded(pg_documents.parked_count(), None),
        _bounded(pg_mirrors.parked_count(), None),
        _bounded(_backlog(), None),
    )
    return {
        "standby": standby,
        "parked_deliveries": deliveries,
        "parked_audits": audits,
        "parked_knowledge_deliveries": documents,
        "parked_mirror_deliveries": mirrors,
        "backlog": backlog,
    }


_backlog_cache: dict[str, Any] = {"at": None, "value": None}


async def _backlog() -> dict[str, dict[str, Any]]:
    """Each source's delivery backlog (`pg_pipeline`) with the reading's age: this
    process's own reading, kept LOOM_PG_BACKLOG_HEALTH_CACHE_SECONDS (the delivery
    workers' readings live in the process that runs them, by default not this one).
    Its counts stop at LOOM_PG_BACKLOG_COUNT_CAP (`capped`); the block's `parked_*`
    fields count in full."""
    from server.core import org_registry
    from server.knowledge.store import pg_documents
    from server.memory.store import pg_memory
    from server.memory.workers import pg_delivery
    from server.tasks.store import pg_task_outbox
    from server.workers import pg_publish_jobs

    now = time.monotonic()
    at = _backlog_cache["at"]
    if at is None or now - at >= settings.pg_backlog_health_cache_seconds:
        cap = settings.pg_backlog_count_cap
        readings = {
            "memory": await pg_memory.backlog(cap),
            "audit_outbox": await pg_memory.outbox_backlog(cap),
            "knowledge": await pg_documents.backlog(cap),
            # Leaves out the orgs no claim takes, as the send worker's reading does.
            "task_outbox": await pg_task_outbox.backlog(
                cap, await org_registry.work_refused() or []
            ),
        }
        for publisher in pg_delivery.PUBLISHERS:
            readings[publisher.source] = await pg_publish_jobs.backlog(publisher, cap)
        _backlog_cache["value"] = readings
        _backlog_cache["at"] = now
    age = round(now - _backlog_cache["at"], 1)
    return {
        source: {
            "pending": r.pending,
            "parked": r.parked,
            "oldest_age_s": r.oldest_age_s,
            "capped": r.capped,
            "reading_age_s": age,
        }
        for source, r in _backlog_cache["value"].items()
    }


async def _bounded(read: Awaitable[Any], default: Any) -> Any:
    """`read`'s answer within two seconds, or `default`: each read is bounded on its own."""
    try:
        return await asyncio.wait_for(read, timeout=2.0)  # not a setting: health's bound
    except Exception:  # noqa: BLE001 — the health answer reports it, never raises
        return default


def _deployment_config_block(platform_admin: bool) -> dict[str, object]:
    """This process against the deployment's published configuration, and the
    live instances the rate limits divide by. The drift names a host only to a
    platform admin (`deployment_config.drift`), and so does who published the
    snapshot: `loom deployment publish` stamps its host name."""
    from server.core import deployment_config, instances

    state = deployment_config.STATE
    out: dict[str, object] = {
        "instance_id": instances.instance_id(),
        "live_hosts": instances.live_hosts(),
        "checked": bool(state["checked"]),
        "drift": deployment_config.drift(hosts=platform_admin),
        "published_at": state["published_at"],
        "error": state["error"],
    }
    if platform_admin:
        out["published_by"] = state["published_by"]
    return out


def attach(app: Any) -> None:
    app.include_router(health_router)
