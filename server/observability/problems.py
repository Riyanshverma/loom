"""One list of problems, each with a fix — shared by `/v1/health`, `loom
doctor` and the dashboard banner, so the three surfaces cannot disagree and
every flag says how to clear it.

`collect_problems` is pure over `Settings` plus a `HealthState` of signals the
caller already holds (the probed dim, the provider breaker, the lease, the
pending list) — it does no I/O and never adds a ClickHouse read to a probe
that is polled every few seconds. A `None` signal means "unknown here" (the
doctor runs before boot) and skips that check rather than guessing.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, Literal

from server.core import pg, secrets_at_rest
from server.core.ch_errors import error_code
from server.core.provider_keys import saved_key_presence
from server.core.vectors import code_tables

if TYPE_CHECKING:
    from server.embedding.embedder import SavedEmbedder
    from server.observability.egress import EgressRefusal

Severity = Literal["info", "warn", "error"]

# Ordered so a rendered list reads worst-first.
SEVERITY_RANK: dict[str, int] = {"error": 0, "warn": 1, "info": 2}

# ClickHouse's error code for a setting outside a profile's constraints.
_SETTING_CONSTRAINT_VIOLATION = 452


@dataclass(frozen=True)
class Problem:
    """A condition the operator should know about, with the one sentence
    that clears it. `fix` names the env var or command; `source` says which
    surface saw it (`settings`, `runtime`, `schema`, `workers`)."""

    code: str
    severity: Severity
    message: str
    fix: str
    source: str = "settings"

    def as_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass(frozen=True)
class CanaryHealth:
    """The security canary's newest round as this process last read it
    (`server.insights.app.security_canary.refresh`), at `checked_at`."""

    # On, and the org not another cell's: where another cell holds security_canary_org,
    # this one reads the canary as off, since that cell runs and reports its rounds.
    enabled: bool
    interval_s: int
    checked_at: datetime
    # Enabled with security_canary_org empty: no round runs, nothing is read.
    org_unset: bool = False
    round_id: str = ""
    # When the newest round ended; None when none ended within the reads' window.
    finished_at: datetime | None = None
    # The newest round's checks that failed, and those that did not run with why.
    failed: tuple[str, ...] = ()
    not_run: tuple[tuple[str, str], ...] = ()
    # When the newest round whose every check passed started; None when none did.
    last_pass_at: datetime | None = None
    # '' or why the last read failed (the round above is the one read before it).
    error: str = ""
    # '' or why no server takes security_canary_org's work, with no other cell holding it
    # (the org is suspended, deleted or on no cell): no round runs anywhere.
    refused: str = ""


@dataclass(frozen=True)
class HealthState:
    """Runtime signals the health handler already has in hand. Every field
    defaults to "unknown" so `loom doctor` (pre-boot, settings only) and the
    server (post-boot) share one collector."""

    probed_dim: int | None = None
    # Coded columns whose width their writes do not carry (`codes_state.width_mismatches`).
    width_mismatches: Mapping[str, tuple[int, int]] = field(default_factory=dict)
    provider_status: Mapping[str, Any] | None = None  # provider_health.status()
    pending_migrations: tuple[str, ...] | None = None
    worker_lease_held: bool | None = None
    # Why this process could not ask for the lease ('' when it could).
    worker_lease_error: str = ""
    # Why this process stopped contending for the workers lease ('' while it does).
    worker_lease_given_up: str = ""
    # Whether some process holds the workers lease with a live renewal, as the
    # last instance beat read it (None = not read within the live window).
    worker_lease_holder_live: bool | None = None
    # `None` = not a server process (the doctor shell); '' = a server that
    # booted without a label.
    instance_label: str | None = None
    # How this process differs from the deployment's published configuration
    # (`deployment_config.drift()`): the embedding endpoint's values only in a platform
    # admin's `/v1/health`; None = not a server process.
    config_drift: tuple[str, ...] | None = None
    # OTel metrics tables without the `mapValues(Attributes)`
    # skip index the erasure leg needs; `None` = not probed (doctor shell,
    # ClickHouse down, leg off).
    otel_metrics_unindexed: tuple[str, ...] | None = None
    # How loom.run_reads is stored (`run_reads.Shape`: postgres, shared, single, quorum,
    # two_replicas); None = not probed (doctor shell, ClickHouse down).
    run_reads_shape: str | None = None
    # Seconds since this process read loom.revoked_tokens (inf = never);
    # None = not a server process.
    revocation_age_s: float | None = None
    # `server.auth.keyring.status()`; None = not a server process.
    keyring: Mapping[str, Any] | None = None
    # The sealing root's state in this process (`secrets_at_rest.sealing_state()`): `ready`,
    # `unavailable` (the key manager has not unwrapped it) or `none`; None = not read.
    sealing_state: str | None = None
    # Why this process refuses its sealing configuration (`sealing.configuration_refusal()`),
    # a root the key manager unwrapped after the startup gate passed included; '' = none.
    sealing_refusal: str = ""
    # Whether repository jobs run inside the sandbox (code/app/index/sandbox.py):
    # None = not probed yet in this process.
    repo_sandbox: bool | None = None
    # Why the host layout refuses sandboxed jobs ('' = it does not).
    repo_sandbox_refusal: str = ""
    # Whether ClickHouse answered `/v1/health`'s ping: None = not pinged (`loom doctor`,
    # the `loom.health.problems` gauge).
    ch_ok: bool | None = None
    # The ping's error kind when it failed ('' when it named none).
    ch_error: str = ""
    # Whether a read as LOOM_CH_READER_USER worked: None = not probed or unset.
    ch_reader_ok: bool | None = None
    # ClickHouse's answer when that read failed.
    ch_reader_error: str = ""
    # insights.query's analyst user: True = the last probe passed, False = a
    # finding, None = no probe answer (`analysis_error` set once that lasts).
    analysis_ok: bool | None = None
    analysis_error: str = ""
    # The finding's own fix, when it has one.
    analysis_fix: str = ""
    # How insights.query's document sets reach a statement: `external`, `parameter`,
    # `none` (the analyst user reads neither), or '' before a probe answered.
    analysis_doc_set_form: str = ""
    # Native assistant configuration readiness; None when disabled.
    assistant_ok: bool | None = None
    assistant_error: str = ""
    # Why the online answer judge grades nothing while its sample rate is above 0
    # (`answer_judge.readiness()`): '' when it is ready or off.
    answer_judge_unready: str = ""
    # Why this process found the SQL surface admitting no row under the Postgres authority
    # (`sql_surface_pg.closed()`): '' when it reads Postgres, None when not looked at.
    sql_surface_closed: str | None = None
    # Whether the `sql_surface_unprovisioned` message carries that reason, which can name
    # the Postgres host, database and role, a ClickHouse replica's host and the host
    # LOOM_CH_ANALYST_HOST names: a platform admin's `/v1/health` alone. Anyone else reads
    # that the views admit no row.
    sql_surface_cause_shown: bool = False
    # Whether a sign-in lately found loom.oauth_signin_state at its key limit; under the
    # Postgres authority, whether a device start was refused at its bound.
    oauth_signin_state_full: bool = False
    # Under the Postgres authority, the attempt kinds whose new keys this process was
    # refused lately (`attempts.full_kinds()`).
    auth_attempts_full: tuple[str, ...] = ()
    # Provider participants this process's last sweep could not retire
    # (`provider_barrier.stale_participants()`): None = not swept yet.
    stale_participants: tuple[Mapping[str, str], ...] | None = None
    # Cut-off carried writes held past their release or uncountable
    # (`rmt_carry.pinned_overdue()`): None = not a server process.
    carry_pinned: tuple[Mapping[str, Any], ...] | None = None
    # Why the dashboard's stored model configuration is not applied: a server's
    # (`provider_runtime.refused_configuration()`, naming the host it found off the gateway
    # only in a platform admin's `/v1/health`), or `loom doctor`'s own gateway check of the
    # saved configuration (`provider_runtime.gateway_refusal`); '' otherwise.
    refused_configuration: str = ""
    # The code-index tiers failing past the warn threshold, one row per entry and
    # tier (`server.code.app.index.tier_health.problem_rows`): org, namespace, tier,
    # kind, since, failed_passes, lag_commits, reason, restricted, repo, branch, error,
    # fix, severity. None = not read here.
    code_tier_failures: tuple[Mapping[str, Any], ...] | None = None
    # Which entries the `code_tier_failing` message names, with their error: `none`
    # (anonymous `/v1/health`), `unrestricted` (a platform admin's: no admin role
    # reads a restricted namespace) or `all` (the doctor, run on the host with the
    # deployment's own credentials).
    code_tier_names: Literal["none", "unrestricted", "all"] = "none"
    # Repository entries this process knows the deployment indexes itself
    # (`repos.known_repo_count`); None = not counted here.
    code_repos: int | None = None
    # Configured repositories nothing indexes (`ingest_trigger.untriggered`). None =
    # not read here.
    code_repos_untriggered: int | None = None
    # Repositories whose memory links have trailed their indexed head for longer than a
    # link pass may take (`server.memory.app.code_link_lag.behind`): None = not read
    # here, or linking is off.
    memory_links_behind: int | None = None
    document_anchors_behind: int | None = None
    # Repositories whose operator entry differs from their stored audience grants at the
    # same configuration generation (`audience_config.drift`). None = not read here.
    code_audience_drift: int | None = None
    # `<setting> (<formats>)` of each extractor route that takes a checked format and does
    # not detect hidden text (`extractors.hidden_text_missing`). None = not read here.
    extractor_hidden_text_missing: tuple[str, ...] | None = None
    # Why out-of-date checks do not run for the repositories whose memories name a PR or
    # issue, one row per cause (`server.memory.app.event_coverage_gaps.gaps`): cause, word,
    # reason (with `{host}` unfilled), hosts, setting, action, names. None = not read here.
    out_of_date_gaps: tuple[Mapping[str, Any], ...] | None = None
    # Whether the `out_of_date_checks_*` problems name the repositories and forge hosts and
    # give the operator's own fix (`loom doctor`), or carry counts only (`/v1/health`).
    out_of_date_names: bool = False
    # Audit rows this process could not write, by event type
    # (`audit.stats()["by_event_type"]`); None = not a server process.
    audit_dropped: Mapping[str, int] | None = None
    # Trace roots this process exported in the last hour that no entry point or registered
    # origin opened (`roots.orphan_roots_last_hour()`); None = no trace census here.
    trace_orphans: int | None = None
    # Each model endpoint host this process called over plain HTTP or with no key in the
    # last hour, with the worse of the two: `plain_http` or `keyless`
    # (`endpoint_posture.observed()`). Empty before boot.
    model_endpoints_seen: Mapping[str, str] = field(default_factory=dict)
    # Whether the `model_endpoint_insecure` problems name each endpoint's host and the
    # reason it is allowed: `hosts` (a platform admin's `/v1/health`, the doctor) or
    # `none` (anyone else: the setting alone).
    endpoint_names: Literal["none", "hosts"] = "none"
    # The last hour's calls to hosts the outbound host allowlist does not list, from every
    # replica (`server.observability.egress.refusals_for_health`); () = none, or not read.
    egress_refusals: tuple[EgressRefusal, ...] = ()
    # Whether the `egress_refused` message names the hosts and components, and the
    # `egress_mode_ignored` one the rule: `hosts` for a platform admin's `/v1/health` and
    # the doctor, `none` for anyone else.
    egress_names: Literal["none", "hosts"] = "none"
    # outbound_hosts_mode is enforce while a live process runs a release without the
    # outbound host check or, with outbound_hosts_implicit false, one that still lists the
    # endpoint settings' hosts (`server.observability.egress.egress_state`).
    egress_pending: bool = False
    # Why the stored outbound_hosts_mode override is not in force in this process
    # (`settings_overrides.ignored`); None = it is in force, or none is stored.
    egress_mode_ignored: str | None = None
    # The security canary's newest round (`CanaryHealth`); None = not read here.
    security_canary: CanaryHealth | None = None
    # Why this process's outbound screen last could not run, within the last 15 minutes
    # (`server.knowledge.app.outbound_screen.recent_unavailable`); '' = it could.
    outbound_screen_unavailable: str = ""
    # Whether the security canary's problems are listed: a platform admin's `/v1/health`.
    # `/v1/health` answers anonymous callers, and that a refusal does not hold, or that the
    # canary does not run, tells an attacker when to try, so anyone else reads none of them.
    canary_shown: bool = False
    env: Mapping[str, str] = field(default_factory=lambda: os.environ)
    # Saved keys take precedence over the environment, including explicit empty keys.
    saved_keys: Mapping[str, bool] = field(default_factory=saved_key_presence)
    # Whether the model settings and keys graded here are the ones the deployment serves. A
    # server process grades what it loaded: True, None while the committed configuration is
    # held sealed, or False once that configuration opens under no root
    # (`provider_runtime.configuration_served`). The doctor grades the environment's: True
    # when no configuration saved in Settings → Models & keys is active, and when one is but
    # the gateway check refuses it (`refused_configuration`), as a server then keeps the
    # environment's; False when one is active and the doctor opened it and the gateway check
    # accepts it, or when the doctor cannot open it; None when it could not read which.
    models_served: bool | None = True
    # Where `models_served` is None, why the doctor could not read which configuration
    # serves (`doctor._read_failure`, or what is not set), or why a server does not know it.
    models_unread: str = ""
    # The embedder of the configuration saved in Settings → Models & keys that serves: in
    # a server, the one it applied (`embedder.applied_saved_embedder`); in the
    # doctor, where one serves (`models_served` False), as it read it from the envelope.
    # None where the environment's settings serve, and where no root the doctor holds
    # opens the envelope.
    saved_embedder: SavedEmbedder | None = None
    # Why a server refuses to start on a search rerank default, read from the values the
    # process started with (`settings_overrides.as_started`), as the boot reads them
    # before any runtime override applies. The doctor passes it; a server that answers
    # `/v1/health` started, so it has none.
    rerank_refusal_at_boot: str = ""


def _keyless() -> bool:
    """Model calls take a workload token instead of a provider key (server/llm/gateway.py)."""
    from server.llm import gateway

    return gateway.keyless()


def _embedder_key_envs(provider: str) -> tuple[str, ...]:
    """The key variables the embedder reads for `provider` (its own table)."""
    from server.embedding.embedder import KEY_ENVS

    return KEY_ENVS.get(provider, ())


def _llm_key_env(provider: str) -> str | None:
    """The key variable the LLM client reads for `provider`."""
    from server.core.llm_provider import KEY_ENV_BY_PROVIDER

    return KEY_ENV_BY_PROVIDER.get(provider)


def _key_env_for_health_name(name: str, state: HealthState) -> str | None:
    """The key behind a provider_health entry (`<provider>:<kind>`, e.g.
    openai:embeddings, anthropic:messages); None for a name no key backs. A provider that
    embeds without a key (`OPTIONAL_KEY_ENVS`) is backed by its key only where one is set,
    saved or in the environment."""
    from server.embedding.embedder import OPTIONAL_KEY_ENVS

    provider = name.split(":", 1)[0]
    if found := _llm_key_env(provider) or next(iter(_embedder_key_envs(provider)), None):
        return found
    optional = OPTIONAL_KEY_ENVS.get(provider, ())
    if state.saved_keys.get(provider, any(state.env.get(k) for k in optional)):
        return next(iter(optional), None)
    return None


def _embedder_provider(settings: Any) -> str:
    """The provider of the graded `settings`' embedder, from their own
    `embedding_provider`, which may not be this process's."""
    from server.embedding.embedder import provider_for

    try:
        return provider_for(str(settings.embedding_model), str(settings.embedding_provider))
    except ValueError:
        return "unknown"


