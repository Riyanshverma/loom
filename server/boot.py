"""The lifespan's boot and shutdown steps: the embedder check before the process enrolls,
the fenced boot migration, the seal of the rows stored plain, the model configuration's load
and the embedder check after it, the leader's tracker namespace rows, the one-shot boot
tasks, the revocation snapshot and signing keyring, the embedder build and the startup heap
freeze, the supervisor lease loop, the provider report, the vector capability probes, the
similarity-gate calibration, the saved model configuration's refresh, and the write drain
before the ClickHouse client closes. `server.main.lifespan` runs them in order."""

from __future__ import annotations

import asyncio
import gc
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NoReturn

from server.core.background import register_deferred_task
from server.core.logging_config import log_value
from server.settings import settings

if TYPE_CHECKING:
    from server.core.cell_probe import Listener
    from server.core.leases import Lease
    from server.core.mode_steps import Split, Step
    from server.core.seal import SealedTable
    from server.embedding.embedder import EmbedderExtraMissing, EmbedderKeyMissing
    from server.erasure.domain.scopes import Unfinished
    from server.insights.api.models_provider_setup import ProviderSetupInput

# What a process that skipped the boot step is serving without — the pending migration files
# named at boot, carried by /v1/health.
SKIPPED_PENDING_MIGRATIONS: tuple[str, ...] = ()
# The Postgres files a process with boot migrations off skipped, as `pg:<file>`.
SKIPPED_PG_MIGRATIONS: tuple[str, ...] = ()


def skipped_migrations() -> tuple[str, ...]:
    """Every migration file this process skipped, of either store."""
    return SKIPPED_PENDING_MIGRATIONS + SKIPPED_PG_MIGRATIONS


def run_boot_migrations_if_enabled(
    migrate: Callable[[list[str]], int],
    *,
    enabled: bool = True,
    pending: Callable[[], list[str]] | None = None,
) -> int:
    """The boot-migration step behind `LOOM_BOOT_MIGRATE`.

    Enabled: `migrate([])`, which takes the deployment's migration lock
    (`server.core.schema.migrate_lease`) before applying. Disabled: apply nothing and
    return 0 — the process serves whatever schema the service has. The
    switch exists for processes that share a ClickHouse service with the
    deployment but run a branch's code (isolated A/B servers), so a branch's
    not-yet-merged migration never reaches the shared service at boot. The
    deployment never sets it; a process that skips the step logs so at
    WARNING.

    The skip names what it skips. `pending` (read-only,
    `server.core.schema.migrate.pending_names`) lists the repo's migration files the
    service's ledger lacks; they go into the WARNING and into
    `SKIPPED_PENDING_MIGRATIONS` for `/v1/health`, so a server missing a
    column its code expects says so at boot instead of failing silently."""
    global SKIPPED_PENDING_MIGRATIONS
    if enabled:
        SKIPPED_PENDING_MIGRATIONS = ()
        return migrate([])
    names: list[str] = []
    if pending is not None:
        try:
            names = [str(n) for n in pending()]
        except Exception as e:  # noqa: BLE001 — a diagnostic, never a boot failure
            logging.getLogger(__name__).warning("pending-migration check failed: %s", e)
    SKIPPED_PENDING_MIGRATIONS = tuple(names)
    log = logging.getLogger(__name__)
    if names:
        log.warning(
            "boot migrations skipped (LOOM_BOOT_MIGRATE=false): %d pending on this service — %s "
            "— every path that reads what they add fails on this process until the deployment "
            "applies them",
            len(names),
            ", ".join(names),
        )
    else:
        log.warning(
            "boot migrations skipped (LOOM_BOOT_MIGRATE=false): this process applies no "
            "schema change; %s",
            "nothing is pending"
            if pending is not None
            else "pending migrations, if any, stay pending",
        )
    return 0


class InsecureBindRefused(RuntimeError):
    """A server others can reach would start without its safeguards."""


def require_safe_bind(
    *,
    bind_host: str,
    public_base_url: str,
    auth_required: bool,
    dev_secret: bool,
    allow_insecure: bool,
    mcp_open: bool,
    open_signup_without_trust_network: bool,
    weak_keys: list[str],
) -> None:
    """Refuse to start on a non-loopback LOOM_BIND_HOST without
    LOOM_PUBLIC_BASE_URL (generated URLs would otherwise echo a request's Host),
    or, unless LOOM_ALLOW_INSECURE=1, with auth off, MCP open (`mcp_open`: every
    tool runs with no principal), self-signup open without
    LOOM_IDENTITY_PROVIDER=trust-network (`open_signup_without_trust_network`:
    anyone who reaches the port gets a writer token), the dev signing secret, or a weak key
    (`weak_keys`: the root secret, gateway or end-user keys below the minimum key size
    of RFC 7518, an HMAC secret under 32 bytes or an RSA key under 2048 bits).
    A loopback bind is not checked."""
    from server.auth import keyring
    from server.core.hosts import is_loopback_host

    if is_loopback_host(bind_host):
        return
    where = f"LOOM_BIND_HOST={bind_host} is reachable by others"
    if not public_base_url.strip():
        raise InsecureBindRefused(
            f"refusing to start: {where} and LOOM_PUBLIC_BASE_URL is unset. Set it to the "
            "address clients use (e.g. https://loom.example), or bind 127.0.0.1."
        )
    if allow_insecure:
        return
    if not auth_required:
        raise InsecureBindRefused(
            f"refusing to start: {where} and auth is off, so anyone who reaches it has full "
            "access. Turn auth on, bind 127.0.0.1, or set LOOM_ALLOW_INSECURE=1 if the port "
            "is not actually reachable."
        )
    if mcp_open:
        raise InsecureBindRefused(
            f"refusing to start: {where} and LOOM_MCP_AUTH_MODE=open runs every MCP tool "
            "with no principal, whatever auth the HTTP API requires. Set it to required, "
            "bind 127.0.0.1, or set LOOM_ALLOW_INSECURE=1 if the port is not actually reachable."
        )
    if open_signup_without_trust_network:
        raise InsecureBindRefused(
            f"refusing to start: {where} and LOOM_SELF_SIGNUP=open gives anyone who reaches "
            "it a writer token. Set LOOM_IDENTITY_PROVIDER=trust-network if everyone who can "
            "reach the port may have an account, turn self-signup off, bind 127.0.0.1, or set "
            "LOOM_ALLOW_INSECURE=1 if the port is not actually reachable."
        )
    if dev_secret:
        raise InsecureBindRefused(
            f"refusing to start: {where} and LOOM_JWT_SECRET is the checked-in dev default, "
            "which anyone can mint accepted tokens with. Set a private LOOM_JWT_SECRET, bind "
            "127.0.0.1, or set LOOM_ALLOW_INSECURE=1 if the port is not actually reachable."
        )
    if weak_keys:
        raise InsecureBindRefused(
            f"refusing to start: {where} and {', '.join(weak_keys)} "
            f"{'is' if len(weak_keys) == 1 else 'are'} below the minimum key size (an HMAC "
            f"secret shorter than {keyring.MIN_HMAC_BYTES} bytes or an RSA key under "
            f"{keyring.MIN_RSA_BITS} bits). Use {keyring.MIN_HMAC_BYTES} or more random bytes "
            f"or {keyring.MIN_RSA_BITS}-bit keys, bind 127.0.0.1, or set LOOM_ALLOW_INSECURE=1 "
            "if the port is not actually reachable."
        )


async def warn_collection_named_namespaces() -> list[str]:
    """Log one WARNING naming the first 20 active namespaces that use a
    collection's reserved prefix (`col-`) without being one: a `col-` name not in
    the collection tree admits only a platform admin. Returns the names."""
    from server.core import pg, pg_registry
    from server.core.ch import get_client
    from server.core.principals import COLLECTION_PREFIX

    try:
        if pg.enabled():
            # The prefix holds no LIKE wildcard, and the name index serves it.
            rows = await pg_registry.select(
                ("namespace",),
                "namespace LIKE $1 AND kind NOT IN ('collection', 'personal') AND active",
                COLLECTION_PREFIX + "%",
                order=("namespace",),
                limit=20,
            )
        else:
            rows = await get_client().query_all(
                """
                SELECT namespace FROM loom.namespaces FINAL
                WHERE startsWith(namespace, {prefix:String})
                  AND kind NOT IN ('collection', 'personal') AND active
                ORDER BY namespace
                LIMIT 20
                """,
                params={"prefix": COLLECTION_PREFIX},
            )
    except Exception as e:  # noqa: BLE001 — a boot report, never a boot failure
        logging.getLogger(__name__).warning("could not check for col- namespaces: %s", e)
        return []
    names = [str(r["namespace"]) for r in rows]
    if names:
        logging.getLogger(__name__).warning(
            "namespaces named like collections admit only a platform admin (the first 20): %s "
            "(move their data to a new name, or recreate them with collection.create)",
            ", ".join(names),
        )
    return names


async def load_entity_key() -> None:
    """Load the deployment's entity hash key, or draw and store it under a cluster lease
    when no replica has (`server.memory.app.entity_key`), waiting for that lease while
    another replica holds it. A failure is logged, not fatal: every write and read that
    hashes an entity value loads it again first."""
    from server.memory.app import entity_key

    try:
        await entity_key.ensure()
    except Exception as e:  # noqa: BLE001 — a key that does not load yet must not stop boot
        logging.getLogger(__name__).warning("the entity hash key did not load: %s", e)


async def warn_newer_schema() -> list[str]:
    """Log one WARNING naming the ledger's migrations this build does not
    carry: an older build booting on a newer schema (a rolling upgrade's N-1,
    or a rollback). It serves, under the N-1/N rules of
    docs/architecture/rolling-upgrades.md. Returns the files."""
    from server.core.schema.status import schema_status

    status = await schema_status(ttl_s=0.0)
    newer = list(status.get("ledger_only") or [])
    if newer:
        logging.getLogger(__name__).warning(
            "schema is newer than this build: %d applied migration(s) this build does not "
            "carry (%s); serving as the older build of a rolling upgrade",
            len(newer),
            ", ".join(newer),
        )
    return newer


def publish_deployment_config(ch: Any) -> None:
    """The deployment's workers leader publishes its configuration, which every
    process checks itself against (`server.core.deployment_config`). A branch
    or A/B server on the same service (no LOOM_DEPLOYMENT) never does: its env
    is not the deployment's."""
    if not settings.deployment:
        return
    from server.core import instances

    _spawn_boot_task(instances.publish_config(ch), name="loom-deployment-config")


def publish_frontend_assets(ch: Any) -> None:
    """Every writing replica shares its dashboard bundle, so a page from another
    build finds its `/assets/*` here during a rolling upgrade. Boot waits for
    the first round (`await_warm_up`)."""
    from server.core.paths import FRONTEND_DIST
    from server.observability.instance import instance_label
    from server.storage import frontend_assets

    _spawn_boot_loop(
        frontend_assets.publish_loop(
            FRONTEND_DIST / "assets",
            published_by=instance_label() or "",
            ch=ch,
            first_done=_warm_event("frontend_assets"),
        ),
        name="loom-frontend-assets",
    )


def mark_process_start(ch: Any) -> None:
    """A writing process moves the all-orgs write mark at start: one that died
    lost its buffered marks, and a precedent must not outlive them."""
    from server.core import namespace_write_marks

    _spawn_boot_task(namespace_write_marks.mark_process_start(ch=ch), name="loom-write-marks-start")


async def register_tracker_namespaces(ch: Any) -> None:
    """The leader gives every configured tracker namespace its directory row
    (restricted where listed) — at boot when the lease is held, or when this
    process later acquires the lease. Never fatal: a failed registration logs
    and the gate keeps refusing. A pass that skipped a namespace (its account
    claim busy past its wait) or failed is tried again in the background while
    this process leads, so a narrowing does not wait for the next boot."""
    global _TRACKER_RETRY
    from server.workers import leader

    retry = await _register_tracker_namespaces_once(ch)
    if retry and leader.leads_deployment() and (_TRACKER_RETRY is None or _TRACKER_RETRY.done()):
        _TRACKER_RETRY = _spawn_boot_loop(
            _retry_tracker_namespaces(ch), name="loom-tracker-namespaces-retry"
        )


async def _retry_tracker_namespaces(ch: Any) -> None:
    """Retry every claim TTL: by then a busy holder has finished or its claim can be
    taken over."""
    from server.workers import leader

    while True:
        await asyncio.sleep(_tracker_retry_s())
        if not leader.leads_deployment() or not await _register_tracker_namespaces_once(ch):
            return


def _tracker_retry_s() -> float:
    from server.auth.grant_claims import TTL_S

    return float(TTL_S)


async def _register_tracker_namespaces_once(ch: Any) -> bool:
    """One pass at a time in this process, which would otherwise wait on its own
    claims; True when a namespace was skipped or the pass failed. Its queries carry
    their own tag, reset on return: at boot it runs inside the lifespan, whose later
    queries are not registration."""
    from server.core.ch import query_tag
    from server.tracker.app import registry_sources
    from server.tracker.app.registry import (
        configured_pending,
        ensure_configured_tracker_namespaces,
    )

    async with _TRACKER_PASS:
        with query_tag("boot.tracker_namespaces"):
            try:
                await registry_sources.refresh_db_sources(force=True, ch=ch)
                done = await ensure_configured_tracker_namespaces(ch=ch)
                if done:
                    logging.getLogger(__name__).info("qa namespaces registered: %s", done)
                return configured_pending()
            except Exception as e:  # noqa: BLE001 — registration never fails boot; the gate keeps refusing
                logging.getLogger(__name__).warning("qa namespace registration failed: %s", e)
                return True


async def require_clickhouse_ready() -> None:
    """The ClickHouse preflight, before the first connect (which selects the
    `loom` database): a wrong address, an old server or a missing database
    stops boot with one line that names the fix. Every process needs the DDL
    grants (its workers and provider rebuilds use them);
    one that migrates also creates a missing database where its user may."""
    from server.core.schema import preflight

    try:
        server = await asyncio.to_thread(
            preflight.require_ready,
            need="server",
            migrates=settings.boot_migrate,
        )
    except preflight.PreflightError as e:
        # Logged first, so the reason heads the startup failure's traceback.
        logging.getLogger(__name__).error("ClickHouse preflight: %s", e)
        raise RuntimeError(f"ClickHouse preflight: {e}") from None
    if warning := preflight.warnings(server):
        logging.getLogger(__name__).warning("ClickHouse preflight: %s", warning)


async def require_keeper(ch: Any) -> None:
    """Refuse to serve without a ClickHouse Keeper, which holds Loom's KeeperMap tables: the
    boot migrator's lock in both modes, and under ClickHouse-only every lease and claim. The
    check reads `loom._migration_lock`, which the migrator creates."""
    from server.core.leases import ENGINE_SQL
    from server.core.schema.migrate_lease import KeeperRequired

    row = await ch.query_one(ENGINE_SQL, {"table": "_migration_lock"})
    if row is None or row.get("engine") != "KeeperMap":
        raise KeeperRequired("loom._migration_lock is not a KeeperMap table")


def require_identity_settings() -> None:
    """Refuse to start with SCIM that could not deactivate anyone, as a cell without what
    a cell needs, or with org hosts this configuration cannot serve. Settings only: run
    before anything touches a store."""
    from server.auth import org_host
    from server.auth.scim_routes import require_scim_settings
    from server.core import cell

    require_scim_settings(
        settings.scim_token, settings.oauth_login_provider, settings.auth_actually_required()
    )
    cell.require_settings()
    org_host.require_settings()


def require_local_rerank_package() -> None:
    """Refuse to start when a code or knowledge search default names `builtin:local` and
    fastembed (the `local-embedder` extra) is missing: the reranker fails open, so every
    such search would go without its rerank. The settings load leaves this to the server,
    so a script that only reads the settings runs without the package. Settings only: run
    before anything touches a store."""
    if refusal := settings.rerank_default_refusal():
        raise RuntimeError(f"refusing to start: {refusal}")


def warn_body_pools(memory: float | None = None) -> bool:
    """Warn, and still start, when the request-body pools could take more than half of
    this process's memory: the limit over the web workers on a server, half of it on chDB,
    whose engine shares the process. Both pools count peak bytes (`server.core.admission`);
    what a handler builds from a body is not counted. True when it warned."""
    from server.core import admission, web_workers

    share = web_workers.process_share(
        memory, chdb=settings.storage == "chdb", workers=settings.web_workers
    )
    pools = admission.limit(admission.BODY_BYTES) + admission.limit(admission.UPLOAD_BYTES)
    if pools <= share / 2:
        return False
    logging.getLogger(__name__).warning(
        "request bodies may hold %d MiB (LOOM_MAX_IN_FLIGHT_BODY_BYTES + "
        "LOOM_MAX_IN_FLIGHT_UPLOAD_BYTES), over half of this process's %d MiB of memory; "
        "lower them or give the process more memory",
        pools // admission.MIB,
        share // admission.MIB,
    )
    return True


async def require_session_protection(ch: Any) -> None:
    """Persist an on switch, or the latch of a live mirror, before startup can admit
    clients or start workers."""
    from server.knowledge.app.session_admission import latch_at_boot

    await latch_at_boot(ch)


async def reassert_session_protection(ch: Any) -> None:
    """Persist an on switch again on each beat. A live mirror is not read here: the boot
    set its latch, and a mirror made since set it at its creation."""
    from server.knowledge.app.session_admission import reassert_local_switch

    await reassert_local_switch(ch)


async def refresh_instance_state(ch: Any) -> None:
    """Reassert privacy state on the existing beat before reading the workers lease, then,
    under the Postgres authority, re-read whether the SQL surface's views read Postgres."""
    from server.insights.app import sql_surface_pg
    from server.workers import leader

    await reassert_session_protection(ch)
    await leader.read_holder(ch)
    await sql_surface_pg.refresh(ch)


async def start_postgres(ch: Any) -> None:
    """Under the Postgres authority, refuse a Postgres that is not the deployment
    ClickHouse records (`pg_profile.check_recorded_deployment`), then open it, apply its
    migrations and check its commit durability (`pg_profile.start`), then ready the memory
    journal (`pg_journal.start`) and the published document copies' partitions before this
    process's first commit and before its workers start, and drop the scratch table of a
    reconcile cut off
    (`restore_backlog.drop_leftover`) before an erasure can run. Before the ClickHouse
    migrations: their fence, the provider configuration lock, is a `loom.leases` row, and
    Postgres's own migrations take no lease."""
    from server.core import pg, pg_profile

    global SKIPPED_PG_MIGRATIONS
    if pg.enabled():
        from server.core import hourly_partitions
        from server.knowledge.store import pg_documents
        from server.memory.store import pg_journal, restore_backlog

        await pg_profile.check_recorded_deployment(ch)
        SKIPPED_PG_MIGRATIONS = tuple(f"pg:{name}" for name in await pg_profile.start())
        # Each commit writes its journal row into its hour's partition, and each document
        # publication its copy: the hours ahead exist before this process's first commit,
        # whether a worker keeps them or not.
        await pg_journal.start(migrating=settings.boot_migrate)
        await hourly_partitions.prepare(pg_documents.PUBLISHED)
        await restore_backlog.drop_leftover(ch)


def sealed_tables() -> tuple[SealedTable, ...]:
    """The tables whose writers seal what they store, which the boot seals where it finds
    rows stored plain."""
    from server.core import idempotency
    from server.knowledge.domain import document_heads, sealed_documents
    from server.memory.domain import sealed_memory

    return (
        sealed_memory.HEADS,
        sealed_memory.JOURNAL,
        sealed_memory.SHARED_HEADS,
        document_heads.HEADS,
        sealed_documents.DELIVERIES,
        idempotency.ANSWERS,
    )


def operator_orgs() -> set[str]:
    """The orgs the operator's code and tracker entries name: a cell's configured orgs
    count them (`server.core.cell.set_operator_orgs`), and `server.core` may import
    neither plane."""
    from server.code.domain.index import repos
    from server.tracker.domain import sources

    return repos.operator_orgs() | sources.operator_orgs()


async def refuse_moved_away(ch: Any) -> None:
    """Refuse to serve stores `loom deployment move` moved the deployment away from, or whose
    every org an absorb into another deployment took (`server.core.moved_away`), before any
    migration writes to them."""
    from server.core import moved_away

    refusal = await moved_away.moved_refusal(ch)
    if refusal is not None:
        logging.getLogger(__name__).error("%s", refusal)
        raise RuntimeError(refusal)


async def after_connect(ch: Any) -> None:
    """Once ClickHouse answers: register what `/v1/health/ready` checks, each answering
    not-ready until its state loads, then refuse stores the deployment moved away from."""
    register_readiness_checks(ch)
    await refuse_moved_away(ch)


async def require_storage_authority(ch: Any) -> None:
    """The memory authority this replica is configured for, checked against the
    deployment's record (`server.core.pg_profile`), once `start_postgres` and the
    ClickHouse migrations have run. Raises to refuse the boot. Under Postgres, a
    replicated ClickHouse needs a cluster listing its replicas, which a confirm asks
    (`unconfirmed.require_listing`)."""
    from server.core import cell, pg, pg_profile, unconfirmed

    # The heartbeat reports the fingerprint with or without LOOM_CELL, and prepare
    # accepts it from then: it counts the operator's orgs in every server process.
    cell.set_operator_orgs(operator_orgs)
    await pg_profile.require_authority(ch)
    if pg.enabled():
        # Both stores record it now: the store identity the cell's fingerprint carries,
        # reported before LOOM_CELL is set too, since prepare reads it from then.
        cell.set_deployment_id(await pg_profile.deployment_id())
        await unconfirmed.require_listing(ch)


async def point_sql_surface(ch: Any) -> None:
    """Under the Postgres authority, the SQL surface's source views read Postgres before
    this process serves and before the grants' one-time copy, which refuses until they do
    (`sql_surface_pg.point`). Under ClickHouse-only, nothing."""
    from server.core import pg

    if not pg.enabled():
        return
    from server.insights.app import sql_surface_pg

    await sql_surface_pg.point(ch, rotate=False)


async def carry_clickhouse_only_rows(ch: Any) -> None:
    """The rows an earlier build kept in ClickHouse, moved into Postgres before this process
    or a worker it leads serves them from Postgres alone: the regression suites and instance
    transfers a ClickHouse-only deployment left, the conversation threads, saved messages
    and context offloads every earlier build kept in ClickHouse alone, the document sources'
    sync rows, which 1.4 kept in ClickHouse under the Postgres authority too, the KeeperMap
    mirror latch an earlier build left, then each one-time step's copy; last, the rows
    stored plain sealed under their content keys (`content_keys.seal_at_boot`), these
    copies' among them. Under ClickHouse-only each returns before any statement. Runs before
    `require_session_protection`, whose `ensure` reads the Postgres latch alone."""
    from server.core import content_keys
    from server.identity.app import transfers_boot
    from server.knowledge.app import (
        latch_boot,
        saved_boot,
        source_states_boot,
        suites_boot,
        threads_boot,
    )
    from server.memory.app import offloads_boot

    await suites_boot.copy_at_boot(ch)
    await transfers_boot.carry_at_boot(ch)
    await threads_boot.copy_at_boot(ch)
    await saved_boot.copy_at_boot(ch)
    await offloads_boot.copy_at_boot(ch)
    await source_states_boot.copy_at_boot(ch)
    await latch_boot.copy_at_boot(ch)
    await carry_moved_queues(ch)
    await content_keys.seal_at_boot(sealed_tables())


def _carry_delete_version_checks(ch: Any, unfinished: Unfinished) -> Step:
    from server.memory.app import delete_checks_boot

    return delete_checks_boot.mode_step(ch, unfinished)