def _fake_severity(settings: Any) -> Severity:
    """A configured fake, or an LLM that falls back to one, is a `warn` so the stock dev
    stack stays `status: ok`; `LOOM_REQUIRE_REAL_PROVIDERS=true` (production) makes it an
    `error`."""
    return "error" if bool(settings.require_real_providers) else "warn"


def _why_boot_may_start(state: HealthState) -> str:
    """'' where a process on the graded embedder refuses to start, so its problem is an
    error, whatever LOOM_REQUIRE_REAL_PROVIDERS says: the graded settings are the ones the
    deployment serves, and no embedder stands in. Otherwise why the problem is a warn: a
    saved configuration serves instead, or may (`_saved_serves`); or the gateway check
    refuses the saved configuration, so model work is held (`model_configuration_refused`,
    an error), the process starts without the check, and the replacement saved may serve
    another embedder."""
    if state.refused_configuration:
        return (
            "the configuration saved in Settings → Models & keys is not applied "
            "(model_configuration_refused)"
        )
    return _saved_serves(state)


def _saved_serves(state: HealthState) -> str:
    """'' where the graded settings are the ones served (`models_served` True). Otherwise why a
    configuration saved in Settings → Models & keys replaces them: it serves (False), naming
    its embedder where the doctor opened it, and the roots tried where no root opens it, in
    the doctor or in a server that holds it; or it may (None), as the doctor grades the
    environment's settings and the server boots on the saved ones, or as a server holds the
    committed one sealed under a root it does not hold
    (`provider_runtime.sealed_configuration_unread`). Whether the saved embedder embeds is
    graded on its own line (`_saved_embedder_problem`)."""
    if state.models_served is False:
        if state.saved_embedder is None:
            from server.core.secrets_at_rest import root_names

            return (
                "the configuration saved in Settings → Models & keys serves instead, which "
                f"does not open with {root_names()}, so whether its embedder embeds is not "
                "checked"
            )
        return (
            "the configuration saved in Settings → Models & keys serves "
            f"{state.saved_embedder.model} instead"
        )
    if state.models_served is None:
        why = f" ({state.models_unread})" if state.models_unread else ""
        return (
            "whether a configuration saved in Settings → Models & keys serves instead "
            f"could not be read{why}"
        )
    return ""


def _embedder_key_missing(model: str, keys: tuple[str, ...], state: HealthState) -> Problem:
    """Graded by `_why_boot_may_start`."""
    from server.embedding.embedder import missing_key_fix, missing_key_reason

    needs = missing_key_reason(model, keys)
    saved = _why_boot_may_start(state)
    if not saved:
        return Problem(
            "embedder_key_missing",
            "error",
            f"{needs}, which is not set: a server or workers process refuses to start, and "
            "a running one embeds nothing.",
            missing_key_fix(keys),
        )
    return Problem(
        "embedder_key_missing",
        "warn",
        f"{needs}, which the environment does not set, and {saved}. Without a saved "
        "configuration a server or workers process refuses to start, and a reset to the "
        "environment's settings is refused.",
        f"Set {keys[0]} in the environment of every server and workers process, or choose "
        "an embedder that needs no key (LOOM_EMBEDDING_MODEL=local).",
    )


def _local_embedder_extra_missing(model: str, state: HealthState) -> Problem:
    """The boot refuses the local embedder without its package as it refuses a missing
    key (`embedder.served_refusal`), so it is graded the same (`_why_boot_may_start`), with the
    fix the refusal prints. Except where a search rerank default runs on the same package:
    the server refuses that before it reads any saved configuration or applies a runtime
    override (`boot.require_local_rerank_package`), so it stays an error."""
    from server.embedding.embedder import LOCAL_EXTRA_FIX, local_extra_missing_reason

    lacks = local_extra_missing_reason(model)
    if not (saved := _why_boot_may_start(state)):
        return Problem(
            "local_embedder_extra_missing",
            "error",
            f"{lacks}: a server or workers process refuses to start, and a running one "
            "embeds nothing.",
            LOCAL_EXTRA_FIX,
        )
    if rerank := state.rerank_refusal_at_boot:
        return Problem(
            "local_embedder_extra_missing",
            "error",
            f"{lacks}, and {saved}, but a server still refuses to start on its search "
            f"rerank default ({rerank}).",
            f"{LOCAL_EXTRA_FIX} Without the package, the search rerank default must name "
            "another reranker as well.",
        )
    return Problem(
        "local_embedder_extra_missing",
        "warn",
        f"{lacks}, and {saved}. A server or workers process still refuses to start without "
        "a saved configuration, or with one that serves a local model too, and a reset to "
        "the environment's settings is refused.",
        LOCAL_EXTRA_FIX,
    )


def _fake_embedder(model: str, settings: Any, state: HealthState) -> Problem:
    """Graded by `_saved_serves`, as a missing key is: where a saved configuration serves
    instead, or may, the fake serves only without it or after a reset to the environment's
    settings, so the problem is a warn that says so, whatever LOOM_REQUIRE_REAL_PROVIDERS
    says. A refused saved configuration does not change it, as no boot refuses the fake."""
    from server.embedding.embedder import FAKE_EMBEDDER_FIX

    stub = f"The embedder is the fake n-gram stub (LOOM_EMBEDDING_MODEL={model})"
    overlap = "search ranks by character overlap, not meaning"
    if not (saved := _saved_serves(state)):
        return Problem(
            "fake_embedder", _fake_severity(settings), f"{stub}: {overlap}.", FAKE_EMBEDDER_FIX
        )
    keep = (
        "Set the embedding settings in the environment of every server and workers "
        "process (LOOM_EMBEDDING_MODEL, LOOM_EMBEDDING_DIM and the model's key) to those "
        "the saved configuration serves, so a reset to the environment's settings keeps "
        "its vectors."
    )
    # Unread, the fake may be what serves: the fix covers both.
    fix = keep if state.models_served is False else f"{keep} If none is saved: {FAKE_EMBEDDER_FIX}"
    return Problem(
        "fake_embedder",
        "warn",
        f"{stub}, and {saved}. Without a saved configuration, or after a reset to the "
        f"environment's settings, {overlap}.",
        fix,
    )


def _saved_embedder_problem(state: HealthState) -> Problem | None:
    """The problem for the embedder of the saved configuration that serves
    (`HealthState.saved_embedder`), where it cannot embed: a process loads that
    configuration and then refuses to start (`boot.require_embedder`), so it is an error
    whatever the environment's embedder is."""
    from server.embedding.embedder import saved_embedder_gap

    if state.saved_embedder is None or not (gap := saved_embedder_gap(state.saved_embedder)):
        return None
    code, cause, fix = gap
    return Problem(
        code,
        "error",
        f"{cause[:1].upper()}{cause[1:]}: a server or workers process refuses to start once "
        "it loads that configuration, and a running one embeds nothing.",
        fix,
    )


def _embedder_problems(settings: Any, state: HealthState) -> list[Problem]:
    out: list[Problem] = []
    model = str(settings.embedding_model)
    provider = _embedder_provider(settings)
    saved = _saved_embedder_problem(state)
    if saved is not None:
        out.append(saved)
    if provider == "fake":
        out.append(_fake_embedder(model, settings, state))
    else:
        from server.embedding.embedder import KeysMissing, LocalExtraMissing, cannot_embed

        # The embedder's own rule, over this state's saved keys and environment.
        def key(name: str) -> bool:
            env = any(state.env.get(k) for k in _embedder_key_envs(name))
            return state.saved_keys.get(name, env)

        reason = cannot_embed(provider, key)
        own = None
        if isinstance(reason, KeysMissing):
            own = _embedder_key_missing(model, reason.keys, state)
        if isinstance(reason, LocalExtraMissing):
            own = _local_embedder_extra_missing(model, state)
        # Beside the saved embedder's error of the same code, which decides the boot, the
        # graded settings' own entry (the environment's warn in the doctor, the served
        # settings' error in a server) would be a second line under that code.
        if own is not None and (saved is None or own.code != saved.code):
            out.append(own)
    if state.probed_dim is not None and state.probed_dim != int(settings.embedding_dim):
        out.append(
            Problem(
                "embedding_dim_mismatch",
                "error",
                f"{model} returns {state.probed_dim}-dim vectors but "
                f"LOOM_EMBEDDING_DIM={settings.embedding_dim}: writes at the configured "
                "width fail or mis-rank.",
                f"Set LOOM_EMBEDDING_DIM={state.probed_dim} and run `loom reembed` if rows "
                "were written at the old width.",
                source="runtime",
            )
        )
    if state.width_mismatches:
        groups: dict[tuple[int, int], list[str]] = {}
        for column, widths in sorted(state.width_mismatches.items()):
            groups.setdefault(widths, []).append(column)
        columns = "; ".join(
            f"{stored}-dim columns written at {written}: {', '.join(cols[:3])}"
            + (f" and {len(cols) - 3} more" if len(cols) > 3 else "")
            for (stored, written), cols in groups.items()
        )
        out.append(
            Problem(
                "coded_width_mismatch",
                "error",
                f"A Quantized codec fixes its column's width when the table is created, so "
                f"these writes fail: {columns}.",
                "Use a model that supports the stored width. For a saved setup, choose that "
                "width in Settings → Models & keys. For an environment setup, set "
                "LOOM_EMBEDDING_DIM for the main model or the label's dim in "
                "LOOM_CODE_VECTOR_TABLES for a routed code table, then recreate the container.",
                source="runtime",
            )
        )
    return out