def _run_claims_copied(ch: Any, unfinished: Unfinished) -> Step:
    from server.tasks.app import run_claims_boot

    return run_claims_boot.mode_step(ch, unfinished)


def _carry_knowledge_uploads(ch: Any, unfinished: Unfinished) -> Step:
    from server.knowledge.app import uploads_boot

    return uploads_boot.mode_step(ch, unfinished)


def _learnings_copied(ch: Any, unfinished: Unfinished) -> Step:
    from server.memory.app import learnings_boot

    # No scope is left out: an erasure deletes the ClickHouse rows first (`learnings_boot`).
    return learnings_boot.mode_step(ch)


def _knowledge_schema_checks(ch: Any, unfinished: Unfinished) -> Step:
    from server.knowledge.app import schema_checks_boot

    return schema_checks_boot.mode_step(ch, unfinished)


def _knowledge_reports(ch: Any, unfinished: Unfinished) -> Step:
    from server.knowledge.app import reports_boot

    return reports_boot.mode_step(ch, unfinished)


def _corrections(ch: Any, unfinished: Unfinished) -> Step:
    from server.knowledge.app import corrections_boot

    return corrections_boot.mode_step(ch, unfinished)


def _copy_vector_state(ch: Any, unfinished: Unfinished) -> Step:
    from server.knowledge.app import vector_state_boot

    return vector_state_boot.mode_step(ch, unfinished)


def _copy_auth_attempts(ch: Any, unfinished: Unfinished) -> Step:
    from server.auth import attempts

    return attempts.copy_step(ch)


def _copy_signin_state(ch: Any, unfinished: Unfinished) -> Step:
    from server.auth import claims

    return claims.copy_step(ch)


def _memory_extraction_queue(ch: Any, unfinished: Unfinished) -> Step:
    from server.memory.app import extraction_boot

    return extraction_boot.mode_step(ch, unfinished)


def _copy_signing_keys(ch: Any, unfinished: Unfinished) -> Step:
    from server.auth import keyring

    return keyring.copy_step(ch)


def _copy_audit_keys(ch: Any, unfinished: Unfinished) -> Step:
    from server.core import audit_keys

    return audit_keys.copy_step(ch)


def _working_memory(ch: Any, unfinished: Unfinished) -> Step:
    from server.memory.app import working_memory_boot

    return working_memory_boot.mode_step(ch, unfinished)


def _label_sets(ch: Any, unfinished: Unfinished) -> Step:
    from server.memory.app import label_state_boot

    return label_state_boot.sets_step(ch, unfinished)


def _label_removals(ch: Any, unfinished: Unfinished) -> Step:
    from server.memory.app import label_state_boot

    return label_state_boot.removals_step(ch, unfinished)


def _code_scip_batches(ch: Any, unfinished: Unfinished) -> Step:
    from server.code.app import scip_boot

    return scip_boot.mode_step(ch, unfinished)


def _copy_service_accounts(ch: Any, unfinished: Unfinished) -> Step:
    from server.auth import service_accounts

    return service_accounts.copy_step(ch)


def _copy_machine_identities(ch: Any, unfinished: Unfinished) -> Step:
    from server.auth import machines

    return machines.copy_step(ch)


def _copy_namespace_invites(ch: Any, unfinished: Unfinished) -> Step:
    from server.identity.store import invites

    return invites.copy_step(ch)


def _conflict_allowlist(ch: Any, unfinished: Unfinished) -> Step:
    from server.memory.app import conflict_allowlist_boot

    return conflict_allowlist_boot.mode_step(ch, unfinished)


# The registry's rows into its Postgres head (`server.core.pg_registry`).
COPY_NAMESPACES = "head_copied:namespaces"


def _copy_namespaces(ch: Any, unfinished: Unfinished) -> Step:
    """None is left out: an erasure saga still open runs its registry steps on the head."""
    from server.core import pg_registry

    return pg_registry.copy_step(ch)


def _copy_revocations(ch: Any, unfinished: Unfinished) -> Step:
    from server.auth import revocation

    return revocation.copy_step(ch)


def _copy_oauth_state(ch: Any, unfinished: Unfinished) -> Step:
    from server.auth import oauth_store

    return oauth_store.copy_step(ch)


def _copy_scim_users(ch: Any, unfinished: Unfinished) -> Step:
    from server.auth import scim

    return scim.copy_step(ch)


def _copy_sso_links(ch: Any, unfinished: Unfinished) -> Step:
    """None is left out: no erasure step reaches a link."""
    from server.auth import sso_links

    return sso_links.copy_step(ch)


def _copy_person_aliases(ch: Any, unfinished: Unfinished) -> Step:
    """None is left out: an erasure saga still open runs its alias step on the head."""
    from server.auth import alias_rows

    return alias_rows.copy_step(ch)


def _document_catalog(ch: Any, unfinished: Unfinished) -> Step:
    from server.knowledge.app import blobs_boot

    return blobs_boot.catalog_step(ch, unfinished)


def _copy_texts(ch: Any, unfinished: Unfinished) -> Step:
    from server.knowledge.app import texts_boot

    return texts_boot.mode_step(ch, unfinished)


def _document_uploaders(ch: Any, unfinished: Unfinished) -> Step:
    from server.knowledge.app import blobs_boot

    return blobs_boot.uploaders_step(ch, unfinished)


def _memory_projection_failures(ch: Any, unfinished: Unfinished) -> Step:
    from server.memory.app import projection_repair_boot

    return projection_repair_boot.mode_step(ch, unfinished)


def _tasks_copied(ch: Any, unfinished: Unfinished) -> Split:
    from server.tasks.app import tasks_boot

    return tasks_boot.mode_step(ch, unfinished)


def _memory_webhook_outbox(ch: Any, unfinished: Unfinished) -> Step:
    from server.memory.app import webhook_boot

    return webhook_boot.mode_step(ch, unfinished)


def _code_coverage_watches(ch: Any, unfinished: Unfinished) -> Step:
    from server.code.app import watches_boot

    return watches_boot.mode_step(ch, unfinished)


def _namespace_calibrations(ch: Any, unfinished: Unfinished) -> Step:
    from server.memory.app import calibration_boot

    return calibration_boot.namespaces_step(ch, unfinished)


def _embedder_calibrations(ch: Any, unfinished: Unfinished) -> Step:
    from server.memory.app import calibration_boot

    return calibration_boot.embedders_step(ch, unfinished)


# The repository registry's rows into its Postgres head, and its ClickHouse table rebuilt
# as the head's mirror without the sealed fetch tokens (`server.core.pg_code_repos`).
COPY_CODE_REPOS = "head_copied:code_repos"


def _copy_code_repos(ch: Any, unfinished: Unfinished) -> Step:
    """The step ignores `unfinished`, since no erasure saga has a step on the registry, and
    leaves out the orgs whose deletion has passed its Postgres batches."""
    from server.core import pg_code_repos
    from server.erasure.store import org_deletions

    return pg_code_repos.copy_step(ch, org_deletions.past_batches)


def _copy_grants(ch: Any, unfinished: Unfinished) -> Step:
    """None is left out: an erasure saga still open runs its grant steps on the head."""
    from server.core import pg_grants

    return pg_grants.copy_step(ch)


# The groups' and the collection tree's rows into their Postgres heads
# (`server.core.pg_groups`), each leaving its ClickHouse rows frozen.
COPY_GROUPS = "head_copied:principal_groups"
COPY_COLLECTIONS = "head_copied:collections"


def _copy_groups(ch: Any, unfinished: Unfinished) -> Step:
    """None is left out: an erasure saga still open runs its group steps on the head."""
    from server.core import pg_groups

    return pg_groups.groups_copy_step(ch)


def _copy_collections(ch: Any, unfinished: Unfinished) -> Step:
    """None is left out: an erasure saga still open runs its tree steps on the head."""
    from server.core import pg_groups

    return pg_groups.collections_copy_step(ch)


# The source registry's steps copy the rows of unfinished erasures too, and leave out the
# orgs whose deletion has passed its Postgres batches (`server.knowledge.app.sources_boot`).
def _knowledge_sources(ch: Any, unfinished: Unfinished) -> Step:
    from server.erasure.store import org_deletions
    from server.knowledge.app import sources_boot

    return sources_boot.sources_step(ch, org_deletions.past_batches)


def _knowledge_source_push(ch: Any, unfinished: Unfinished) -> Step:
    from server.erasure.store import org_deletions
    from server.knowledge.app import sources_boot

    return sources_boot.push_step(ch, org_deletions.past_batches)


def _knowledge_mirrors(ch: Any, unfinished: Unfinished) -> Step:
    from server.erasure.store import org_deletions
    from server.knowledge.app import sources_boot

    return sources_boot.mirrors_step(ch, org_deletions.past_batches)


def _knowledge_source_retirements(ch: Any, unfinished: Unfinished) -> Step:
    from server.erasure.store import org_deletions
    from server.knowledge.app import sources_boot

    return sources_boot.retirements_step(ch, org_deletions.past_batches)


def _knowledge_source_exclusions(ch: Any, unfinished: Unfinished) -> Step:
    from server.erasure.store import org_deletions
    from server.knowledge.app import sources_boot

    return sources_boot.exclusions_step(ch, org_deletions.past_batches)


def _record_schemas(ch: Any, unfinished: Unfinished) -> Step:
    """The step ignores `unfinished`, since no erasure saga has a step on the record
    schemas, and leaves out the orgs whose deletion has passed its Postgres batches."""
    from server.erasure.store import org_deletions
    from server.memory.app import record_schemas_boot

    return record_schemas_boot.mode_step(ch, org_deletions.past_batches)


def _legal_holds(ch: Any, unfinished: Unfinished) -> Step:
    """The step ignores `unfinished`: a namespace erasure's `legal_holds.release_erased`
    writes a hold's ClickHouse row and then its record, and the record keeps the newer
    version whichever of the two writes first. It leaves out the orgs whose deletion has
    passed its Postgres batches."""
    from server.erasure.store import org_deletions
    from server.knowledge.app import legal_holds_boot

    return legal_holds_boot.mode_step(ch, org_deletions.past_batches)


def _shared_copy(ch: Any, unfinished: Unfinished) -> Step:
    from server.erasure.store import scope_reads
    from server.memory.app import shared_boot

    async def summaries(org: str, user_id: str) -> set[str]:
        return set((await scope_reads.user_summary_rows(org, user_id, ch=ch)).sources)

    return shared_boot.copy_step(ch, unfinished, summaries)


def _shared_unpartition(ch: Any, unfinished: Unfinished) -> Step:
    from server.memory.app import shared_boot

    return shared_boot.unpartition_step(ch, unfinished)


# The runtime overrides' rows into their Postgres table (`server.core.pg_overrides`); the
# ClickHouse table stays as it was.
COPY_OVERRIDES = "table_copied:runtime_overrides"


def _copy_overrides(ch: Any, unfinished: Unfinished) -> Step:
    """None is left out: the rows have no org, so no erasure reaches them."""
    from server.core import runtime_overrides

    return runtime_overrides.copy_step(ch)


# The model provider configurations into their Postgres table
# (`server.insights.store.pg_provider_configuration`); the ClickHouse table stays as it was.
# A migration fence that admits the files runs it before them (`_admit`).
COPY_PROVIDERS = "table_copied:provider_configuration"


def _copy_providers(ch: Any, unfinished: Unfinished) -> Step:
    """None is left out: the rows have no org, so no erasure reaches them."""
    from server.insights.store import provider_configuration

    return provider_configuration.copy_step(ch)


# The org tables copied into their Postgres tables, each leaving its ClickHouse table as
# it was (`mode_steps.org_copy_step`): the model-call switches
# (`server.core.pg_model_calls`), the namespaces' memory types
# (`server.core.pg_namespace_types`) and the default retentions
# (`server.core.pg_org_retention`).
COPY_MODEL_CALLS = "table_copied:org_model_calls"
COPY_TYPES = "table_copied:namespace_types"
COPY_ORG_RETENTION = "table_copied:org_retention"


def _org_copy(
    ch: Any,
    table: str,
    key: tuple[str, ...],
    columns: tuple[str, ...],
    copy_rows: Callable[[Any, list[dict[str, Any]]], Awaitable[int]],
    partition: tuple[str, ...] = (),
) -> Step:
    """None is left out: no erasure saga reaches an org table copied this way
    (`mode_steps.org_copy_step` says which orgs it skips)."""
    from server.core import mode_steps
    from server.erasure.store import org_deletions

    return mode_steps.org_copy_step(
        ch, table, key, columns, copy_rows, org_deletions.retired_orgs, partition=partition
    )


def _copy_model_calls(ch: Any, unfinished: Unfinished) -> Step:
    from server.core import pg_model_calls

    return _org_copy(
        ch, "loom.org_model_calls", ("org",), pg_model_calls.COLUMNS, pg_model_calls.copy_rows
    )


def _copy_types(ch: Any, unfinished: Unfinished) -> Step:
    from server.core import pg_namespace_types

    return _org_copy(
        ch,
        "loom.namespace_types",
        ("org", "namespace", "memory_type"),
        pg_namespace_types.COLUMNS,
        pg_namespace_types.copy_rows,
        partition=("org",),
    )


def _copy_org_retention(ch: Any, unfinished: Unfinished) -> Step:
    from server.core import pg_org_retention

    return _org_copy(
        ch, "loom.org_retention", ("org",), pg_org_retention.COLUMNS, pg_org_retention.copy_rows
    )


# The SQL surface's grants into their Postgres table (`server.insights.store.sql_access`);
# the ClickHouse table stays as it was. Refused while the scope view still reads that table.
COPY_SQL_ACCESS = "table_copied:sql_access"


def _copy_sql_access(ch: Any, unfinished: Unfinished) -> Step:
    """None is left out: no erasure saga reaches the table, which holds no memory content
    (`mode_steps.org_copy_step` says which orgs it skips)."""
    from server.erasure.store import org_deletions
    from server.insights.store import sql_access

    return sql_access.copy_step(ch, org_deletions.retired_orgs)


# The process heartbeat rows into their Postgres table (`server.core.pg_instances`), before
# the first beat; the KeeperMap stays as it was.
COPY_INSTANCES = "table_copied:instances"


def _copy_instances(ch: Any, unfinished: Unfinished) -> Step:
    """None is left out: the rows have no org, so no erasure reaches them."""
    from server.core import instances

    return instances.copy_step(ch)


def _records(ch: Any, unfinished: Unfinished) -> Step:
    from server.memory.app import records_boot

    return records_boot.heads_step(ch, unfinished)


def _record_fields(ch: Any, unfinished: Unfinished) -> Step:
    from server.memory.app import records_boot

    return records_boot.fields_step(ch, unfinished)


# The one-time steps of the first boot under the Postgres authority, in the order a boot runs
# them: each step's name and the function that makes its `mode_steps.Step` from the ClickHouse
# client and the scopes it leaves out, or its `mode_steps.Split` for a step every booting
# process runs in chunks, importing its plane's module itself. A CLI command that must not run
# before the copies refuses until each has passed (`server.cli._ch.check_mode_steps`). A step
# named `table_copied:<table>` copies the ClickHouse table <table>, which no server statement
# but org deletion's, and the erasure reclaim pass's `APPLY DELETED MASK`, which drops rows a
# delete already masked (such as the step's own), reads or writes once the step passed (the
# Postgres-mode integration runs check it, tests/integration/_moved_tables.py).
MODE_STEPS: dict[str, Callable[[Any, Unfinished], Step | Split]] = {
    "queue_carried:delete_version_checks": _carry_delete_version_checks,
    # The run-id claims Keeper holds, then the KeeperMap emptied.
    "run_claims_copied": _run_claims_copied,
    # Before the task copy, which reads from this head the spellings of the users of
    # unfinished erasures.
    COPY_NAMESPACES: _copy_namespaces,
    # The live tasks, then the lease KeeperMap emptied and the task stamps moved past
    # ClickHouse's.
    "tasks_copied": _tasks_copied,
    "queue_carried:knowledge_uploads": _carry_knowledge_uploads,
    # The learnings queue, whose ClickHouse rows stay.
    "learnings_copied": _learnings_copied,
    "heads_copied:knowledge_schema_checks": _knowledge_schema_checks,
    # The knowledge reports' heads, whose ClickHouse rows stay.
    "heads_copied:knowledge_reports": _knowledge_reports,
    # The corrections' heads, whose ClickHouse rows stay.
    "heads_copied:corrections": _corrections,
    # The document vector index state, before a worker's orphan sweep reads its method rows.
    "state_copied:chunk_vector_state": _copy_vector_state,
    "table_copied:auth_attempts": _copy_auth_attempts,
    # The sign-in state keys Keeper holds, then the KeeperMap emptied.
    "table_copied:oauth_signin_state": _copy_signin_state,
    # The deferred extraction requests, then the ClickHouse queue emptied.
    "queue_carried:memory_extraction_queue": _memory_extraction_queue,
    # The signing keys and the root's record, then the ClickHouse rows deleted.
    "table_copied:signing_keys": _copy_signing_keys,
    # The audit keys, then the ClickHouse rows deleted.
    "table_copied:audit_keys": _copy_audit_keys,
    # The live working-memory blocks; the ClickHouse table is kept.
    "heads_copied:working_memory": _working_memory,
    # The label sets and removal entries labelled writes stored; the ClickHouse rows stay.
    "heads_copied:label_sets": _label_sets,
    "heads_copied:label_removals": _label_removals,
    # The compiler-tier batches still to apply or to retry become `code_scip` jobs.
    "queue_carried:code_scip_batches": _code_scip_batches,
    # The tokens and bots, revoked and disabled ones too.
    "table_copied:service_accounts": _copy_service_accounts,
    "table_copied:machine_identities": _copy_machine_identities,
    # The invitations the ClickHouse TTL still keeps, a week past their expiry.
    "table_copied:namespace_invites": _copy_namespace_invites,
    COPY_CODE_REPOS: _copy_code_repos,
    # The live conflict-allowlist pairs; the ClickHouse table is kept.
    "heads_copied:conflict_allowlist": _conflict_allowlist,
    # Every unexpired revocation.
    "table_copied:revoked_tokens": _copy_revocations,
    # The live clients, refresh grants and owed revocations, then ClickHouse's partition of
    # refresh grants dropped.
    "table_copied:oauth_state": _copy_oauth_state,
    # Every SCIM user, deactivated and deleted ones too.
    "table_copied:scim_users": _copy_scim_users,
    # Every single sign-on link, unlinked ones too; the ClickHouse rows stay.
    "table_copied:sso_links": _copy_sso_links,
    # Every person's email alias, removed ones too; an open erasure deletes its person's
    # from the head when it resumes (pg_person_aliases.delete). The ClickHouse rows stay.
    "table_copied:person_aliases": _copy_person_aliases,
    "heads_copied:document_catalog": _document_catalog,
    "heads_copied:document_uploaders": _document_uploaders,
    # The text each document head held, kept for the restore horizon, then every head
    # stored without it.
    "texts_copied:knowledge_published": _copy_texts,
    # The active and abandoned projection failures, then the ClickHouse rows deleted but for
    # the unfinished erasures'.
    "queue_carried:memory_projection_failures": _memory_projection_failures,
    # The undelivered events of the last 3 days, then both ClickHouse tables emptied.
    "queue_carried:memory_webhook_outbox": _memory_webhook_outbox,
    # The undelivered watches of the last 30 days, then the ClickHouse table emptied.
    "queue_carried:code_coverage_watches": _code_coverage_watches,
    # Every namespace's and embedding space's calibration; the ClickHouse tables are kept.
    "table_copied:namespace_calibration_result": _namespace_calibrations,
    "table_copied:embedder_calibration": _embedder_calibrations,
    # The grants' rows into their Postgres head (`server.core.pg_grants`), which leaves the
    # ClickHouse rows frozen; the key is `pg_grants.STEP`.
    "head_copied:namespace_grants": _copy_grants,
    COPY_GROUPS: _copy_groups,
    COPY_COLLECTIONS: _copy_collections,
    COPY_OVERRIDES: _copy_overrides,
    COPY_PROVIDERS: _copy_providers,
    COPY_MODEL_CALLS: _copy_model_calls,
    COPY_TYPES: _copy_types,
    COPY_ORG_RETENTION: _copy_org_retention,
    COPY_SQL_ACCESS: _copy_sql_access,
    # Each source name's, push setup's, mirror's and exclusion list's newest row and each
    # pending retirement; the ClickHouse rows stay.
    "heads_copied:knowledge_sources": _knowledge_sources,
    "heads_copied:knowledge_source_push": _knowledge_source_push,
    "heads_copied:knowledge_mirrors": _knowledge_mirrors,
    "heads_copied:knowledge_source_retirements": _knowledge_source_retirements,
    "heads_copied:knowledge_source_exclusions": _knowledge_source_exclusions,
    # Each record schema name's newest row with its fields; the ClickHouse rows stay.
    "heads_copied:record_schemas": _record_schemas,
    # The active keyed records, then their field rows: the field rows' copy keeps those of
    # a record a head holds. The ClickHouse rows stay, the projection the heads publish to.
    "heads_copied:records": _records,
    "heads_copied:record_fields": _record_fields,
    # Each legal hold's newest row, recorded; the ClickHouse rows stay and serve every read.
    "heads_copied:legal_holds": _legal_holds,
    COPY_INSTANCES: _copy_instances,
    # Last: the shared copies' heads from loom.shared, then loom.shared rebuilt
    # unpartitioned.
    "shared_copy": _shared_copy,
    "shared_unpartition": _shared_unpartition,
}


async def carry_moved_queues(ch: Any) -> list[str]:
    """Under the Postgres authority, each step of `MODE_STEPS` that has not passed, before
    this process or a workers child it starts serves, or in `loom migrate` before any
    process serves: a step carries the rows still owed of a table this build moved to
    Postgres, and may then empty that table or leave its rows frozen. The erasure ledger's
    sagas not completed are read once and handed to each step, which leaves their scopes'
    rows out unless it orders itself against erasure another way or says why it copies
    them. Every open step is made before the first runs, so a step that refuses those
    scopes stops the boot before any step has copied or cleared a row. The names of the
    steps it ran: none under the ClickHouse authority."""
    from server.core import mode_steps, pg
    from server.core.ch import query_tag

    if not pg.enabled() or not MODE_STEPS:
        return []
    with query_tag("boot.mode_steps"):
        pending = await mode_steps.open_steps(list(MODE_STEPS))
        if not pending:
            return []
        from server.erasure.domain.scopes import unfinished
        from server.erasure.store import pg_ledger

        left_out = unfinished(await pg_ledger.uncompleted_scopes())
    steps: dict[str, Step | Split] = {}
    try:
        for name in pending:
            steps[name] = MODE_STEPS[name](ch, left_out)
        for name, step in steps.items():
            with query_tag(f"boot.{name}"):
                if isinstance(step, mode_steps.Split):
                    await mode_steps.run_split(name, step)
                else:
                    await mode_steps.run_once(name, step)
    except Exception as e:
        # Neither a driver's error nor a step's refusal names the step: the note does, in a
        # boot's traceback and in `loom migrate`'s error.
        e.add_note(f"the one-time step {name}")
        raise
    return pending


async def open_storage_authority() -> None:
    """A worker process's Postgres pool; the server process checked the rest."""
    from server.core import pg

    if pg.enabled():
        await pg.open_pool()


async def close_storage_authority() -> None:
    from server.core import pg, retirement

    gate = retirement.get_gate()
    if not (gate.role in ("server", "worker") and gate.closed):
        await pg.close_pool()