def _has_llm_key(provider: str, state: HealthState) -> bool:
    """Whether calls to `provider` can be made: it needs no key, one is saved or in the
    environment, or a workload token stands in. A key saved empty is no key."""
    env = _llm_key_env(provider)
    return not env or state.saved_keys.get(provider, bool(state.env.get(env))) or _keyless()


def _llm_problems(settings: Any, state: HealthState) -> list[Problem]:
    provider = str(settings.llm_provider)
    if provider == "none":
        return []  # the operator chose no server LLM: not a fake, and nothing is missing
    if provider == "fake":
        return [
            Problem(
                "fake_llm",
                _fake_severity(settings),
                "The LLM is the fake echo client (LOOM_LLM_PROVIDER=fake): extraction, "
                "entity tagging and memory.ask synthesis produce nothing.",
                "Choose an LLM in Settings → Models & keys, or set LOOM_LLM_PROVIDER=openai "
                "with OPENAI_API_KEY (or anthropic with ANTHROPIC_API_KEY) and LOOM_LLM_MODEL.",
            )
        ]
    if not _has_llm_key(provider, state):
        key_env = _llm_key_env(provider)
        # Say how the provider was chosen — an inferred openai
        # with no key is the case worth naming.
        how = (
            f"was inferred from {settings.llm_provider_source()}"
            if settings.llm_provider_inferred()
            else "is set by LOOM_LLM_PROVIDER"
        )
        return [
            Problem(
                "llm_key_missing",
                _fake_severity(settings),
                f"LOOM_LLM_PROVIDER={provider} {how} but {key_env} is not set — every LLM "
                "call runs on the fake echo client and extracts nothing.",
                f"Add the key in Settings → Models & keys, or set {key_env}, or "
                "LOOM_LLM_PROVIDER=fake to make the fake explicit.",
            )
        ]
    return []


def _job_problems(settings: Any, state: HealthState) -> list[Problem]:
    """The jobs that do not run for want of a model key, and a conflict resolver left off.
    None while the graded settings may not be the ones served: a saved configuration sets
    some of these models itself."""
    if state.models_served is not True:
        return []
    from server.llm.job_models import job_problems

    found = job_problems(settings, lambda provider: _has_llm_key(provider, state))
    return [Problem(j.code, j.severity, j.message, j.fix) for j in found]


# The `sealing_root` problem's fixes, while the key manager has not unwrapped the root and
# where the sealing configuration is refused; `ops.health`'s session line gives the one that
# applies for a configuration held sealed too (`ops.sealed_hold_gap`).
SEALING_ROOT_UNWRAP_FIX = (
    "Check LOOM_SEALING_KMS_COMMAND and the key manager; stored credentials do not open "
    "until it answers."
)
SEALING_REFUSAL_FIX = "Correct the sealing settings it names, then restart the replicas."

# How to end the hold of a saved configuration the gateway check refuses: the
# `model_configuration_refused` problem and the session-search gap it leaves
# (`ops.session_search_checks`) both print it.
MODEL_CONFIGURATION_REFUSED_FIX = (
    "Save one whose endpoints are in LOOM_INFERENCE_GATEWAY_HOSTS (Settings, "
    "Models & keys), or reset it to the environment's."
)


def _runtime_problems(state: HealthState) -> list[Problem]:
    out: list[Problem] = []
    if state.refused_configuration:
        out.append(
            Problem(
                "model_configuration_refused",
                "error",
                "The model configuration saved in the dashboard is not applied: "
                f"{state.refused_configuration}. A server that reads it refuses every "
                "data-plane request (503 GATEWAY_REQUIRED) and is not ready until a "
                "replacement is saved or the configuration is reset; one that needs a "
                "rebuild is then held as a model change (503 MODEL_CHANGE_IN_PROGRESS) "
                "until it is applied.",
                MODEL_CONFIGURATION_REFUSED_FIX,
                source="runtime",
            )
        )
    providers = (state.provider_status or {}).get("providers") or {}
    for name, entry in sorted(providers.items()):
        if not entry.get("failing"):
            continue
        err = str(entry.get("last_error") or "unknown error")
        age = entry.get("last_error_age_s")
        when = f" {age}s ago" if age is not None else ""
        if name.startswith("local:"):
            # A model server the operator runs has no key: it is down or lacks the model.
            fix = (
                "Check that the model server at LOOM_LOCAL_LLM_BASE_URL is running and "
                "serves the models Loom names (Ollama: ollama pull <model>)"
            )
        elif name.startswith("vertex:"):
            fix = (
                "Check Google Application Default Credentials, Vertex AI permissions, "
                "model availability and project quota"
            )
        else:
            key_env = _key_env_for_health_name(name, state)
            behind = f"{key_env}'s quota" if key_env else f"the key and quota behind {name}"
            fix = f"Check {behind} and the provider's status page"
        out.append(
            Problem(
                f"provider_failing:{name}",
                "error",
                f"The last call to {name} failed{when}: {err}",
                f"{fix}; the flag clears on the next successful call.",
                source="runtime",
            )
        )
    return out


def _revocation_problems(settings: Any, state: HealthState) -> list[Problem]:
    """A snapshot never read refuses every token (503); one that stopped
    refreshing lets a token revoked since then keep authenticating."""
    age = state.revocation_age_s
    if age is None or not settings.auth_actually_required():
        return []
    store = "Postgres (LOOM_PG_DSN)" if pg.enabled() else "ClickHouse"
    fix = f"Check this process can reach {store}; the snapshot reloads on the next refresh."
    if age == float("inf"):
        return [
            Problem(
                "revocation_not_loaded",
                "error",
                "The token revocation list has not loaded: every bearer is refused with 503.",
                fix,
                source="runtime",
            )
        ]
    max_stale = float(settings.jwt_revocation_max_stale_seconds)
    if age > max_stale:
        return [
            Problem(
                "revocation_too_stale",
                "error",
                f"The token revocation list was last read {int(age)}s ago, past the "
                f"{int(max_stale)}s bound: every bearer is refused with 503.",
                fix,
                source="runtime",
            )
        ]
    stale_after = min(max_stale, max(300.0, 10 * float(settings.jwt_revocation_cache_ttl_seconds)))
    if age > stale_after:
        return [
            Problem(
                "revocation_stale",
                "warn",
                f"The token revocation list was last read {int(age)}s ago: a token revoked "
                "since then still authenticates on this process until the snapshot is "
                f"{int(max_stale)}s old.",
                fix,
                source="runtime",
            )
        ]
    return []


# The Postgres migration that creates the keyring's table under the Postgres authority.
_KEYRING_PG_MIGRATION = "080_signing_keys.sql"


def _keyring_read_fix() -> str:
    """What to check when the keyring was never read: the store that holds it."""
    if pg.enabled():
        return (
            "Check that this process reaches Postgres (LOOM_PG_DSN) and that its Postgres "
            f"migration {_KEYRING_PG_MIGRATION}, which creates loom.signing_keys, is applied; "
            "the server log names the read error."
        )
    return (
        "Check that this process's ClickHouse user can SELECT loom.signing_keys "
        "and that migration 033 is applied; the server log names the read error."
    )


def _keyring_problems(state: HealthState) -> list[Problem]:
    """A keyring this process never read, keys it cannot open (another root
    secret sealed them) and a keyring that leaves it nothing to sign with."""
    k = state.keyring
    if k is None:
        return []
    if not k.get("loaded"):
        return [
            Problem(
                "keyring_not_loaded",
                "error",
                "This process has not read loom.signing_keys since it started: every token "
                "it is shown answers 503 and nothing can be signed.",
                _keyring_read_fix(),
                source="runtime",
            )
        ]
    out: list[Problem] = []
    if k.get("root_row") == "other":
        out.append(
            Problem(
                "keyring_root_mismatch",
                "error",
                "LOOM_JWT_SECRET is not the root secret loom.signing_keys was recorded under: "
                "tokens of the keys the other processes sign with are refused here.",
                "Give this process the deployment's LOOM_JWT_SECRET; if the root was "
                "replaced on purpose, run `loom signing-key record-root` with the new one.",
                source="runtime",
            )
        )
    if k.get("unsealable") and state.sealing_state == "unavailable":
        out.append(
            Problem(
                "signing_keys_unsealable",
                "warn",
                f"Signing key(s) {', '.join(k['unsealable'])} open here once the key manager "
                "unwraps the sealing root: until then their HS256 tokens answer 503.",
                "Fix the `sealing_root` problem; the keyring is read again once the key "
                "manager answers.",
                source="runtime",
            )
        )
    elif k.get("unsealable"):
        roots = secrets_at_rest.root_names()
        out.append(
            Problem(
                "signing_keys_unsealable",
                "warn",
                f"Signing key(s) {', '.join(k['unsealable'])} do not unseal with {roots} "
                "here: their tokens are refused, and none of them signs here.",
                f"Run this process with the {roots} the keys were sealed under, or retire a "
                "key nothing signs with (`loom signing-key retire <kid>`).",
                source="runtime",
            )
        )
    if not k.get("signing_kid"):
        out.append(
            Problem(
                "no_signing_key",
                "error",
                "No signing key is active here, and kid 'default' is retired or "
                "LOOM_JWT_SECRET signs neither HS256 nor RS256: every sign-in and "
                "token mint answers 503 NO_SIGNING_KEY.",
                "Run `loom signing-key rotate` with the deployment's LOOM_JWT_SECRET.",
                source="runtime",
            )
        )
    return out


def _sealing_problems(state: HealthState) -> list[Problem]:
    """A sealing configuration this process refuses (with auth on, no sealing root among
    them), and a sealing root the key manager has not unwrapped."""
    if state.sealing_refusal:
        return [
            Problem(
                "sealing_root",
                "error",
                f"The sealing configuration is refused: {state.sealing_refusal}.",
                SEALING_REFUSAL_FIX,
            )
        ]
    if state.sealing_state != "unavailable":
        return []
    return [
        Problem(
            "sealing_root",
            "error",
            "The key manager has not unwrapped LOOM_SEALING_KMS_KEY: every stored "
            "credential answers 503 sealing_unavailable.",
            SEALING_ROOT_UNWRAP_FIX,
            source="runtime",
        )
    ]


def _auth_problems(settings: Any) -> list[Problem]:
    if not str(settings.jwt_secret):
        return [
            Problem(
                "jwt_secret_empty",
                "error",
                "LOOM_JWT_SECRET is empty: `loom mint-token` and the dashboard cannot sign tokens.",
                "Set LOOM_JWT_SECRET to a random secret (`openssl rand -hex 32`).",
            )
        ]
    # The doctor grades this WARN (a boot still works); the same severity here keeps the two
    # surfaces in agreement.
    if settings.jwt_secret_is_dev_default() and settings.auth_actually_required():
        return [
            Problem(
                "dev_jwt_secret",
                "warn",
                "LOOM_JWT_SECRET is the checked-in dev default with auth on: anyone who "
                "has read this repo can mint tokens this server accepts.",
                "Set LOOM_JWT_SECRET to a random secret (`openssl rand -hex 32`) and "
                "re-mint every token.",
            )
        ]
    return []


def _exposure_problems(settings: Any) -> list[Problem]:
    """A server others can reach (non-loopback LOOM_BIND_HOST) without its
    safeguards, and forwarded-header or CORS settings that trust everyone.
    The bind ones also stop the server at boot unless LOOM_ALLOW_INSECURE=1."""
    from server.auth import keyring
    from server.auth.public_url import cors_origin_list
    from server.core.hosts import is_loopback_host

    out: list[Problem] = []
    reachable = not is_loopback_host(str(settings.bind_host))
    severity: Severity = "warn" if settings.allow_insecure else "error"
    if reachable and not str(settings.public_base_url).strip():
        out.append(
            Problem(
                "public_base_url_missing",
                "error",
                f"LOOM_BIND_HOST={settings.bind_host} is not loopback and LOOM_PUBLIC_BASE_URL "
                "is unset: the server refuses to start.",
                "Set LOOM_PUBLIC_BASE_URL to the address clients use, or bind 127.0.0.1.",
            )
        )
    if reachable and not settings.auth_actually_required():
        out.append(
            Problem(
                "insecure_bind_auth_off",
                severity,
                f"Auth is off on a non-loopback bind (LOOM_BIND_HOST={settings.bind_host}): "
                "anyone who reaches the port has full access.",
                "Turn auth on or bind 127.0.0.1 (LOOM_ALLOW_INSECURE=1 only if the port is "
                "not actually reachable).",
            )
        )
    if reachable and settings.jwt_secret_is_dev_default():
        out.append(
            Problem(
                "insecure_bind_dev_secret",
                severity,
                f"LOOM_JWT_SECRET is the checked-in dev default on a non-loopback bind "
                f"(LOOM_BIND_HOST={settings.bind_host}).",
                "Set LOOM_JWT_SECRET to a random secret (`openssl rand -hex 32`) or bind "
                "127.0.0.1.",
            )
        )
    if reachable and settings.mcp_auth_mode == "open":
        out.append(
            Problem(
                "insecure_bind_mcp_open",
                severity,
                f"LOOM_MCP_AUTH_MODE=open on a non-loopback bind "
                f"(LOOM_BIND_HOST={settings.bind_host}): every MCP tool runs with no principal.",
                "Set LOOM_MCP_AUTH_MODE=required or bind 127.0.0.1.",
            )
        )
    if reachable and settings.self_signup_served():
        named = not settings.signup_open_without_trust_network()
        out.append(
            Problem(
                "insecure_bind_open_signup",
                "info" if named else severity,
                f"LOOM_SELF_SIGNUP=open on a non-loopback bind (LOOM_BIND_HOST="
                f"{settings.bind_host}): anyone who reaches the port can sign up and gets a "
                "writer token.",
                "Set LOOM_SELF_SIGNUP=off or bind 127.0.0.1 unless everyone who can reach the "
                "port may have an account."
                if named
                else "Set LOOM_IDENTITY_PROVIDER=trust-network if everyone who can reach the "
                "port may have an account, turn self-signup off, or bind 127.0.0.1.",
            )
        )
    weak = keyring.weak_keys(settings) if reachable else []
    if weak:
        out.append(
            Problem(
                "insecure_bind_weak_key",
                severity,
                f"{', '.join(weak)} {'is' if len(weak) == 1 else 'are'} below the minimum key "
                "size on a non-loopback bind "
                f"(LOOM_BIND_HOST={settings.bind_host}).",
                f"Use a random secret of {keyring.MIN_HMAC_BYTES} or more bytes "
                f"(`openssl rand -hex 32`) and RSA keys of {keyring.MIN_RSA_BITS} bits or "
                "more, or bind 127.0.0.1.",
            )
        )
    if "*" in [p.strip() for p in str(settings.trusted_proxies).split(",")]:
        out.append(
            Problem(
                "trusted_proxies_any",
                "warn",
                "LOOM_TRUSTED_PROXIES is '*': any caller can set its own X-Forwarded-For "
                "(rate-limit address) and X-Forwarded-Proto.",
                "List the proxy addresses or CIDRs in front of Loom.",
            )
        )
    try:
        cors_origin_list(str(settings.cors_origins))
    except RuntimeError:
        out.append(
            Problem(
                "cors_wildcard",
                "error",
                "LOOM_CORS_ORIGINS contains '*' while CORS allows credentials: the server "
                "refuses to start.",
                "List the exact origins allowed to call Loom from a browser.",
            )
        )
    return out


def _deployment_problems(settings: Any, state: HealthState) -> list[Problem]:
    out: list[Problem] = []
    if state.carry_pinned:
        ids = ", ".join(q for p in state.carry_pinned for q in p["query_ids"])
        out.append(
            Problem(
                "carry_write_pinned",
                "warn",
                f"A cut-off write (queries {ids}) is still held: "
                f"{state.carry_pinned[0]['error']}. Until it is released this process "
                "acknowledges the older column lists, so a boot after a migration waits for it.",
                "Grant the Loom user SELECT on system.processes (clusterAllReplicas on "
                "LOOM_CH_CLUSTER), or check LOOM_CH_CLUSTER names this cluster.",
                source="schema",
            )
        )
    pending = state.pending_migrations
    if pending:
        names = ", ".join(pending[:3]) + (", …" if len(pending) > 3 else "")
        out.append(
            Problem(
                "pending_migrations",
                "error",
                f"{len(pending)} migration(s) the schema lacks: {names}. Ops that read "
                "the new columns fail until they run.",
                "Run `loom migrate` (or set LOOM_BOOT_MIGRATE=true and restart).",
                source="schema",
            )
        )
    if (
        state.instance_label is not None
        and not state.instance_label
        and not bool(settings.deployment)
    ):
        out.append(
            Problem(
                "instance_label_missing",
                "warn",
                "LOOM_INSTANCE_LABEL is empty: rows this process writes cannot be "
                "attributed to a launcher.",
                "Set LOOM_INSTANCE_LABEL=<who>:<what>:<port>, or LOOM_DEPLOYMENT=1 for the "
                "compose deployment only.",
            )
        )
    if state.worker_lease_given_up:
        out.append(
            Problem(
                "workers_lease_given_up",
                "warn",
                f"This process gave the workers lease up: {state.worker_lease_given_up}. "
                "It runs no background workers for a few minutes, then asks again; "
                "another process takes them meanwhile.",
                "Read the workers child's log lines (`loom.workers.child`) for why it exits.",
                source="workers",
            )
        )
    elif state.worker_lease_held is False and state.worker_lease_error:
        out.append(
            Problem(
                "workers_lease_unreachable",
                "warn",
                f"This process could not ask for the workers lease: {state.worker_lease_error}. "
                "If every process sees this, no process runs the background workers.",
                _LEASE_FIX_POSTGRES if pg.enabled() else _LEASE_FIX_CLICKHOUSE,
                source="workers",
            )
        )
    elif state.worker_lease_held is False:
        if absent := _lease_absent(settings, state.worker_lease_holder_live):
            out.append(absent)
    return out


_LEASE_FIX_CLICKHOUSE = (
    "Check that this host reaches ClickHouse and its Keeper (LOOM_CH_HOST) and that its "
    "user may write loom._migration_lock."
)
_LEASE_FIX_POSTGRES = (
    "Check that this host reaches Postgres (LOOM_PG_DSN) and that its user may write "
    "loom.leases. A call cut at its bound (a twelfth of LOOM_SUPERVISOR_LEASE_TTL_S) is a "
    "slow answer, most often a commit waiting for a synchronous standby whose flush lags "
    "(pg_stat_replication): until the lag drops below the bound no process can hold the "
    "lease, and the background workers stop in every process."
)
_RUN_HERE = "On a ClickHouse no deployment uses, set LOOM_BACKGROUND_WORKERS=on to run them here."
_ON_NOT_COUNTED = (
    "A process with LOOM_BACKGROUND_WORKERS=on takes no lease, so this check cannot see it."
)
_START_WORKERS = "Start the workers container (or a replica with LOOM_BACKGROUND_WORKERS=auto)."
_WHY_NO_LEASE = (
    "`/v1/health?include=workers` shows in `workers_leader.reason` why an auto process does "
    "not take the lease."
)


def _lease_absent(settings: Any, holder_live: bool | None) -> Problem | None:
    """This process holds no workers lease: nothing when some process holds a
    live one, a warning when none does, a note when the last instance beat has
    not read the lease lately."""
    if holder_live:
        return None
    outside = settings.auto_outside_deployment()
    off = settings.background_workers == "off"
    if holder_live is False:
        if outside:
            msg = (
                "No process holds a live workers lease, and LOOM_BACKGROUND_WORKERS=auto runs "
                f"none outside the deployment (LOOM_DEPLOYMENT unset). {_ON_NOT_COUNTED}"
            )
            fix = (
                f"{_RUN_HERE} On a shared one, check the deployment's workers process; do not "
                "run them from this one."
            )
        else:
            msg = (
                "No process holds a live workers lease, so no auto process runs the background "
                f"workers: extraction and consolidation wait. {_ON_NOT_COUNTED}"
            )
            fix = f"{_START_WORKERS} {_WHY_NO_LEASE}" if off else _WHY_NO_LEASE
        return Problem("workers_lease_absent", "warn", msg, fix, source="workers")
    if outside:
        msg = (
            "This process runs no background workers: LOOM_BACKGROUND_WORKERS=auto runs "
            "none outside the deployment (LOOM_DEPLOYMENT unset)."
        )
        fix = _RUN_HERE
    elif off:
        msg = (
            "This process runs no background workers (LOOM_BACKGROUND_WORKERS=off): "
            "extraction and consolidation depend on a workers container holding the lease."
        )
        fix = _START_WORKERS
    else:
        msg = (
            "This process does not hold the workers lease (LOOM_BACKGROUND_WORKERS=auto): "
            "another process runs the workers, or none does yet."
        )
        fix = (
            "Keep LOOM_BACKGROUND_WORKERS=auto on every replica; one of them holds the lease "
            "and runs the workers."
        )
    return Problem("workers_lease_absent", "info", msg, fix, source="workers")


def _otel_problems(settings: Any, state: HealthState) -> list[Problem]:
    """An OTel metrics table without a `mapValues(Attributes)`
    bloom filter turns every erasure's ClickStack pre-count into a full scan
    (GiBs per saga). ClickStack owns the tables, so the fix is
    the operator's DDL, named here and in `loom doctor`."""
    db = str(settings.clickstack_database)
    missing = state.otel_metrics_unindexed
    if not db or not missing:
        return []
    return [
        Problem(
            "otel_erasure_index",
            "warn",
            f"{db}.{', '.join(missing)} carry no mapValues(Attributes) bloom filter: every "
            "erasure full-scans them to find its rows (hundreds of millions of rows / GiBs "
            "per table on a large histogram).",
            "Once per table: ALTER TABLE <db>.<table> ADD INDEX IF NOT EXISTS idx_attr_value "
            "mapValues(Attributes) TYPE bloom_filter(0.01) GRANULARITY 1, then MATERIALIZE "
            "INDEX idx_attr_value (re-issue if system.data_skipping_indices reads 0 bytes) — "
            '"ClickStack erasure index" in docs/operations/maintenance.md.',
            source="erasure",
        )
    ]


# A run's record of the namespaces it read, on two ClickHouse replicas: its waited insert
# needs both, so one replica down refuses the reads of every bot that can write, and every
# run.begin whose run is recorded, a person's too, since its begin row is that insert.
RUN_READS_TWO_REPLICAS: Final = (
    "two ClickHouse replicas: while one is down, reads of bots that can write are refused, "
    "and so is run.begin for persons and those bots (run_label_unavailable). Configure the "
    "Postgres authority, or add a third replica in a third zone."
)


def _run_reads_problems(state: HealthState) -> list[Problem]:
    """loom.run_reads on two replicas, where a majority quorum is both."""
    if state.run_reads_shape != "two_replicas":
        return []
    return [
        Problem(
            "run_reads_durability",
            "warn",
            RUN_READS_TWO_REPLICAS,
            "LOOM_PG_DSN (the Postgres authority) or a third ClickHouse replica",
            source="runtime",
        )
    ]