async def run_fenced_boot_migrations(
    ch: Any,
    migrate: Callable[[list[str]], int],
    *,
    enabled: bool,
    pending: Callable[[], list[str]],
) -> int:
    """`_fenced_boot_migrations`, then forget the schema state this process
    cached before it: a sibling worker may have applied the migrations while
    this one waited, and the no-op paths return without touching the ledger."""
    rc = await _fenced_boot_migrations(ch, migrate, enabled=enabled, pending=pending)
    if rc == 0:
        from server.core.schema.status import reset_cache

        reset_cache()
    return rc


def require_migrated(rc: int, failed: str) -> None:
    """Refuse to start after a failed boot migration, naming `failed`, the file the runner
    stopped on (`migrate.FAILED_MIGRATION`): its own line about that file can scroll out
    of a log tail."""
    if rc == 0:
        return
    at = f" at {failed}" if failed else ""
    raise RuntimeError(
        f"schema migrations failed on boot{at} (exit code {rc}); "
        "refusing to start workers against an inconsistent schema"
    )


async def _fenced_boot_migrations(
    ch: Any,
    migrate: Callable[[list[str]], int],
    *,
    enabled: bool,
    pending: Callable[[], list[str]],
) -> int:
    """Boot DDL must not race provider snapshot/publication on another process.

    The first install predates provider configuration and needs no provider
    fence. An unfinished transition permits same-schema restarts, not applying
    an upgrade's migrations to tables being replaced underneath it.
    """
    if not enabled:
        return run_boot_migrations_if_enabled(migrate, enabled=False, pending=pending)
    if not pending():
        # A no-op restart applies no migration and needs no provider Keeper lock.
        # In particular, never turn an advisory/fail-open ledger probe into
        # permission to invoke a migration runner that could apply changes.
        from server.core import pg

        if pg.enabled():
            # the code-link queue's view, when a ClickHouse restore brought it back or the
            # link worker failed to drop it: two reads, and the drop when it is due, whose
            # wait for the replicas is short (`link_queue_view.STEP_WAIT_S`)
            from server.core.schema.migrate import drop_link_queue_view

            await asyncio.to_thread(drop_link_queue_view)
        return 0
    from server.insights.app.provider_barrier import enroll_before_migrations

    # Refused before it enrolls, a boot leaves no participant behind to block the drain
    # its refusal asks for (a failed boot cannot certify its retirement). Enrolled
    # before the lock: a reconfiguration activated after the locked check waits for
    # this process, and a boot killed while holding the lock leaves a holder a takeover
    # can prove stopped. The migrations then run under the migrate lease alone. A boot
    # waits for the lock as long as for that lease: one web worker failing to start
    # stops the whole server (uvicorn).
    # ponytail: a change saved between the two checks still refuses after enrolling.
    if await _provider_configuration_exists(ch):
        await _admit(ch, discard_failed=False)
    await enroll_before_migrations(ch)
    async with migrations_fence(
        ch, wait_s=settings.boot_migrate_lease_wait_s, on_wait=_boot_waits_on
    ):
        pass
    return run_boot_migrations_if_enabled(migrate, enabled=True, pending=pending)


def _boot_waits_on(holder: str) -> None:
    logging.getLogger(__name__).warning(
        "the provider configuration lock is held by %s (one whose process "
        "ended: `loom provider-lock clear --holder %s`)",
        log_value(holder),
        log_value(holder),
    )


MIGRATIONS_REFUSED = (
    "A model change is pending: finish or discard it in Admin > Models on the build "
    "that started it, then apply the schema migrations"
)
DISCARDABLE = (
    "; a failed one that stopped before publication is discarded after the files with "
    "`loom migrate --discard-failed-model-change`"
)
# The steps before publication renames a live table: a change failed in one of them
# left the live tables as they were, so the files may change them and its copies go.
_BEFORE_PUBLICATION = ("drain", "snapshot", "rebuild", "verify")


@dataclass(frozen=True)
class Fenced:
    """The held lock, and the failed change the caller discards once its files ran."""

    lock: Lease
    discard: dict[str, Any] | None = None


def _before_publication(row: dict[str, Any]) -> bool:
    from server.insights.domain.provider_setup import failed_phase

    try:
        return row["state"] == "failed" and failed_phase(row) in _BEFORE_PUBLICATION
    except ValueError:
        return False


async def _provider_configuration_exists(ch: Any) -> bool:
    exists = await ch.query_one(
        "SELECT count() AS n FROM system.tables "
        "WHERE database=currentDatabase() AND name='provider_configuration'"
    )
    if exists is None or type(exists.get("n")) is not int or exists["n"] not in (0, 1):
        raise RuntimeError("Cannot establish provider configuration schema before migrations")
    return bool(exists["n"] == 1)


async def held_configurations(ch: Any) -> tuple[list[dict[str, Any]], bool]:
    """The model provider configurations, newest first, from the store that holds them
    now, and whether that is ClickHouse under the Postgres authority: until
    `COPY_PROVIDERS` has passed, the Postgres table holds none of them, so a saved or
    pending configuration would read as absent there."""
    from server.core import mode_steps, pg
    from server.core.ch import sequential_reads
    from server.insights.store import provider_configuration

    uncopied = pg.enabled() and bool(await mode_steps.open_steps([COPY_PROVIDERS]))
    # In order: a replica that has not seen a committed or pending row would answer as if
    # there were none.
    with sequential_reads():
        if uncopied:
            return await provider_configuration.clickhouse_configurations(ch), True
        return await provider_configuration.configurations(ch=ch), False


async def held_configuration_rows(ch: Any) -> list[dict[str, Any]]:
    """The rows of `held_configurations`; an empty list when there is no table or database
    yet, as before the first migrations nothing is saved. Any other failure is raised, for
    the caller to grade. The boot's embedder check before enrolling
    (`require_embedder_before_enrolling`) and `loom doctor` both read them."""
    from server.core.ch import BEFORE_MIGRATIONS_CODES
    from server.core.ch_errors import error_code

    try:
        rows, _ = await held_configurations(ch)
    except Exception as e:
        if error_code(e) in BEFORE_MIGRATIONS_CODES:
            return []
        raise
    return rows


async def _admit(ch: Any, *, discard_failed: bool) -> dict[str, Any] | None:
    """Refuse the files while a model change is pending; with `discard_failed`, return one
    that failed before publication for the caller to discard. Under Postgres, until
    `COPY_PROVIDERS` has passed, admit on the ClickHouse rows and copy them only once
    admitted."""
    from server.core import mode_steps
    from server.core.ch import query_tag
    from server.erasure.domain.scopes import Unfinished
    from server.insights.domain.provider_setup import pending_configuration

    rows, uncopied = await held_configurations(ch)
    pending = pending_configuration(rows)
    if pending is not None and not (discard_failed and _before_publication(pending)):
        raise RuntimeError(
            MIGRATIONS_REFUSED + (DISCARDABLE if _before_publication(pending) else "")
        )
    if uncopied:
        with query_tag(f"boot.{COPY_PROVIDERS}"):
            await mode_steps.run_once(COPY_PROVIDERS, _copy_providers(ch, Unfinished()))
    return pending


@asynccontextmanager
async def migrations_fence(
    ch: Any,
    *,
    wait_s: float,
    discard_failed: bool = False,
    on_wait: Callable[[str], None] | None = None,
) -> AsyncIterator[Fenced | None]:
    """Hold the provider configuration lock with no model change pending, so none can
    start or advance until the block ends; refuse while one is pending, failed included.
    A migration under a rebuild would change tables it is copying or has replaced, and a
    retry would publish a copy without the rows the migration wrote. `discard_failed`
    lets a change that failed before publication through, for the caller to discard
    under the same lock once the files ran: nothing can retry it in between. Yields
    None, holding nothing, on a database that predates provider configuration.
    `on_wait` hears each holder the lock waits on."""
    if not await _provider_configuration_exists(ch):
        yield None
        return
    from server.insights.store.provider_lock import configuration_lock

    async with configuration_lock(wait_s=wait_s, on_wait=on_wait) as lock:
        yield Fenced(lock, await _admit(ch, discard_failed=discard_failed))


# Boot tasks and loops nobody awaits. The loop holds only a weak reference to
# a task, so each is kept here until it finishes, and shutdown cancels what is
# still running before the ClickHouse client closes under it.
_BOOT_TASKS: set[asyncio.Task[Any]] = set()
# The background retry of the tracker namespaces a boot pass skipped.
_TRACKER_RETRY: asyncio.Task[Any] | None = None
_TRACKER_PASS = asyncio.Lock()


def _spawn_boot_task(coro: Coroutine[Any, Any, Any], *, name: str) -> None:
    register_deferred_task(_spawn_boot_loop(coro, name=name))


def _spawn_boot_loop(coro: Coroutine[Any, Any, Any], *, name: str) -> asyncio.Task[Any]:
    """A task that runs for the process's life: cancelled at shutdown, never
    registered as deferred, since a model transition's drain waits for those."""
    task = asyncio.get_running_loop().create_task(coro, name=name)
    from server.core.retirement import get_gate

    get_gate().track(task)
    _BOOT_TASKS.add(task)
    task.add_done_callback(_BOOT_TASKS.discard)
    return task


def cancel_boot_tasks() -> None:
    for task in list(_BOOT_TASKS):
        task.cancel()


# The first attempts of the boot loops, which boot awaits before serving.
_WARM: dict[str, asyncio.Event] = {}


def _warm_event(name: str) -> asyncio.Event:
    return _WARM.setdefault(name, asyncio.Event())


async def await_warm_up(timeout_s: float, names: tuple[str, ...]) -> list[str]:
    """Wait (at most `timeout_s` in all) for the first load attempt of each
    loop in `names`; returns the ones still pending. A load that failed or
    timed out does not fail boot: readiness stays false until it lands."""
    events = [_warm_event(n) for n in names]
    try:
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in events)), timeout=timeout_s)
    except TimeoutError:
        pass
    late = [n for n, e in zip(names, events, strict=True) if not e.is_set()]
    if late:
        logging.getLogger(__name__).warning(
            "boot warm-up: %s not loaded within %.0f s; not ready until they are",
            ", ".join(late),
            timeout_s,
        )
    return late


def start_tracker_sources_refresher(ch: Any) -> asyncio.Task[None]:
    """Every process — not only the leader — loads the
    self-service tracker registry at boot and keeps it within
    `tracker_sources_refresh_seconds`. The read statements resolve their
    namespace from this snapshot before any read (`TrackerSource.repos`,
    `_item_scope`), so a process that never refreshed would answer "not a
    configured tracker namespace" for every tracker added from the page. One
    small read a minute."""

    async def _loop() -> None:
        from server.core.ch import set_query_tag
        from server.tracker.app import registry_sources

        set_query_tag("tracker.sources_refresh")  # its own task: the tag stays in it
        try:
            await registry_sources.refresh_db_sources(force=True, ch=ch)
        finally:
            _warm_event("tracker_registry").set()
        from server.tracker.app import contract

        # Its own task, so a slow tracker never delays a refresh
        _spawn_boot_task(contract.warm_at_boot(), name="loom-tracker-warm")
        while True:
            await asyncio.sleep(max(5.0, float(settings.tracker_sources_refresh_seconds)))
            await registry_sources.refresh_db_sources()  # never raises; keeps the last snapshot

    return asyncio.create_task(_loop(), name="loom-tracker-sources-refresh")


async def probe_providers(ch: Any) -> None:
    """The providers' boot checks, once the process is ready to serve: the provider
    report, the vector capabilities and the similarity gates; none while the model work
    gate is closed."""
    from server.core.model_work_gate import get_model_work_gate
    from server.observability import roots

    if get_model_work_gate().closed:
        return
    # One unit of boot work, whose model calls belong to no request.
    with roots.background("provider_probe"):
        await provider_report()
        await probe_vector_capabilities(ch)
        await calibrate_similarity_gates()