def _drift_problems(settings: Any, state: HealthState) -> list[Problem]:
    """A process whose token keys or MUST_MATCH settings differ from the
    deployment's: it is not ready, so the load balancer sends it nothing."""
    if not state.config_drift:
        return []
    # An embedding-only save also takes precedence over what the CLI publishes.
    if state.refused_configuration or settings.dashboard_embedding():
        single = (
            "On one server, restore the published environment and recreate the container. "
            "Change the saved model in Settings → Models & keys. If the gateway refused "
            "the setup, replace it with one the gateway accepts or reset it to the environment. "
        )
    # Use the write path's width when several labels share a code table.
    elif any(
        not code_tables.vector_dim_for_table(
            column.rsplit(".", 1)[0], raw=settings.code_vector_tables
        )
        for column in state.width_mismatches
    ):
        single = (
            "On one server, restore the published environment and recreate the container. "
            "Choose a model that supports the stored width. Settings → Models & keys can "
            "rebuild at a different width only with existing vectors on local MergeTree tables. "
        )
    else:
        single = (
            "On one server, publish only an intentional embedding change. Use a distinct "
            "model ID for a different embedding space. Inside the recreated loom container, "
            "run `loom deployment publish --yes`, then `loom reembed` for stored memories. "
            "For unexpected differences, restore the published environment including "
            "LOOM_JWT_SECRET and recreate the container. "
        )
    return [
        Problem(
            "config_drift",
            "error",
            "This process's configuration differs from the deployment's published one: "
            + "; ".join(state.config_drift),
            single + "For multiple replicas, restore the same environment on every replica "
            "or stop them all before publishing a change (docs/operations/replicas.md).",
            source="runtime",
        )
    ]


# macOS's repository-job sandbox is Seatbelt, part of the system (code/app/index/sandbox.py).
_SEATBELT_HOST = sys.platform == "darwin"


def _layout_problems(state: HealthState) -> list[Problem]:
    """A host layout the sandbox refuses: jobs fail only where they would run
    sandboxed. Before the first job probes, macOS or bwrap on PATH stands in for the
    probe (no process is spawned from a health check)."""
    if not state.repo_sandbox_refusal:
        return []
    sandboxed = state.repo_sandbox is True or (
        state.repo_sandbox is None and (_SEATBELT_HOST or shutil.which("bwrap") is not None)
    )
    fix = (
        "Move the data paths (LOOM_CODE_REPOS_ROOT, "
        "LOOM_CODE_SCIP_CHECKOUT_DIR, LOOM_ENV_FILE) out of the Python install and "
        "system directories."
    )
    why = (
        "The server's Python or a system path lies in Loom's data, and no sandbox mount "
        "could hide it."
    )
    if sandboxed:
        message = f"Repository jobs fail: {state.repo_sandbox_refusal}. {why}"
        return [Problem("repo_sandbox_layout_refused", "error", message, fix, source="runtime")]
    message = f"Sandboxed repository jobs would be refused: {state.repo_sandbox_refusal}. {why}"
    return [Problem("repo_sandbox_layout_refused", "warn", message, fix, source="runtime")]


_SANDBOX_FIX = (
    "Address the 'sandbox probe failed' warning in the server log (printed at the top of "
    "`loom doctor`). In a container on a host with AppArmor 4.0 or later, load the "
    "loom-repo-sandbox profile and give the container the security_opt and pids_limit "
    "the docs list."
)
_SANDBOX_DOCS = "'Repository-job sandbox' in docs/operations/code-index-operations.md"
# The switch of each compiler-tier worker (`workers.registry`). Theirs are the background
# repository jobs that are not git: the checkout move, dependency installs, module
# downloads, builds. `loom code scip-full`, run by hand, is a command, not one of them.
COMPILER_TIER_SWITCHES = (
    "code_scip_delta_enabled",
    "code_scip_ts_delta_enabled",
    "code_scip_py_delta_enabled",
    "code_scip_go_delta_enabled",
    "code_scip_jvm_delta_enabled",
    "code_scip_full_enabled",
)


def _sandbox_problems(settings: Any, state: HealthState) -> list[Problem]:
    """Repository jobs run without the sandbox: an operator's repositories still
    get their build-based tiers, which execute the repository's code on this
    host; self-registered ones get none, are not fetched over the network, and
    adding one is refused. LOOM_CODE_SELF_SERVICE_GIT_UNSANDBOXED lifts the last
    two, and the warning stays: their git jobs then reach the remote with
    nothing vetting its address. Where those git jobs connect only to the
    operator's proxy (LOOM_CODE_GIT_PROXY_URL) and no compiler-tier worker is
    switched on, git is the only repository job a background worker runs and
    nothing reaches a remote directly: the report is `info`, and it names the
    build `loom code scip-full` still runs by hand. With no repository this
    deployment indexes no job is owed, and nothing is reported until this process
    probes (it refused a `code.repo.add`), unless the deployment requires the
    sandbox."""
    if not settings.code_ingest_enabled:
        return []
    unprobed = state.code_repos == 0 and state.repo_sandbox is None
    if unprobed and not settings.code_sandbox_required:
        return []
    problems = _layout_problems(state)
    if state.repo_sandbox is not False:
        return problems
    if settings.code_sandbox_required:
        return [
            *problems,
            Problem(
                "repo_jobs_unsandboxed",
                "error",
                "Repository jobs (clone, fetch, dependency installs, compiler tiers) are "
                "refused: LOOM_CODE_SANDBOX_REQUIRED is set and the sandbox cannot run here.",
                f"{_SANDBOX_FIX} Or, for repositories you trust to run unsandboxed, unset "
                "LOOM_CODE_SANDBOX_REQUIRED and list them in LOOM_CODE_REPOS_JSON — "
                f"{_SANDBOX_DOCS}.",
                source="runtime",
            ),
        ]
    if (
        settings.code_self_service_git_unsandboxed
        and settings.code_git_proxy_url
        and not any(getattr(settings, switch) for switch in COMPILER_TIER_SWITCHES)
    ):
        return [
            *problems,
            Problem(
                "repo_jobs_unsandboxed",
                "info",
                "Repository jobs run without the sandbox, as this deployment is set up: no "
                "compiler-tier worker is switched on, so no background job installs "
                "dependencies, downloads modules or builds on this host, and clone and fetch "
                "run as plain processes that connect only to the proxy in "
                "LOOM_CODE_GIT_PROXY_URL. `loom code scip-full`, run by hand, still runs an "
                "operator repository's build on this host without the sandbox.",
                "Keep the compiler-tier workers off on this host: switching one on "
                "(LOOM_CODE_SCIP_FULL_ENABLED or a LOOM_CODE_SCIP_*DELTA_ENABLED) runs its jobs "
                f"here without the sandbox and makes this a warning — {_SANDBOX_DOCS}.",
                source="runtime",
            ),
        ]
    self_registered = (
        "self-registered repositories get no build tier, those with a network remote are "
        "not cloned or fetched, and adding one from the page is refused."
    )
    if settings.code_self_service_git_unsandboxed:
        self_registered = (
            "self-registered repositories get no build tier, and those with a network "
            "remote no compiler tier at all: LOOM_CODE_SELF_SERVICE_GIT_UNSANDBOXED lets "
            "platform admins add them and runs their clone and fetch as plain processes, "
            "which reach the remote with no egress proxy vetting its address."
        )
    return [
        *problems,
        Problem(
            "repo_jobs_unsandboxed",
            "warn",
            "Repository jobs (clone, fetch, dependency installs, compiler tiers) run "
            "unsandboxed: operator repositories' build tiers execute repository code on "
            f"this host; {self_registered}",
            f"{_SANDBOX_FIX} Where the sandbox cannot run, list the repositories you trust "
            f"in LOOM_CODE_REPOS_JSON — {_SANDBOX_DOCS}.",
            source="runtime",
        ),
    ]


def _ingest_trigger_problems(settings: Any, state: HealthState) -> list[Problem]:
    """Repositories are configured and nothing indexes them (`ingest_trigger`), so
    their index never follows a push. A count only: `/v1/health` answers anyone, and
    `code.repos` names each entry to whoever may read it."""
    count = state.code_repos_untriggered or 0
    if settings.code_ingest_enabled or not count:
        return []
    noun, them = ("repository is", "it") if count == 1 else ("repositories are", "them")
    return [
        Problem(
            "code_repos_untriggered",
            "error",
            f"{count} configured {noun} not indexed after a push: LOOM_CODE_INGEST_ENABLED "
            f"is false, no ingest pass ran in the last day and code.refresh was never "
            f"called for {them}.",
            "Set LOOM_CODE_INGEST_ENABLED=true (its default) so the code_ingest worker "
            "polls every configured repository, or call code.refresh from the CI job that "
            "runs after each push — 'Pushing freshness from CI' in "
            "docs/features/code-index/freshness.md.",
            source="workers",
        )
    ]


def _git_proxy_problems(settings: Any, state: HealthState) -> list[Problem]:
    """LOOM_CODE_GIT_PROXY_URL on a host that runs repository jobs in the sandbox: the
    sandbox's network does not go through that proxy, so every network git job is
    refused (`server.code.app.index.git_proxy`). Unknown before the probe."""
    if not (settings.code_intel_enabled and settings.code_git_proxy_url):
        return []
    if state.repo_sandbox is not True:
        return []
    return [
        Problem(
            "repo_git_proxy_sandboxed",
            "error",
            "The code index's network git (clone, fetch, ls-remote, submodule update) is "
            "refused: LOOM_CODE_GIT_PROXY_URL is set and this host runs repository jobs in "
            "the sandbox, whose network does not go through that proxy.",
            "The two are not used together: unset LOOM_CODE_GIT_PROXY_URL, or run this host "
            "without the repository-job sandbox (its container profile and "
            "LOOM_CODE_SANDBOX_REQUIRED) — 'Git through a forward proxy' in "
            "docs/operations/code-index-operations.md.",
            source="runtime",
        )
    ]


def _clickhouse_problems(state: HealthState) -> list[Problem]:
    """The failed ping a 503 reports, so a degraded `status` never lists only the
    warnings it does not cause. ClickHouse may be up and busy: the ping is refused
    OVERLOADED or BACKEND_TIMEOUT like any statement. ClickHouse's query limit (202)
    reaches it as a DatabaseError: the client leaves 202 unmapped, since a user's own
    limit answers it too (`insights.query` reads the analyst's as a rate limit)."""
    if state.ch_ok is not False:
        return []
    kind = f" ({state.ch_error})" if state.ch_error else ""
    return [
        Problem(
            "clickhouse_unreachable",
            "error",
            f"ClickHouse did not answer this server's ping{kind}: reads and writes that "
            "need it fail until it does.",
            "Check that ClickHouse at LOOM_CH_HOST and LOOM_CH_PORT is running and accepts "
            "LOOM_CH_USER. OVERLOADED or BACKEND_TIMEOUT usually means it is up and busy: "
            "every pooled connection of this process is taken (LOOM_CH_POOL_MAXSIZE), or "
            "ClickHouse is slow or short of memory; BACKEND_TIMEOUT is also what a "
            "ClickHouse that accepts no connection within LOOM_READINESS_CHECK_TIMEOUT_S "
            "shows (a paused service, a network that drops packets); a DatabaseError whose "
            "log line has code 202 means ClickHouse is at one of its concurrent-query "
            "limits, and ClickHouse's line names which ('Requests fail with "
            "BACKEND_TIMEOUT or OVERLOADED' in docs/operations/troubleshooting.md). This "
            "server's log names the error.",
            source="runtime",
        )
    ]


def _reader_user_problems(settings: Any, state: HealthState) -> list[Problem]:
    """The caller-shaped reads (code.grep, code.search with a pattern or globs,
    memory.aggregate, memory.record.query, run.reliance, run.revision_runs,
    run.compare_revisions) run as the reader user, so they all fail while ClickHouse
    refuses it."""
    if state.ch_reader_ok is not False:
        return []
    user = settings.ch_reader_user
    fix = (
        f"Run `loom ch-setup`, which creates {user} or says why it cannot (on the bundled "
        "server it comes from deploy/clickhouse-config/nlp_user_settings.xml), or set "
        "LOOM_CH_READER_USER empty."
    )
    if error_code(state.ch_reader_error) == _SETTING_CONSTRAINT_VIOLATION:
        fix = (
            f"A LOOM_CH_CALLER_SHAPED_* ceiling is outside the {user} profile's bounds "
            f"(ClickHouse: {_constraint_message(state.ch_reader_error)}). Bring it within "
            "them, or run `loom ch-setup` to rebuild the profile from the current values (on "
            "the bundled server, change the bounds in nlp_user_settings.xml)."
        )
    return [
        Problem(
            "ch_reader_user_failing",
            "error",
            f"A read as LOOM_CH_READER_USER={user} failed (the boot probe, or `loom doctor`): "
            "code.grep, code.search with a pattern or globs, memory.aggregate, "
            "memory.record.query, run.reliance, run.revision_runs and run.compare_revisions "
            "fail while it does.",
            fix,
            source="runtime",
        )
    ]