async def provider_report() -> None:
    """What the two providers resolved to, said once at boot.

    One INFO line naming the LLM provider/model an unset
    LOOM_LLM_PROVIDER was inferred to and from what (silent when explicit),
    and one line per job its model settings keep from running. Then the
    embedder dim probe, which catches a LOOM_EMBEDDING_MODEL vs
    LOOM_EMBEDDING_DIM mismatch; when the probe fails, the width stays
    LOOM_EMBEDDING_DIM. Last, a warning per knowledge window setting past the
    embedder's limit, which its windows are cut at instead.
    """
    from server.embedding import embedder as _embedder_mod
    from server.llm.client import log_job_problems, log_llm_provider_resolution
    from server.settings import log_unknown_env_keys

    log_unknown_env_keys()
    log_llm_provider_resolution()
    log_job_problems()
    try:
        await _embedder_mod.probe_embedding_dim()
    except Exception as e:  # noqa: BLE001 — an unreachable embedder never fails boot
        logging.getLogger(__name__).warning(
            "embedding dim probe failed (%s); using settings.embedding_dim",
            e,
        )
    try:
        from server.knowledge.app import window_settings

        window_settings.warn_past_limit()
    except Exception as e:  # noqa: BLE001 — an embedder that cannot be built never fails boot
        logging.getLogger(__name__).warning("knowledge window settings not checked: %s", e)


async def probe_vector_capabilities(ch: Any) -> None:
    """What this ClickHouse supports for vector reads and inserts, probed once
    before the first search: the two-stage codec setting (whether reads carry
    `vector_search_use_quantized_codes`, which columns are coded and at which
    width, and which tables carry patch parts), the fact leg's patch-part
    reading (seeded so the first search does not wait on it and the gauge has
    a value). The codec state is read again:
    `connect()` probed it before the boot migrations created a fresh install's
    tables, and the write guards need their widths from the first request."""
    from server.core.vectors import codes_state, patch_parts

    await codes_state.ensure_probed(ch, reread=True)
    await patch_parts.probe_patch_parts(ch)


# The embedder the scalar similarity gates were tuned for.
_SCALAR_GATES_MODEL = "text-embedding-3-small"


async def calibrate_similarity_gates() -> None:
    """Derive the similarity gate thresholds from the embedder
    (`LOOM_ADAPTIVE_THRESHOLDS`, on by default). Off: warn when a real
    embedder other than the one the scalar gates were tuned for is in use,
    since those gates are then miscalibrated and recall can silently regress.
    Never fails boot; the scalar gates apply. On: adopt the shared
    calibration (probing only when none exists) and keep it refreshed."""
    from server.memory.app import embedder_calibration

    log = logging.getLogger("loom.boot")
    try:
        if settings.adaptive_thresholds:
            await embedder_calibration.adopt_or_probe()
            embedder_calibration.start_refresh_loop()
            return
        model = settings.embedding_model
        if "fake" not in model.lower() and model != _SCALAR_GATES_MODEL:
            log.warning(
                "LOOM_ADAPTIVE_THRESHOLDS is off and LOOM_EMBEDDING_MODEL=%s "
                "is not the model the scalar similarity gates were tuned for "
                "(%s). The hardcoded thresholds "
                "(memory_search_min_similarity, llm_rerank_skip_above, "
                "hyde/query-rewrite/abstain) are likely miscalibrated for "
                "this embedder — enable adaptive thresholds or re-bench and "
                "retune before serving production traffic.",
                model,
                _SCALAR_GATES_MODEL,
            )
    except Exception as e:  # noqa: BLE001 — calibration never fails boot; scalar gates apply
        log.warning("calibration failed (%s); falling back to scalar settings", e)


async def start_cell_state() -> list[asyncio.Task[None]]:
    """The workers child of a cell's process reads its cell's rows before its workers
    start, then on a timer; a failed read leaves it gated."""
    from server.core import cell, org_registry, pg_profile

    cell.set_operator_orgs(operator_orgs)
    if not cell.deployment_id():
        cell.set_deployment_id(await pg_profile.deployment_id())
    org_registry.hold()  # its workers judge orgs as the parent does
    await cell.refresh()
    _require_cell_scim_settings()
    return [cell.start_refresh_loop()]


async def start_cell_gate() -> list[asyncio.Task[None]]:
    """A server process under the Postgres authority (`cell.gated_by_state`) reads the
    deployment's cell state right after its storage authority opened and migrated,
    before its first heartbeat and its lease decision, then on a timer. A failed first
    read refuses the boot, as a failed Postgres open does, unless Postgres migrations are
    pending; later failures keep the last view. With LOOM_CELL set it also starts the
    router reader (`cell_router.start_reader`) and holds the org registry
    (`org_registry`)."""
    from server.core import cell, org_registry

    if not cell.gated_by_state():
        return []
    cell.expect_first_read()
    if settings.cell:
        org_registry.hold()  # loaded by the first read, before the process serves
    if not await cell.refresh() and not SKIPPED_PG_MIGRATIONS:
        raise RuntimeError(
            "refusing to start: the deployment's cell state could not be read "
            f"({cell.read_error()})"
        )
    # With Postgres migrations pending (LOOM_BOOT_MIGRATE off) the state tables may not
    # exist yet: the process boots, gated and unready until a read lands.
    _require_cell_scim_settings()
    loops = [cell.start_refresh_loop()]
    if settings.cell:
        from server.core import cell_router
        from server.observability import roots

        # What the heartbeat's `router` key reports, and what a new org's recording reads.
        # The reader's task copies this context: its router reads are plumbing and
        # export no span.
        with roots.untraced():
            loops.append(cell_router.start_reader())
    return loops


def _require_cell_scim_settings() -> None:
    from server.auth.scim_routes import require_scim_settings
    from server.core import cell

    require_scim_settings(
        settings.scim_token,
        settings.oauth_login_provider,
        settings.auth_actually_required(),
        cell_name=settings.cell,
        first=cell.first_identity(),
    )


async def ensure_default_namespace() -> None:
    """An auth-off deployment serves a single configured namespace: give it a
    loom.namespaces row now (and warn about data stranded in others) rather than on the
    first dashboard load, since the warning matters most to an operator who just changed
    LOOM_DEFAULT_NAMESPACE and is watching the boot log. Not while the cell gate keeps
    this process from writing (the row is also created lazily).
    `auth_actually_required`, not `auth_required`: single-user identity mode with
    auth_required=true is still an auth-off deployment."""
    from server.core import cell

    if settings.auth_actually_required() or cell.gate_reason():
        return
    from server.auth.default_namespace import ensure_default_namespace_cached

    await ensure_default_namespace_cached()
    await _warn_of_resting_protection()


async def _warn_of_resting_protection() -> None:
    """Say that the memory protection stored for these namespaces keeps nothing while the
    server requires no sign-in: no call can be told from a person's."""
    from server.memory.store import protected_reads

    log = logging.getLogger(__name__)
    named = 10  # not a setting: the namespaces the line names
    try:
        found = await protected_reads.namespaces_with_rule(named + 1)
    except Exception as e:  # noqa: BLE001 — a log line never fails the start
        log.warning("memory protection not read at start: %s", type(e).__name__)
        return
    if found:
        log.warning(
            "sign-in is off, so memory_protection keeps nothing in %s%s: any caller changes "
            "a pinned or verified memory there. It holds again once sign-in is required.",
            ", ".join(found[:named]),
            " and more" if len(found) > named else "",
        )


def start_probe_listener() -> Listener | None:
    """The probe listener (LOOM_CELL_PROBE_PORT), started by the web lifespan alone, after
    `require_storage_authority` has verified the deployment id (the port needs the
    Postgres authority). The workers child is no web process: outside a cell it holds no
    id, and would answer its share of the probes with none. It runs with or without
    LOOM_CELL, since prepare reads it before LOOM_CELL rolls out."""
    from server.core import cell_probe

    if not settings.cell_probe_port:
        return None
    return cell_probe.start_listener()


async def open_sealed_values() -> list[asyncio.Task[None]]:
    """Start the sealing root's refresh (`server.auth.sealing`), then load the active model
    configuration and refuse an embedder that cannot embed with it
    (`load_model_configuration`); the configuration is the first stored value a process
    opens: every read after this may unseal one. While this process does not hold the
    root, a configuration sealed under it holds model work until the refresh loop
    applies it, and the snapshots of stored values load those under it unopened until
    `reopen_sealed_snapshots` reads them again. The refresh's task, tracked by the
    process's retirement gate; none without a key manager's root."""
    from server.auth import sealing
    from server.core.retirement import get_gate

    sealing.on_unwrap(reopen_sealed_snapshots)
    task = await sealing.start_refresh_loop()
    await load_model_configuration()
    return [get_gate().track(task)] if task else []


async def reopen_sealed_snapshots() -> None:
    """Read again what a process holds opened from the stores, once the key manager
    unwraps the sealing root after a failure: the signing keys, the tracker sources'
    passwords and the repositories' tokens, each loaded unopened until then. Each read
    keeps its last snapshot on a failure."""
    from server.auth import keyring
    from server.code.app.index import repo_registry
    from server.tracker.app import registry_sources

    if keyring.loaded():  # a process that holds the keyring
        await keyring.refresh()
    await registry_sources.refresh_db_sources(force=True)
    await repo_registry.read_registry(whole=True)


async def start_token_snapshots() -> list[asyncio.Task[None]]:
    """The two snapshots a token or a stored authority is judged against, the revocation
    list and the signing keyring: each read once now, then on its cadence by the loop
    returned. A read that fails leaves its snapshot unread, its loop reads again, and
    what is judged against it refuses meanwhile. The serving process starts here
    (`start_token_state`), so does the workers child (`worker_main._start_services`),
    whose passes judge a stored registration and sign for themselves, and so does
    `loom knowledge sync` (`server.cli.knowledge`), whose pass judges a stored
    registration too."""
    from server.auth import keyring, revocation
    from server.core.ch import query_tag

    with query_tag("revocation.refresh"):
        await revocation.load_at_boot()
    with query_tag("auth.keyring_refresh"):
        await keyring.refresh()
    return [
        revocation.start_refresh_loop(settings.jwt_revocation_cache_ttl_seconds),
        keyring.start_refresh_loop(),
    ]


async def start_token_state() -> list[asyncio.Task[None]]:
    """Every process that verifies tokens holds the two token snapshots
    (`start_token_snapshots`) and adds what a request needs: the loader of its reads'
    label scope, installed first, and the grant watermark, read at boot and followed on
    its cadence. An issuer's keys are fetched at their first use
    (`server.auth.issuer_keys`)."""
    from server.auth import namespace_labels
    from server.core import grant_cache, pg, pg_listen
    from server.core.ch import query_tag
    from server.memory.app import run_reads

    namespace_labels.install(bot_of=run_reads.bot_family)
    snapshots = await start_token_snapshots()
    # Under Postgres the grant watermark is the cache generations' listener.
    if pg.enabled():
        await pg_listen.poll()
        watermark = pg_listen.start()
    else:
        with query_tag("grant_cache.poll"):
            await grant_cache.poll()
        watermark = grant_cache.start_poll_loop(settings.acl_watermark_poll_seconds)
    return [*snapshots, watermark]


# Set once the runtime overrides were adopted in this process (readiness).
_OVERRIDES_ADOPTED = False


async def adopt_runtime_overrides() -> None:
    """Read loom.runtime_overrides once and apply it: the rate-limit, latency-budget,
    setting, org-limit and org in-flight overrides."""
    from server.core import org_quota, runtime_overrides, settings_overrides, tenant_slots
    from server.core.ratelimit import get_limiter
    from server.observability.budgets import get_overrides

    snapshot = await runtime_overrides.load()
    get_limiter().adopt(snapshot)
    get_overrides().adopt(snapshot)
    settings_overrides.adopt(snapshot)
    org_quota.adopt(snapshot)
    tenant_slots.adopt(snapshot)


def start_health_snapshots() -> list[asyncio.Task[None]]:
    """The snapshots every serving process keeps for `/v1/health`: the extractor's
    hidden-text capabilities (none with no extractor configured), and the security
    canary's newest round, read each minute for Health and the canary's gauges."""
    from server.insights.app import security_canary
    from server.knowledge.app.extractors import capabilities_refresh_loop

    return [
        asyncio.create_task(capabilities_refresh_loop(), name="extractor-capabilities"),
        security_canary.start_refresh_loop(),
    ]


def start_transfer_scratch_sweep() -> asyncio.Task[None]:
    """Every process clears the instance transfer scratch a dead run left in its work dir,
    now and hourly: a bundle copy holds password hashes and high memories, and only the
    workers leader runs the passes that clear it too (`instance_jobs.clear_scratch`)."""

    async def _loop() -> None:
        from server.cli import instance_jobs

        while True:
            await instance_jobs.clear_scratch()
            await asyncio.sleep(3600)  # not a setting: a dead run's copy goes within the hour

    return asyncio.create_task(_loop(), name="loom-transfer-scratch")


def start_runtime_overrides() -> asyncio.Task[None]:
    """Every process adopts the deployment's runtime overrides
    (loom.runtime_overrides) now and on a timer."""

    async def _loop() -> None:
        global _OVERRIDES_ADOPTED
        from server.core.ch import set_query_tag

        set_query_tag("runtime_overrides.refresh")
        while True:
            try:
                await adopt_runtime_overrides()
                first = not _OVERRIDES_ADOPTED
                _OVERRIDES_ADOPTED = True
            except Exception as e:  # noqa: BLE001 — keep the overrides already adopted; retry
                logging.getLogger(__name__).warning("runtime overrides not adopted: %s", e)
                first = False
            finally:
                _warm_event("runtime_overrides").set()
            if first:
                _log_rerank_unmatched()
            await asyncio.sleep(max(1.0, float(settings.runtime_overrides_refresh_seconds)))

    return asyncio.create_task(_loop(), name="loom-runtime-overrides")


def _log_rerank_unmatched() -> None:
    """Log each rerank token or options entry, and each rerank default, that names no
    endpoint, once, after the first adopt: an override that completes the URL map logs
    nothing."""
    from server.settings import rerank_unmatched

    try:
        unmatched = rerank_unmatched(settings)
    except Exception as e:  # noqa: BLE001 — a diagnostic line never stops the overrides loop
        logging.getLogger(__name__).warning("rerank endpoint entries not checked: %s", e)
        return
    for sentence in unmatched:
        logging.getLogger(__name__).warning("%s", sentence)


def _overrides_ready() -> Any:
    from server.core import readiness

    return readiness.result(_OVERRIDES_ADOPTED, "runtime overrides not loaded")


async def _apply_retention_overrides(ch: Any) -> None:
    """LOOM_RETENTION_*_DAYS, applied by a process that became the leader
    after boot (the boot leader applies them in the lifespan)."""
    from server.core.model_work_gate import get_model_work_gate
    from server.storage import retention_overrides

    if get_model_work_gate().closed:
        return
    async with get_model_work_gate().admit():
        await retention_overrides.apply(settings, ch=ch, leader=bool(settings.deployment))


def start_mirror_loops() -> list[asyncio.Task[None]]:
    """Start this process's mirror loops: the warm-up and host loop, and on a workers pod
    in Postgres mode its code shard presence, which joins once the warm-up is done."""
    from server.code.app.index import mirrors, shards

    return [t for t in (mirrors.start_warmup(), shards.start_presence()) if t is not None]


def start_sharded_workers() -> bool:
    """On a workers pod that does not lead (`leader.runs_shards`), start the sharded
    workers (the code passes over the entries it owns and the source sync) and return
    True; False elsewhere."""
    from server.workers import leader as _leader
    from server.workers.supervisor import get_supervisor

    if not _leader.runs_shards():
        return False
    get_supervisor().start_all(sharded_only=True)
    return True


def start_lease_loop(lease: Any, supervisor: Any, ch: Any) -> asyncio.Task[None] | None:
    """In `auto` mode keep the supervisor lease: the workers start where it is
    acquired (another process's holder died or exited) and stop where it is
    lost. An `on` process that reads the cell state runs the loop too, with no lease:
    the cell's gate starts and stops the workers. Returns the loop task, or None
    otherwise."""
    from server.core import cell

    if lease.mode != "auto" and not (lease.mode == "on" and cell.gated_by_state()):
        return None
    from server.workers import leader as _leader

    def _on_acquired() -> None:
        # The leader's boot duties follow the lease.
        supervisor.start_all()
        # As at boot: only the deployment's leader registers them (an `on` process
        # outside LOOM_DEPLOYMENT is not one).
        if _leader.leads_deployment():
            _spawn_boot_task(register_tracker_namespaces(ch), name="loom-tracker-namespaces")
        _spawn_boot_task(_apply_retention_overrides(ch), name="loom-retention-overrides")
        publish_deployment_config(ch)

    async def _on_lost() -> None:
        drain_s = _leader.drain_timeout_s()
        if _leader.runs_shards():
            # A workers pod (in-process workers) keeps the sharded workers: the code passes
            # over its own entries and the source sync.
            await supervisor.stop_all(drain_timeout_s=drain_s, keep_sharded=True)
        else:
            await supervisor.stop_all(drain_timeout_s=drain_s)

    return asyncio.create_task(
        _leader.keep_lease(lease, _on_acquired, _on_lost), name="loom-supervisor-lease"
    )


async def drain_writes() -> None:
    """Every write still in flight lands before the ClickHouse client goes:
    the service-side tasks, then the drop ledger (last of the services: the
    side effects before it record their drops too), the events stream and
    the buffered write marks."""
    # A request cancelled by the shutdown left its Keeper release, its credential
    # put-back or a 'high' row's fence running: they land first, the fence's drop too.
    from server.core import shielded

    if left := await shielded.drain(timeout_s=5.0):
        logging.getLogger(__name__).warning("shutdown: writes left running: %s", ", ".join(left))
    # Restricted-access audit rows, op audit rows chDB writes in tasks and policy
    # decision rows (an enforced denial among them) still being written land first.
    from server.identity.app import policy_gate as _policy_gate
    from server.identity.app import restricted_access as _restricted_access
    from server.memory.app import drops
    from server.observability import audit as _audit

    await _restricted_access.drain(timeout_s=5.0)
    await _audit.drain(timeout_s=5.0)
    await _policy_gate.drain(timeout_s=5.0)
    # A write's projected side effects and the memory reads' telemetry
    # (exposure ledger, recall credit, trace log, verify mirror, ask credit).
    from server.memory.app import after_write as _after_write

    await _after_write.drain(timeout_s=10.0)
    # The point-write intents those follows finished, resolved in one flush.
    from server.memory.app import intent_marks as _intent_marks

    await _intent_marks.drain()
    # The ends of the graph projections just drained: one left pending holds every
    # walk of its namespace on every process for its full wait.
    from server.memory.app import graph_write_marks as _graph_marks

    await _graph_marks.drain(timeout_s=5.0)
    # Buffered usage labels (used / harm / acted), some recorded by the side
    # effects just drained.
    from server.memory.store import usage as _usage

    await _usage.drain(wait_s=5.0)
    # Coalesced blacklist hit counts.
    from server.memory.app import blacklist_guard as _blacklist

    await _blacklist.flush_hits()
    # Last of the services: the side effects above record their drops too.
    await drops.flush_drops()
    # In-flight events-stream writes finish before the client goes.
    from server.observability import events_stream as _events_stream

    await _events_stream.drain()
    # The buffered write marks land before the client goes.
    from server.core import namespace_write_marks as _marks

    await _marks.flush_now()


# --- readiness, drain and the workers process ---------------------------------

# Of the final cleanup's budget, what retirement leaves for the withdrawal and the
# client close.
_CLOSE_S = 2.0


async def leave_deployment(ch: Any, *, budget_s: float) -> None:
    """The last of a shutdown, under one deadline: retire the provider participant
    (settling cut-off writes while it retries), withdraw the carry acknowledgement,
    close the client. Past the deadline the acknowledgement and the participant row
    are left to expire, never waited on."""
    from server.core import rmt_carry
    from server.insights.app.provider_barrier import retire_at_shutdown

    deadline = time.monotonic() + budget_s
    await retire_at_shutdown(ch, budget_s=max(0.0, budget_s - _CLOSE_S))
    for step in (rmt_carry.withdraw, _disconnect):
        try:
            async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                await step(ch)
        except Exception as e:  # noqa: BLE001 — the process exits either way
            logging.getLogger(__name__).warning("shutdown: %s cut off (%s)", step.__name__, e)


async def _disconnect(ch: Any) -> None:
    from server.core.ch import disconnect_analyst_client, disconnect_content_shard_clients

    await ch.disconnect()
    await disconnect_analyst_client()
    await disconnect_content_shard_clients()


def _clickhouse_floor_check(ch: Any) -> Callable[[], Awaitable[Any]]:
    """The `clickhouse_floor` readiness check: unready while a replica below the floor
    serves, one downgraded or one that joined after boot. A read that fails or is slow
    keeps the last verdict, which starts as boot's preflight left it (admitted): an
    outage is the `clickhouse` gate's to report, and must not take every replica out
    of rotation at once."""
    from server.core import readiness
    from server.core.ch_errors import error_line
    from server.core.schema import preflight

    verdict = readiness.CheckResult(True)

    async def check() -> readiness.CheckResult:
        nonlocal verdict
        try:
            async with asyncio.timeout(settings.readiness_check_timeout_s / 2):
                version = await preflight.oldest_replica_version(ch)
        except Exception as e:  # noqa: BLE001 — an unread version keeps the last verdict
            logging.getLogger(__name__).info(
                "clickhouse floor check: version unread (%s)", error_line(e, 120)
            )
            return verdict
        refusal = preflight.floor_refusal(version)
        verdict = readiness.result(not refusal, refusal)
        return verdict

    return check


# The key the `keeper` readiness check reads. No lease takes this name: a point read of a
# key that does not exist still asks the Keeper.
KEEPER_PROBE_KEY = "readiness_probe"


def _keeper_check(ch: Any) -> Callable[[], Awaitable[Any]]:
    """The `keeper` readiness check: whether ClickHouse reaches its Keeper, by one
    KeeperMap point read. `SELECT 1` needs no Keeper, while every KeeperMap table does
    and, on replicated tables, so does every read sent with sequential consistency, the
    reads that admit a token among them. Any failure of the read fails the check, so it
    fails while ClickHouse itself does not answer too. The read's statement deadline is
    a readiness check's bound. The check is reported, so a probe takes its last answer
    while a read replaces it, and waits for the read only as the first probe of a process
    or of one probed less often than `readiness.REPORTED_LAG_S` (`readiness._reported`)."""
    from server.core import leases, readiness
    from server.core.ch import statement_timeout

    async def check() -> readiness.CheckResult:
        with statement_timeout(settings.readiness_check_timeout_s):
            await ch.query_one(leases.LOCK_HOLDER, {"name": KEEPER_PROBE_KEY})
        return readiness.CheckResult(True)

    return check