def _assistant_problems(settings: Any, state: HealthState) -> list[Problem]:
    """A configured native assistant that cannot answer remains visible."""
    del settings
    if state.assistant_ok is not False:
        return []
    return [
        Problem(
            "assistant_service_failing",
            "warn",
            f"The assistant is unavailable: {state.assistant_error}",
            "Check what the reason names: LOOM_ASSISTANT_PROVIDER and LOOM_ASSISTANT_MODEL "
            "(provider_required, model_required); the model's price, or "
            "LOOM_ASSISTANT_PRICE_MODEL for a route alias (model_price_unknown); a "
            "LOOM_ASSISTANT_ANSWER_CEILING_USD above zero (budget_required); the provider's "
            "credentials, and for Bedrock LOOM_BEDROCK_REGION and botocore "
            "(provider_key_missing, bedrock_configuration_missing); "
            "LOOM_ASSISTANT_REASONING_EFFORT, which only the anthropic and openai providers "
            "take: unset it for any other (effort_unsupported). Bedrock and Vertex are "
            "refused while LOOM_INFERENCE_GATEWAY_REQUIRED, LOOM_INFERENCE_TOKEN_URL or "
            "LOOM_INFERENCE_WORKLOAD_TOKEN_MODE=bearer routes model calls through the gateway "
            "(bedrock_requires_direct_route, vertex_requires_direct_route): to use Bedrock or "
            "Vertex directly, unset those three settings (and LOOM_INFERENCE_TOKEN_AUDIENCE "
            "with the token URL), which cover every model call, not only the assistant's; or "
            "set LOOM_ASSISTANT_PROVIDER to anthropic or openai, or to local with "
            "LOOM_LOCAL_LLM_BASE_URL at a host LOOM_INFERENCE_GATEWAY_HOSTS lists "
            "(local_requires_gateway_host while it is not) and a price for that billed route "
            "(LOOM_ASSISTANT_PRICE_MODEL), to answer through the gateway. "
            "With auth off, revocation_list_unready clears once this process next reads "
            f"loom.revoked_tokens from {'Postgres' if pg.enabled() else 'ClickHouse'}, and "
            "signing_keyring_unready once it reads "
            f"loom.signing_keys{' from Postgres' if pg.enabled() else ''}. No database "
            "deletion or service restart is needed to inspect configuration.",
            source="runtime",
        )
    ]


def _analysis_problems(settings: Any, state: HealthState) -> list[Problem]:
    """insights.query runs as the analyst user. A finding (the user missing or
    wider than the allowlist) answers ANALYSIS_UNAVAILABLE; a probe that has had
    no answer from ClickHouse for a while answers OVERLOADED, and its fix is
    ClickHouse's reachability and load, not access. A user that serves statements but
    reads no document set is a warning of its own."""
    del settings
    if state.analysis_ok is True and state.analysis_doc_set_form == "none":
        # Statements without sets keep serving: a warning of its own, not a failing user.
        return [
            Problem(
                "analysis_doc_sets_unavailable",
                "warn",
                "insights.query doc_sets are unavailable: the analyst user can read neither "
                "an external table nor a parameter list",
                "Let the ClickHouse that runs the analyst user's statements accept external "
                "data or query parameters (docs/reference/sql-surface.md#document-sets); the "
                "next probe clears this.",
                source="runtime",
            )
        ]
    if state.analysis_ok is True or not state.analysis_error:
        return []
    if state.analysis_ok is None:
        return [
            Problem(
                "analysis_user_failing",
                "warn",
                f"insights.query is unavailable: {state.analysis_error}",
                "ClickHouse has not answered the analysis probe: check that it is reachable "
                "and not overloaded (the analyst user's concurrency cap included); the next "
                "probe that gets an answer clears it.",
                source="runtime",
            )
        ]
    return [
        Problem(
            "analysis_user_failing",
            "warn",
            f"insights.query is unavailable: {state.analysis_error}",
            state.analysis_fix
            or "Act on the cause above; the server log names what it refers to. Where "
            "it names a write the analyst user needs, give LOOM_CH_USER access management (the "
            "bundled ClickHouse's loom user has it), which the next probe uses, or run "
            "`loom ch-setup --apply-analyst-sql` in a server's environment with LOOM_CH_USER and "
            "LOOM_CH_PASSWORD set to a user with access management.",
            source="runtime",
        )
    ]


def _oauth_claim_problems(settings: Any, state: HealthState) -> list[Problem]:
    """A full claims table turns new sign-ins away until the sweep frees keys; under the
    Postgres authority, device starts past their bound are turned away instead. Nothing
    to say where sign-in is not mounted (auth off, no MCP connect)."""
    if not (settings.auth_actually_required() or settings.oauth_enabled):
        return []
    if not state.oauth_signin_state_full:
        return []
    if pg.enabled():
        return [
            Problem(
                "oauth_signin_state_full",
                "warn",
                "device sign-ins reached LOOM_OAUTH_DEVICE_STARTS_PER_WINDOW (seen by this "
                "process within 15 minutes), so new ones answer 429 until older starts leave "
                "the window; codes, sessions and browser sign-ins are not refused.",
                "Rate-limit /oauth/device_authorization by network at the proxy, or raise "
                "LOOM_OAUTH_DEVICE_STARTS_PER_WINDOW when the traffic is real.",
                source="runtime",
            )
        ]
    return [
        Problem(
            "oauth_signin_state_full",
            "warn",
            "loom.oauth_signin_state reached its key limit (seen by this process), so new "
            "codes, device sign-ins and sessions answer 503 until keys expire; they are "
            "swept every five minutes.",
            "Rate-limit /oauth/device_authorization, /oauth/device and /oauth/callback by "
            "network at the proxy; the server log names an address it refused each minute.",
            source="runtime",
        )
    ]


def _auth_attempt_problems(state: HealthState) -> list[Problem]:
    """Under the Postgres authority, attempts from keys with no attempt in their window
    are bounded per kind; past the bound such attempts answer 429."""
    if not state.auth_attempts_full:
        return []
    kinds = ", ".join(state.auth_attempts_full)
    return [
        Problem(
            "auth_attempts_full",
            "warn",
            f"attempts from keys with no attempt in their window (an address, identifier or "
            f"workload trust) reached their bound for {kinds} (seen by this process within "
            "15 minutes), so every such attempt answers 429 until older ones leave the "
            "window, even from a person who has signed in before; only keys that made an "
            "attempt within the window are let in.",
            "Rate-limit the sign-in, sign-up, token and client registration routes by "
            "network at the proxy, or raise LOOM_AUTH_ATTEMPTS_NEW_KEYS_PER_WINDOW (for "
            "oauth.register.all, the client registrations, "
            "LOOM_OAUTH_REGISTRATIONS_PER_WINDOW) when the traffic is real.",
            source="runtime",
        )
    ]


def _participant_problems(state: HealthState) -> list[Problem]:
    """A provider reconfiguration waits on every participant it cannot count as stopped."""
    if not state.stale_participants:
        return []
    ids = ", ".join(
        f"{p.get('participant_id')} ({p.get('reason')})" for p in state.stale_participants
    )
    return [
        Problem(
            "provider_participants_stale",
            "warn",
            f"A provider reconfiguration would wait on these participants: {ids}. "
            "`heartbeat_expired` ones stopped heartbeating (they may be paused), "
            "and `queries_running` ones did so with a query still running.",
            "Run `loom participant retire --participant <id>` from the participant's "
            "recorded host name, kernel boot and PID namespace, such as the container that "
            "still runs; once that container was removed or replaced, run it as root from "
            "the host's PID namespace (the Compose override in docs/operations/replicas.md) "
            "before the host reboots. After a reboot the command cannot verify the process "
            "and the participant still blocks reconfiguration "
            "('Where a stopped participant can be retired' in "
            "docs/architecture/provider-reconfiguration.md). Expiry or a deleted pod object "
            "does not prove death.",
            source="runtime",
        )
    ]


def _constraint_message(error: str) -> str:
    """`Setting max_execution_time shouldn't be greater than 30` out of the error text."""
    m = re.search(r"Setting \w+ [^.(]*", error)
    return m.group(0).strip() if m else "a setting constraint"


# How many failing tiers the `code_tier_failing` message names before it counts the rest.
_TIER_FAILURES_NAMED = 5


def _code_tier_problems(st: HealthState) -> list[Problem]:
    """One `code_tier_failing` problem for all the code-index tiers that keep failing:
    each tier with its reason, failed passes, since when and how far behind, and the
    fix of each kind. `/v1/health` answers anyone and an entry may be restricted, so
    an entry is named (repository@branch, org and namespace, and the error line that
    says why) only as `code_tier_names` allows; `code.repos` and the repository page
    name them to whoever may read them. Its severity is the worst row's."""
    rows = st.code_tier_failures or ()
    if not rows:
        return []

    def named(r: Mapping[str, Any]) -> str:
        lag, passes = int(r["lag_commits"]), int(r["failed_passes"])
        # the count the entry's last published status made: a lower bound
        behind = f", at least {lag} commit{'' if lag == 1 else 's'} behind" if lag > 0 else ""
        line = (
            f"{r['tier']}: {r['reason']}, {passes} failed pass{'' if passes == 1 else 'es'} "
            f"since {r['since']}{behind}"
        )
        if st.code_tier_names == "none":
            return line
        if r["restricted"] and st.code_tier_names != "all":
            return f"a restricted entry's {line}"
        entry = f"{r['repo']}@{r['branch']} ({r['org']}/{r['namespace']})"
        error = f' — "{r["error"]}"' if r["error"] else ""
        return f"{entry} {line}{error}"

    if st.code_tier_names != "none":
        # within a severity, the named lines by entry; in a platform admin's view the
        # restricted lines after them, in the anonymous answer's order
        def by_entry(r: Mapping[str, Any]) -> tuple[Any, ...]:
            hidden = bool(r["restricted"]) and st.code_tier_names != "all"
            return (
                r["severity"] != "error",
                hidden,
                "" if hidden else r["org"],
                "" if hidden else r["namespace"],
            )

        rows = tuple(sorted(rows, key=by_entry))
    shown = [named(r) for r in rows[:_TIER_FAILURES_NAMED]]
    more = len(rows) - len(shown)
    tail = f" and {more} more" if more > 0 else ""
    noun, it = ("tier is", "it answers") if len(rows) == 1 else ("tiers are", "they answer")
    fixes = list(dict.fromkeys(str(r["fix"]) for r in rows))
    return [
        Problem(
            "code_tier_failing",
            "error" if any(r["severity"] == "error" for r in rows) else "warn",
            f"{len(rows)} code-index {noun} failing, so what {it} trails the "
            f"branch: {'; '.join(shown)}{tail}."
            + (
                ""
                if st.code_tier_names == "all" and not more
                else " code.repos and the repository page name each entry."
            ),
            " ".join(fixes),
            source="workers",
        )
    ]


def _memory_link_problems(st: HealthState) -> list[Problem]:
    """One `memory_links_behind` warning for the repositories whose memory links trail
    their indexed head: a count, since `/v1/health` answers anyone."""
    count = st.memory_links_behind
    if not count:
        return []
    noun = "repository" if count == 1 else "repositories"
    return [
        Problem(
            "memory_links_behind",
            "warn",
            f"The memory links of {count} {noun} have trailed the indexed code for longer "
            "than a link pass may take: a memory linked there reads `fresh`, `changed` or "
            "`missing` as of an older commit.",
            "Read the memory_code_links worker's last passes in /v1/admin/workers.status: "
            "a failed leg names the repository, `skipped` names one whose git mirror is "
            "not on the worker's host and why, and a pass cut at its deadline needs a "
            "longer LOOM_MEMORY_CODE_LINKS_MAX_PASS_SECONDS.",
            source="workers",
        )
    ]


def _code_audience_problems(st: HealthState) -> list[Problem]:
    """One `code_audience_config_unversioned` warning when an operator entry's audience
    grants changed without a new configuration generation: only the narrowing applies.
    A count, since `/v1/health` answers anyone."""
    count = st.code_audience_drift
    if not count:
        return []
    noun = "repository" if count == 1 else "repositories"
    return [
        Problem(
            "code_audience_config_unversioned",
            "warn",
            f"configuration changed without a new generation: the audience grants of {count} "
            f"{noun} differ from the stored ones at the same generation, and only what both "
            "allow is served.",
            "raise configGeneration (Helm) or LOOM_CONFIG_GENERATION, then roll out",
            source="runtime",
        )
    ]


def _document_anchor_problems(st: HealthState) -> list[Problem]:
    """One `document_anchors_behind` warning for the repositories whose document anchors
    trail their indexed head: a count, since `/v1/health` answers anyone."""
    count = st.document_anchors_behind
    if not count:
        return []
    noun = "repository" if count == 1 else "repositories"
    return [
        Problem(
            "document_anchors_behind",
            "warn",
            f"The document anchors of {count} {noun} have trailed the indexed code for longer "
            "than an anchor pass may take: sections there may be stale and not yet marked.",
            "Read the code_doc_anchors worker's last passes in /v1/admin/workers.status: a "
            "failed repository names its error, `skipped` names one whose git mirror is not "
            "on the worker's host, and `gate: documents` one whose repository documents are "
            "not written yet. When repositories trail with none of these, raise "
            "LOOM_CODE_DOC_ANCHORS_FOLLOW_CONCURRENCY; if they still trail, the deployment "
            "follows more repositories than its one worker process can parse.",
            source="workers",
        )
    ]


def _hidden_text_problems(st: HealthState) -> list[Problem]:
    """One `extractor_hidden_text_missing` warning naming the extractor routes (by
    setting, never URL) whose service extracts a checked format without detecting hidden
    text."""
    routes = st.extractor_hidden_text_missing
    if not routes:
        return []
    return [
        Problem(
            "extractor_hidden_text_missing",
            "warn",
            f"The configured extractor does not detect hidden text: {', '.join(routes)}. "
            "Documents it extracts count as not checked, and text hidden in them reaches "
            "agents.",
            "Deploy an extractor that declares hidden_text in GET /v1/capabilities (the "
            "reference extractor does), then run `loom docs recheck-hidden --org <org> --apply` to "
            "check the documents it extracted.",
            source="settings",
        )
    ]


def _rerank_problems(settings: Any) -> list[Problem]:
    """A rerank token or options entry, or a rerank default, that names no endpoint of the
    URL map in force, from the environment beside a map an override changed, each with its
    effect. Names only, never a token or URL. Read from the fields, so any object holding
    the settings' values is checked."""
    from server.settings.catalog import rerank_unmatched

    unmatched = rerank_unmatched(settings)
    if not unmatched:
        return []
    return [
        Problem(
            "rerank_endpoint_unmatched",
            "warn",
            "; ".join(unmatched) + ".",
            "Add the endpoint to LOOM_RERANK_ENDPOINTS_JSON (`loom settings set "
            "rerank_endpoints_json`), or remove the entry.",
        )
    ]


def _model_endpoint_problems(settings: Any, st: HealthState) -> list[Problem]:
    """One `model_endpoint_insecure` problem per host that is not loopback and that a
    model endpoint setting names over plain HTTP, or that this process called over plain
    HTTP or with no key in the last hour: `warn` while restricted content is held from it,
    `info` once model_endpoint_insecure_allowed lists it. An endpoint is named by its
    setting, never its URL, which can carry a credential; its host and the reason it is
    allowed only as `endpoint_names` allows (`endpoint_posture.insecure_hosts`, the rule a
    job's batch splits by)."""
    from server.llm.endpoint_posture import insecure_hosts
    from server.settings.catalog import parse_insecure_allowed, url_host

    endpoints = settings.model_endpoints()
    labels: dict[str, list[str]] = {}
    for label, url in endpoints:
        labels.setdefault(url_host(url), []).append(label)
    # host -> (how it is sent, the surface that saw it)
    found = insecure_hosts(endpoints, st.model_endpoints_seen)
    allowed = parse_insecure_allowed(settings.model_endpoint_insecure_allowed)
    hosts = st.endpoint_names == "hosts"
    out: list[Problem] = []
    for host, (seen, source) in sorted(found.items()):
        named = " and ".join(f"`{n}`" for n in labels.get(host, ())) or "A model endpoint"
        named += f" ({host})" if hosts else ""
        how = "is plain HTTP" if seen == "plain_http" else "was called with no key"
        reason = allowed.get(host)
        if reason is not None:
            severity: Severity = "info"
            why = f": {reason}" if hosts else " with a reason"
            message = f"{named} {how}; restricted content may go to it, allowed{why}."
            fix = (
                "Serve it over https with a key, then remove its host from "
                "model_endpoint_insecure_allowed."
            )
        else:
            severity = "warn"
            message = f"{named} {how}; restricted content is held from it."
            entry = json.dumps({host if hosts else "<host>": "<reason>"})
            fix = (
                "Serve it over https with a key, or allow its host with a reason beside the "
                f"hosts already allowed: `loom settings set model_endpoint_insecure_allowed "
                f"'{entry}'`."
            )
        out.append(Problem("model_endpoint_insecure", severity, message, fix, source=source))
    # Unnamed hosts read alike to a caller who may not see them: list each wording once.
    return list(dict.fromkeys(out))


# How many repositories and forge hosts the doctor's `out_of_date_checks_*` problem names,
# and how many event types the `audit_writes_dropped` problem names.
_OUT_OF_DATE_NAMED = 5


def _first_few(items: tuple[str, ...]) -> str:
    """Up to `_OUT_OF_DATE_NAMED` items joined with commas, then `, …` for the rest."""
    more = ", …" if len(items) > _OUT_OF_DATE_NAMED else ""
    return ", ".join(items[:_OUT_OF_DATE_NAMED]) + more


def _out_of_date_problems(st: HealthState) -> list[Problem]:
    """One `out_of_date_checks_<cause>` problem per row of the coverage gaps. Every one is
    `info`: a coverage switch left off is a configuration choice, and `warn` would put a
    banner on every signed-in user's dashboard. `/v1/health` answers anyone, so only the
    doctor (`out_of_date_names`) names the repositories and forge hosts; elsewhere
    `{host}` reads `their`, after the count it refers to. The doctor grades `info` as
    PASS, so its message starts `(optional) `, which keeps a line that starts
    `unavailable:` from reading as working."""
    named = st.out_of_date_names
    problems = []
    for row in st.out_of_date_gaps or ():
        names, hosts = tuple(row["names"]), tuple(row["hosts"])
        reason = str(row["reason"]).replace(
            "{host}", _first_few(hosts) if named and hosts else "their"
        )
        if names:
            noun = "repository" if len(names) == 1 else "repositories"
            message = (
                f"{row['word']}: out-of-date checks — {len(names)} {noun} whose memories "
                f"name a PR or issue: {reason}"
            )
        else:  # the link worker is off: no repository is read
            message = f"{row['word']}: out-of-date checks — {reason}, so no memory is checked"
        if named:
            message = f"(optional) {message}" + (f" ({_first_few(names)})" if names else "")
        if row["setting"]:
            fix = f"set {row['setting']}" if named else f"the Loom operator sets {row['setting']}"
        else:
            fix = str(row["action"])
        problems.append(
            Problem(f"out_of_date_checks_{row['cause']}", "info", message, fix, source="workers")
        )
    return problems


def _audit_problems(st: HealthState) -> list[Problem]:
    """One `audit_writes_dropped` warning while this process counts an audit row it could
    not write (`audit.stats`): the total and the event types with the most rows, which the
    server names itself, and no tenant, since `/v1/health` answers anyone. A `warn`: every
    caller was answered, and an `error` would fail every health gate over a past loss."""
    dropped = st.audit_dropped or {}
    total = sum(dropped.values())
    if not total:
        return []
    by_rows = sorted(dropped.items(), key=lambda item: (-item[1], item[0]))
    types = _first_few(tuple(f"{event_type} {rows}" for event_type, rows in by_rows))
    noun = "audit row" if total == 1 else "audit rows"
    return [
        Problem(
            "audit_writes_dropped",
            "warn",
            f"This process could not write {total} {noun} since it started ({types}): each "
            "row may be missing from the audit log. Under the ClickHouse authority a memory "
            "write that failed with 503 (memory.set.audit) stored its memory and is counted "
            "under memory.set; every other operation succeeded.",
            "Read this process's log for the `audit.emit` failure lines, which name the "
            "event type and the error, and for the `memory.set: audit receipt was not "
            "acknowledged` lines of the memory writes that failed with 503. Read "
            "ClickHouse's system.asynchronous_insert_log for rows that failed after "
            "ClickHouse queued them, which this count leaves out. The count returns to 0 "
            "when the process restarts.",
            source="runtime",
        )
    ]


def _trace_problems(st: HealthState) -> list[Problem]:
    """One `trace_orphans` warning while this process exported trace roots, in the last
    hour, that no entry point or registered origin opened. A `warn`: every request was
    served. `/v1/health` answers anyone, so it names a count, never a span or a tenant."""
    n = st.trace_orphans or 0
    if n <= 0:
        return []
    noun = "trace root" if n == 1 else "trace roots"
    return [
        Problem(
            "trace_orphans",
            "warn",
            f"This process exported {n} {noun} in the last hour that no request, worker "
            "pass or registered origin opened: their spans show apart from the work that "
            "caused them.",
            "Find them in the trace store your exporter writes to (otel_exporter: the "
            "ClickHouse otel_traces table or the OTLP endpoint), by the span attribute "
            "`loom.trace.orphan` = true; the span name and instrumentation scope name the "
            "code that opened them, which needs a root or to run untraced. The count is "
            "this process's; LoomTraceOrphans fires on it above the chart's "
            "traceOrphansThreshold and clears an hour after the last one.",
            source="runtime",
        )
    ]


# Hosts the `egress_refused` message names at most; the rest are counted.
_EGRESS_NAMED = 5
# What a ledger row's mode says happened to the call.
_EGRESS_DONE = {"enforce": "refused", "report": "reported"}


def _egress_problems(settings: Any, st: HealthState) -> list[Problem]:
    """`egress_refused` while the last hour holds a call to an unlisted host: `warn` when a
    call was refused, `info` when every one was only reported. `/v1/health` answers anyone,
    so only a platform admin's answer and the doctor name the hosts and components. Either
    counts distinct hosts, as "at least" once the read is full (`REFUSALS_READ`).
    `egress_pending` while enforce waits for a live process that runs no check or, with
    `outbound_hosts_implicit` false, one that runs none or still lists the endpoint
    settings' hosts (one fleet read answers for both, so the message names both): a
    value set in a process's startup settings, which the save-time fleet gate cannot see,
    or an older process started after the save, such as one rolled back.
    `egress_mode_ignored` while this process leaves a stored outbound_hosts_mode out and
    runs the mode it started with; only the answers that name hosts carry the rule, which
    may quote another setting."""
    from server.observability.egress import REFUSALS_READ

    problems = []
    rows = st.egress_refusals
    if rows:
        refused = any(r.mode == "enforce" for r in rows)
        hosts = len({r.host for r in rows})
        at_least = "at least " if len(rows) >= REFUSALS_READ else ""
        counted = f"Calls to {at_least}{hosts} unlisted {'host' if hosts == 1 else 'hosts'}"
        if st.egress_names == "hosts":
            named = "; ".join(
                f"{r.host} from {r.component} ({_EGRESS_DONE.get(r.mode, r.mode)})"
                for r in rows[:_EGRESS_NAMED]
            )
            message = f"{counted} in the last hour, newest first: {named}."
        else:
            what = "some were refused" if refused else "each was reported and sent"
            message = f"{counted} in the last hour; {what}."
        problems.append(
            Problem(
                "egress_refused",
                "warn" if refused else "info",
                message,
                "Add each expected host to outbound_hosts_allowlist (`loom settings set "
                "outbound_hosts_allowlist ...`); `loom settings history "
                "outbound_hosts_allowlist` shows who last changed it.",
                source="runtime",
            )
        )
    if st.egress_pending:
        if settings.outbound_hosts_implicit:
            message = (
                "outbound_hosts_mode is enforce, but a live process runs a release without "
                "the outbound host check, so that process still sends to unlisted hosts."
            )
            until = "runs the check"
        else:
            message = (
                "outbound_hosts_mode is enforce and outbound_hosts_implicit is false, but a "
                "live process runs a release that runs no outbound host check or still lists "
                "endpoint hosts, so that process still sends to hosts the allowlist does not "
                "name."
            )
            until = "reads outbound_hosts_implicit"
        problems.append(
            Problem(
                "egress_pending",
                "warn",
                message,
                "Finish the rollout: `ops.capabilities` reports egress: enforced once every "
                f"live process {until}.",
                source="runtime",
            )
        )
    if st.egress_mode_ignored is not None:
        rule = f" The rule: {st.egress_mode_ignored}." if st.egress_names == "hosts" else ""
        problems.append(
            Problem(
                "egress_mode_ignored",
                "warn",
                "This process ignores the stored outbound_hosts_mode and checks outbound "
                f"hosts as outbound_hosts_mode={settings.outbound_hosts_mode}, the value it "
                f"started with.{rule}",
                "Make the stored value hold on every process (enforce needs "
                "outbound_hosts_allowlist, or outbound_hosts_implicit false in every "
                "process's settings), or remove it: `loom settings reset "
                "outbound_hosts_mode`. The process's log line `setting override "
                "outbound_hosts_mode ignored` carries the rule.",
                source="runtime",
            )
        )
    return problems