def register_readiness_checks(ch: Any) -> None:
    """The checks `/v1/health/ready` runs (server/core/readiness.py). Each
    module that keeps a piece of warm-up state owns its check; ClickHouse and
    the ledger are startup gates, read until they first pass."""
    from server.assistant.app import service as assistant_service
    from server.auth import keyring, revocation, sealing
    from server.code.app.index import audience_config, mirrors, repo_registry, sandbox
    from server.core import (
        deployment_config,
        grant_cache,
        label_scope,
        model_work_gate,
        pg_profile,
        readiness,
        restore_state,
    )
    from server.memory.app import embedder_calibration
    from server.tracker.app import registry_sources

    async def _clickhouse() -> readiness.CheckResult:
        row = await ch.query_one("SELECT 1 AS one")
        return readiness.result(bool(row and row.get("one") == 1), "SELECT 1 did not answer 1")

    async def _migrations() -> readiness.CheckResult:
        from server.core.schema.status import schema_status

        global SKIPPED_PG_MIGRATIONS
        if f"pg:{pg_profile.LEDGER_UNREADABLE}" in SKIPPED_PG_MIGRATIONS:
            # The boot could not read the ledger: read it again on each probe, as the
            # ClickHouse ledger is.
            SKIPPED_PG_MIGRATIONS = tuple(f"pg:{n}" for n in await pg_profile.pending_files())
        pending = SKIPPED_PENDING_MIGRATIONS
        if not pending:
            # A fresh read: the gate passes once, so only on a ledger read that succeeded.
            status = await schema_status(ttl_s=0)
            if "error" in status:
                return readiness.CheckResult(
                    False, f"migrations ledger unreadable: {status['error']}"
                )
            pending = tuple(status.get("pending") or ())
        pending += SKIPPED_PG_MIGRATIONS
        return readiness.result(not pending, "pending: " + ", ".join(map(str, pending)))

    readiness.register("clickhouse", _clickhouse, ttl_s=2.0, startup=True)
    readiness.register("migrations", _migrations, ttl_s=5.0, startup=True)
    readiness.register("clickhouse_floor", _clickhouse_floor_check(ch), ttl_s=300.0)
    readiness.register("revocation", revocation.readiness_check)
    readiness.register("keyring", keyring.readiness_check)
    readiness.register("sealing_root", sealing.readiness_check, startup=True)
    readiness.register("label_scope", label_scope.readiness_check)
    readiness.register("grant_watermark", grant_cache.readiness_check, required=False)
    readiness.register("tracker_registry", registry_sources.readiness_check)
    readiness.register("code_registry", repo_registry.readiness_check, required=False)
    readiness.register("code_audience_config", audience_config.readiness_check, required=False)
    readiness.register("runtime_overrides", _overrides_ready)
    readiness.register("calibration", embedder_calibration.readiness_check)
    readiness.register("config_drift", deployment_config.readiness_check)
    from server.core import cell, cell_triggers

    if cell.gated_by_state():
        readiness.register("cell", cell.readiness_check)
        if settings.cell:
            readiness.register("cell_marker", cell_triggers.readiness_check)
    readiness.register("sandbox", sandbox.readiness_check)
    # Reported, not required: a provider rebuild closes the gate on every
    # replica at once, and an LB with no ready backend would cut off the
    # /v1/admin/models routes that finish it (the middleware keeps them open).
    readiness.register("model_work_gate", model_work_gate.readiness_check, required=False)
    # Reported, not required: through a journal store outage every change is still served
    # and waits in the outbox, so no replica leaves rotation for it.
    from server.workers import governance_journal_health

    readiness.register(
        "governance_journal",
        governance_journal_health.readiness_check,
        required=False,
        ttl_s=15.0,
    )
    # Reported, not required: a restore that missed its recovery target leaves the
    # operator a checklist, and every replica serves meanwhile.
    readiness.register(restore_state.CHECK, restore_state.check, required=False, ttl_s=60.0)
    # Reported, not required: every replica shares the Keeper, so a required check would
    # take them all out of rotation at once, where each request can answer its own 503.
    readiness.register("keeper", _keeper_check(ch), required=False, ttl_s=5.0)
    # Only where an assistant is configured: a missing check means none is.
    if settings.assistant_enabled:
        readiness.register("assistant", assistant_service.readiness_check, required=False)
        readiness.register(
            "assistant_provider", assistant_service.provider_readiness_check, required=False
        )
    if settings.ready_requires_mirrors:
        readiness.register("mirrors", mirrors.readiness_check, ttl_s=5.0)


def install_drain_on_sigterm() -> bool:
    """Put a not-ready phase in front of uvicorn's stop. The first SIGTERM
    marks the process draining (`/v1/health/ready` answers 503, responses
    close their connection, and the lease loop stops the workers and gives
    the lease up: `server/workers/leader.py`); uvicorn gets the signal
    `LOOM_SHUTDOWN_READY_DELAY_S` later and only then closes the port. A
    second SIGTERM or a SIGINT stops at once. Installed only over the handler
    of a `uvicorn.Server` (not in the workers child, not under a test client)."""
    import signal
    import threading

    import uvicorn

    from server.core import readiness

    if threading.current_thread() is not threading.main_thread():
        return False
    prev = signal.getsignal(signal.SIGTERM)
    if not callable(prev) or not isinstance(getattr(prev, "__self__", None), uvicorn.Server):
        return False
    loop = asyncio.get_running_loop()
    delay = float(settings.shutdown_ready_delay_s)
    log = logging.getLogger("loom.boot")

    def _handler(sig: int, frame: Any) -> None:
        already = readiness.draining()
        readiness.begin_drain()
        if already or delay <= 0:
            prev(sig, frame)
            return
        log.info("SIGTERM: not ready; serving %.0f s more before stopping", delay)
        loop.call_soon_threadsafe(loop.call_later, delay, prev, sig, frame)

    signal.signal(signal.SIGTERM, _handler)
    return True


def _refuse_embedder(refused: EmbedderKeyMissing | EmbedderExtraMissing) -> NoReturn:
    """Logged first, so the reason heads the startup failure's traceback."""
    logging.getLogger(__name__).error("Embedder: %s", refused)
    raise refused


async def require_embedder_before_enrolling(ch: Any) -> None:
    """Raise, before this process enrolls as a provider participant, what the boot's step
    after enrolling (`load_model_configuration`) raises, where the environment's embedder
    cannot embed and the configurations (`held_configuration_rows`) tell that the served
    one cannot either: the environment's serves (nothing saved in Settings → Models & keys
    is committed, a reset to the environment's is, or there is no table or database yet),
    or the committed saved configuration's embedder cannot embed with the keys it holds and
    the environment's (`_saved_refusal`). A committed row the load refuses to start on
    raises its RuntimeError first (`provider_runtime.committed_setup`): an envelope that
    does not open, or a reset whose embedding settings differ from the environment's.
    The committed envelope may be sealed under a sealing root, which the key manager is
    asked to unwrap first (`sealing.unwrap_once`), a failure left uncounted so the boot's
    sealing refresh after enrolling asks again at once, unless the key manager did not
    answer within the bound, which counts. Return otherwise; rows that cannot be read,
    and an envelope sealed under a root this process does not hold, leave the refusal to
    `require_embedder`, which stays the authority: a configuration committed after this
    read decides there.
    Under the Postgres authority it reads Postgres before `require_storage_authority`, so
    it first refuses a Postgres that is not the deployment ClickHouse records, as
    `start_postgres` does: another deployment's configurations would decide the refusal.
    Under the ClickHouse authority it first refuses a ClickHouse that records another
    authority, as `require_storage_authority` does. Neither writes. Why it runs before
    enrolling: docs/architecture/llm-architecture.md#selection."""
    from server.auth import sealing
    from server.core import pg, pg_profile
    from server.core.error_summary import error_summary
    from server.core.secrets_at_rest import SealingUnavailable
    from server.embedding.embedder import served_refusal
    from server.insights.app.provider_runtime import committed_setup
    from server.insights.domain.provider_setup import committed_configuration

    if (refused := served_refusal()) is None:
        return
    await pg_profile.check_recorded_deployment(ch)
    try:
        if not pg.enabled():
            # Another authority's record refuses here, as `require_storage_authority` does
            # after the migrations: ClickHouse's rows are then a copy no server reads.
            await pg_profile.recorded_authority(ch)
        rows = await held_configuration_rows(ch)
    except pg.AuthorityMismatch:
        raise
    except Exception as e:  # noqa: BLE001 — rows that cannot be read leave the refusal to require_embedder
        logging.getLogger(__name__).warning(
            "embedder check before enrolling: saved configurations unread (%s); "
            "the check after enrolling decides",
            # Its type and code alone: a malformed DSN's error can quote its password.
            error_summary(e),
        )
        return
    active = committed_configuration(rows)
    if active is not None:
        if active["state"] != "environment":  # a reset opens no envelope
            await sealing.unwrap_once(backoff=False)
        try:
            # As the load: `committed_setup` raises where it refuses to start, and answers
            # None for a reset, where the environment's refusal stands.
            setup = committed_setup(active)
        except SealingUnavailable as e:
            logging.getLogger(__name__).warning(
                "embedder check before enrolling: the saved model configuration is sealed "
                "under a sealing root this process does not hold (%s); the check after "
                "enrolling decides",
                sealing.configuration_refusal() or e,
            )
            return
        if setup is not None:
            refused = _saved_refusal(setup)
    if refused is not None:
        _refuse_embedder(refused)


def _saved_refusal(setup: ProviderSetupInput) -> EmbedderKeyMissing | EmbedderExtraMissing | None:
    """What `require_embedder` raises once the committed saved configuration `setup`, opened
    from its envelope, loads, read as `loom doctor` reads it: its embedder graded over the
    keys it holds and then the environment's (`provider_runtime.setup_embedder`). None
    where that embedder embeds, and where the gateway check refuses the configuration: its
    keys are not installed then, model work is held and `require_embedder` lets the
    process start."""
    from server.embedding.embedder import embedder_refused
    from server.insights.app.provider_runtime import gateway_refusal, setup_embedder

    if gateway_refusal(setup):
        return None
    served = setup_embedder(setup)
    if served.reason is None:
        return None
    return embedder_refused(served.model, setup.embedding.provider, served.reason, served)


def require_embedder() -> None:
    """Refuse to start a process whose served embedder cannot embed (`served_refusal`),
    rather than serve with every embedding call failing. Runs once the saved model
    configuration is loaded, the first point its keys are known. In the server,
    `require_embedder_before_enrolling` has refused before enrolling where the
    configurations it read tell the same refusal.

    Skipped while the gateway check refuses the committed configuration: its keys are
    not installed, model work is held until a replacement is saved, so nothing embeds,
    and the process has to start for the dashboard that saves the replacement. Skipped
    too while the committed configuration is sealed under a sealing root this process does
    not hold (`provider_runtime.sealed_configuration_held`): its embedder is not
    known, and model work is held until the refresh loop opens and applies it."""
    from server.embedding.embedder import served_refusal
    from server.insights.app.provider_runtime import (
        refused_configuration,
        sealed_configuration_held,
        sealed_configuration_unread,
    )

    if refusal := refused_configuration(hosts=True):  # the operator's log names the host
        logging.getLogger(__name__).warning(
            "Embedder not checked: model work is held, as the saved model configuration "
            "is not applied: %s",
            refusal,
        )
        return
    if sealed_configuration_held():
        logging.getLogger(__name__).warning(
            "Embedder not checked: model work is held while the saved model configuration "
            "is sealed under a sealing root this process does not hold (%s)",
            sealed_configuration_unread(),
        )
        return
    if (refused := served_refusal()) is not None:
        _refuse_embedder(refused)


async def load_model_configuration() -> None:
    """Install the model configuration that serves (`load_active_configuration`), then
    refuse an embedder that cannot embed with it (`require_embedder`). The server's
    lifespan and the workers child run it through `open_sealed_values`, before they take or
    follow the workers lease; a configuration sealed under a root this process does not
    hold holds model work instead of raising (`hold_sealed`)."""
    from server.insights.app.provider_runtime import load_active_configuration

    await load_active_configuration(hold_sealed=True)
    require_embedder()


def start_configuration_refresh() -> asyncio.Task[None]:
    """Every process re-reads the saved model configuration on a timer (`refresh_loop`)."""
    from server.insights.app.provider_runtime import refresh_loop

    return asyncio.create_task(refresh_loop(), name="provider-configuration-refresh")


def build_embedder() -> None:
    """Build the process's embedder before the startup heap freeze: it lives until exit, and
    the local one imports its inference runtime as it is built. On a failure its next use
    builds it again and raises."""
    from server.embedding.embedder import get_embedder

    try:
        get_embedder()
    except Exception:  # noqa: BLE001 — its next use raises it again; boot goes on
        pass


def freeze_startup_heap() -> None:
    """Collect, then freeze what is left: startup's objects live until exit, so later full
    collections need not walk them. Collecting first keeps startup's garbage out of the
    frozen set, where nothing would free it. Called once the workers are built (their
    modules live until exit too) and before any has run, so no pass's state is frozen."""
    gc.collect()
    gc.freeze()