def _canary_failed_text(c: CanaryHealth) -> str:
    """The failed and the not-run checks in two sentences, each only when its list is not
    empty: a check that did not run fails the round, but is never called failed. The
    not-run checks are grouped by reason, so a round stopped before its first request
    names its one reason once."""
    sentences = []
    if c.failed:
        sentences.append(f"The security canary's last round failed: {', '.join(c.failed)}.")
    if c.not_run:
        by_why: dict[str, list[str]] = {}
        for check, why in c.not_run:
            by_why.setdefault(why, []).append(check)
        listed = "; ".join(f"{', '.join(checks)} ({why})" for why, checks in by_why.items())
        sentences.append(f"Did not run: {listed}.")
    return " ".join(sentences)


def _security_canary_problems(st: HealthState) -> list[Problem]:
    """`security_canary_org_unset` while the canary is on with no org, in place of the
    others; `security_canary_failed` while the newest round holds a check that failed or
    did not run; `security_canary_stale` when no server takes the org's work, when no round
    ended in two intervals before the snapshot was read, or when the read failed. Listed to
    a platform admin alone (`canary_shown`)."""
    c = st.security_canary
    if c is None or not c.enabled or not st.canary_shown:
        return []
    if c.org_unset:
        return [
            Problem(
                "security_canary_org_unset",
                "warn",
                "The security canary is on, but security_canary_org is empty, so no round runs.",
                "Set security_canary_org (Deployment settings, or `loom settings set`) to the "
                "org that holds the canary's principal.",
                source="security_canary",
            )
        ]
    problems = []
    if c.failed or c.not_run:
        problems.append(
            Problem(
                "security_canary_failed",
                "error",
                _canary_failed_text(c),
                "Run `loom doctor --security` for each check's status; the alerts runbook "
                "explains each check.",
                source="security_canary",
            )
        )
    workers = "Check the security_canary worker under Workers, and `loom doctor --security`."
    if c.refused:
        stale = f"The security canary runs no round: {c.refused}."
        fix = "Set security_canary_org to an active org this deployment holds."
    elif c.error:
        stale = f"The security canary's newest round could not be read ({c.error})."
        fix = "Check that ClickHouse answers; the next read is a minute later."
    elif c.finished_at is None:
        stale = "No security canary round has finished since it was turned on or in two intervals."
        fix = workers
    elif (c.checked_at - c.finished_at).total_seconds() > 2 * c.interval_s:
        stale, fix = "No security canary round finished in two intervals.", workers
    else:
        return problems
    problems.append(Problem("security_canary_stale", "warn", stale, fix, source="security_canary"))
    return problems


# What clears each reason the outbound screen could not run
# (`server.knowledge.app.outbound_screen.Reason`).
_OUTBOUND_SCREEN_FIX: Final[Mapping[str, str]] = {
    "load": "Check that ClickHouse answers: each screen reads the org's terms from it.",
    "over_limit": "Remove terms until the org's list fits outbound_screen_terms_max "
    "(`loom guardrails screen-terms set --file`), or raise the setting.",
    "timeout": "Check that ClickHouse and the classifier's provider answer, or raise "
    "outbound_screen_timeout_ms.",
    "classifier": "Check outbound_screen_classifier_model and its provider's API key, or "
    "clear the setting.",
    "llm_disabled": "Clear outbound_screen_classifier_model, or choose an LLM in Settings → "
    "Models & keys or set LOOM_LLM_PROVIDER: LOOM_LLM_PROVIDER=none runs no classifier.",
    "too_long": "Raise outbound_screen_max_chars, or lower assistant_max_output_chars: the "
    "screen reads an answer with its citations, coverage and charts.",
}


def _outbound_screen_problems(st: HealthState) -> list[Problem]:
    """`outbound_screen_unavailable` while a screen of this process could not run in the
    last 15 minutes, with what clears its reason: the answers it held were withheld, never
    sent unscreened."""
    if not (reason := st.outbound_screen_unavailable):
        return []
    return [
        Problem(
            "outbound_screen_unavailable",
            "warn",
            f"The outbound screen could not run ({reason}); answers for shared audiences are "
            "withheld while it cannot.",
            _OUTBOUND_SCREEN_FIX.get(reason, "See docs/operations/monitoring.md."),
            source="outbound_screen",
        )
    ]


# Problems about the data a deployment holds, not the deployment: they are listed, and
# never make `status` degraded (a repository's failing code-index tier would otherwise
# fail `loom up`, `helm test` and every health gate over a missing token).
NOT_DEPLOYMENT_FAULTS = frozenset({"code_tier_failing"})


def _sql_surface_problems(state: HealthState) -> list[Problem]:
    """Under the Postgres authority the SQL surface reads its grants from Postgres; when it
    cannot, its views admit no row (docs/reference/sql-surface.md). The reason can name the
    Postgres host, database and role, a ClickHouse replica's host and the host
    LOOM_CH_ANALYST_HOST names, so only the answers `sql_surface_cause_shown` allows carry
    it; `loom migrate` names it to the operator."""
    if not state.sql_surface_closed:
        return []
    message = "The SQL surface's views admit no row."
    fix = (
        "Run `loom migrate`, which opens the views or names why it cannot; `loom doctor` "
        "checks each replica."
    )
    if state.sql_surface_cause_shown:
        message = f"The SQL surface's views admit no row: {state.sql_surface_closed}"
        fix = (
            "Act on the cause above, then run `loom migrate`, which opens the views or names "
            "why it cannot; `loom doctor` checks each replica."
        )
    return [Problem("sql_surface_unprovisioned", "warn", message, fix, source="runtime")]


# Each reason the online answer judge is not ready, in words, and what clears it. The
# calibration fixes name the docs section first: a chart or image install has no `bench/`
# until its operator takes a source checkout, which that section says.
_JUDGE_WHY: Final[Mapping[str, str]] = {
    "llm_disabled": "LOOM_LLM_PROVIDER=none runs no server-side LLM job",
    "no_model": "no judge model is set",
    "no_key": "the judge model's provider has no API key",
    "same_family": "the judge model is of the assistant model's family",
    "no_calibration": "it has no calibration snapshot",
    "calibration_mismatch": "its calibration snapshot is for another judge",
    "calibration_failing": "its calibration snapshot fails the trust thresholds",
}
_JUDGE_FIX: Final[Mapping[str, str]] = {
    "llm_disabled": "Choose an LLM in Settings → Models & keys or set LOOM_LLM_PROVIDER, or "
    "set answer_judge_sample_rate to 0.",
    "no_model": "Set a judge model of another family than the assistant's with `loom settings "
    "set answer_judge_model <model>`, or set answer_judge_sample_rate to 0.",
    "no_key": "Set the API key of the provider answer_judge_model runs on, or set "
    "answer_judge_model to a model whose provider key is set.",
    "same_family": "Set a judge model of another family than the assistant's with `loom "
    "settings set answer_judge_model <model>`: a model whose name starts with claude is "
    "anthropic's, with gpt, o1, o3, o4 or chatgpt openai's, and any other is of the "
    "provider it runs on.",
    "no_calibration": "Follow docs/architecture/assistant.md#calibrate-the-judge: from a "
    "source checkout, judge a labelled set with bench/judge_calibration.py --mode "
    "online-judge, write its snapshot with --mode snapshot, and set "
    "answer_judge_calibration to it; or set answer_judge_sample_rate to 0.",
    "calibration_mismatch": "Follow docs/architecture/assistant.md#calibrate-the-judge for "
    "the fingerprint /v1/health shows under answer_judge, and set answer_judge_calibration "
    "to its snapshot.",
    "calibration_failing": "Follow docs/architecture/assistant.md#calibrate-the-judge with "
    "more labels or another judge model, or set answer_judge_sample_rate to 0.",
}


def _answer_judge_problems(settings: Any, state: HealthState) -> list[Problem]:
    """An online answer judge that is on but grades nothing, named in words."""
    del settings
    reason = state.answer_judge_unready
    if not reason:
        return []
    return [
        Problem(
            "answer_judge_unready",
            "warn",
            f"The online answer judge judges nothing: {_JUDGE_WHY.get(reason, 'it is not ready')}.",
            _JUDGE_FIX.get(reason, "See docs/architecture/assistant.md#online-answer-judge."),
            # Readiness is read at run time: the assistant's model and the key, not the
            # settings alone.
            source="runtime",
        )
    ]


def collect_problems(settings: Any, state: HealthState | None = None) -> list[Problem]:
    """Every known problem for this process, worst-first. Pure: reads
    `settings`, `state` and `state.env` only."""
    st = state or HealthState()
    problems = (
        _embedder_problems(settings, st)
        + _llm_problems(settings, st)
        + _job_problems(settings, st)
        + _runtime_problems(st)
        + _auth_problems(settings)
        + _sealing_problems(st)
        + _exposure_problems(settings)
        + _revocation_problems(settings, st)
        + _keyring_problems(st)
        + _deployment_problems(settings, st)
        + _otel_problems(settings, st)
        + _run_reads_problems(st)
        + _drift_problems(settings, st)
        + _sandbox_problems(settings, st)
        + _ingest_trigger_problems(settings, st)
        + _git_proxy_problems(settings, st)
        + _reader_user_problems(settings, st)
        + _analysis_problems(settings, st)
        + _assistant_problems(settings, st)
        + _answer_judge_problems(settings, st)
        + _sql_surface_problems(st)
        + _oauth_claim_problems(settings, st)
        + _auth_attempt_problems(st)
        + _participant_problems(st)
        + _code_tier_problems(st)
        + _memory_link_problems(st)
        + _code_audience_problems(st)
        + _document_anchor_problems(st)
        + _hidden_text_problems(st)
        + _out_of_date_problems(st)
        + _audit_problems(st)
        + _trace_problems(st)
        + _model_endpoint_problems(settings, st)
        + _rerank_problems(settings)
        + _egress_problems(settings, st)
        + _security_canary_problems(st)
        + _outbound_screen_problems(st)
    )
    # A failed ping leads, since what needs ClickHouse fails behind it; within a severity,
    # the deployment's own problems first.
    return _clickhouse_problems(st) + sorted(
        problems,
        key=lambda p: (SEVERITY_RANK.get(p.severity, 9), p.code in NOT_DEPLOYMENT_FAULTS, p.code),
    )


def derive_status(ch_ok: bool, problems: list[Problem]) -> str:
    """`/v1/health` `status`: `degraded` when ClickHouse is down or any
    error-severity problem exists but those in `NOT_DEPLOYMENT_FAULTS`; configured
    fakes are `warn` unless `LOOM_REQUIRE_REAL_PROVIDERS=true`, so the stock dev stack
    stays `ok`."""
    faults = [p for p in problems if p.code not in NOT_DEPLOYMENT_FAULTS]
    if not ch_ok or any(p.severity == "error" for p in faults):
        return "degraded"
    return "ok"
