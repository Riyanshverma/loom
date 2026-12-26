"""Show the operator's provision and current approval to a collection administrator.

A page lists, in (worker_id, profile_digest) order after the cursor, the profiles the
routes file provisions for the org and the collection's active approvals of profiles it
no longer provisions, which the administrator can then revoke. The cursor is the last
key shown; a next page exists exactly when either list holds a key past it. Each profile
shows what its spec is proven to do from the collection's own sources (`worker_spec`).
When the reports cannot be read, the page lists every profile without a summary, and
the answer's `degraded` names `spec_unread`: the summary is advice, and the list is where an
administrator finds an approval to revoke."""

from uuid import UUID

from server.auth.context import current_auth
from server.core.diagnostics import private_work
from server.knowledge.api.models_worker_setup import (
    WorkerProfileChoice,
    WorkerProfileCursor,
    WorkerProfileFields,
    WorkerProfilesInput,
    WorkerProfilesOutput,
    WorkerSpecSummary,
)
from server.knowledge.app.mcp_worker_approval import (
    WorkerSetupRefused,
    require_worker_setup_admin,
)
from server.knowledge.app.mcp_worker_routes import ProfileKey, WorkerProfile, WorkerRoutes
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.app.worker_spec import spec_summaries
from server.knowledge.store import pg_mcp_worker_approvals as approvals
from server.observability import degradations

_OP = "knowledge.source.worker_profiles"

type _Provisioned = dict[ProfileKey, tuple[WorkerProfile, bool]]
type _Stored = dict[ProfileKey, approvals.WorkerApproval]


async def handle_worker_profiles(input: WorkerProfilesInput) -> WorkerProfilesOutput:
    with private_work():
        auth = current_auth()
        if auth is None:
            return WorkerProfilesOutput(status="denied")
        try:
            subject = await require_worker_setup_admin(auth, input.org, input.namespace)
            # Routes run only under the Postgres authority, fixed for the process, so they
            # alone say whether approvals can be read.
            routes = current_routes()
            if routes is None:
                return WorkerProfilesOutput(status="unavailable")
            provisioned, stored, more = await _read(input, routes)
            digests = {digest for _, digest in provisioned.keys() | stored.keys()}
            try:
                specs = await spec_summaries(input.org, input.namespace, digests)
            except Exception as e:  # noqa: BLE001 — the profile list must not fail on the advisory spec read
                degradations.partial(_OP, "spec_unread", e)
                specs = {}
            # The approvals read may outlast a revocation or the source worker runtime
            # stopping: answer only what the caller could still read when it ended.
            if await require_worker_setup_admin(auth, input.org, input.namespace) != subject:
                return WorkerProfilesOutput(status="denied")
            if current_routes() is not routes:
                return WorkerProfilesOutput(status="unavailable")
        except WorkerSetupRefused:
            return WorkerProfilesOutput(status="denied")
    return _page(provisioned, stored, more, limit=input.limit, specs=specs)


async def _read(
    input: WorkerProfilesInput, routes: WorkerRoutes
) -> tuple[_Provisioned, _Stored, bool]:
    after = (input.after.worker_id, input.after.profile_digest) if input.after else None
    items, more = routes.provisioned_page(input.org, after=after, limit=input.limit)
    provisioned = {
        (worker, profile.digest): (profile, enrolls) for worker, profile, enrolls in items
    }
    stored = await approvals.page_after(
        input.org, input.namespace, after=after, provisioned=tuple(provisioned), limit=input.limit
    )
    return provisioned, stored, more


def _page(
    provisioned: _Provisioned,
    stored: _Stored,
    more_provisioned: bool,
    *,
    limit: int,
    specs: dict[str, WorkerSpecSummary],
) -> WorkerProfilesOutput:
    """Both lists hold every key of theirs up to the first `limit` after the cursor, so the
    first `limit` of their union is exactly the next page."""
    keys = sorted(provisioned.keys() | stored.keys())
    shown = keys[:limit]
    last = shown[-1] if shown and (len(keys) > limit or more_provisioned) else None
    return WorkerProfilesOutput(
        status="ok",
        profiles=[
            _choice(key, provisioned.get(key), stored.get(key), specs.get(key[1])) for key in shown
        ],
        next_page=WorkerProfileCursor(worker_id=last[0], profile_digest=last[1]) if last else None,
    )


def _choice(
    key: tuple[UUID, str],
    provision: tuple[WorkerProfile, bool] | None,
    approval: approvals.WorkerApproval | None,
    spec: WorkerSpecSummary | None,
) -> WorkerProfileChoice:
    """An approval shows only what the current provision still allows of it; one of a
    profile the operator removed shows its generation, to revoke it with. `spec` is what
    the profile's spec is proven to do in the collection, None when nothing there says."""
    profile, enrolls = provision if provision is not None else (None, False)
    modes = profile.modes if profile is not None else frozenset()
    approved = approval.modes if approval is not None and approval.active else 0
    provisioned = [mode for mode in approvals.MODE_BITS if mode in modes]
    approved_modes = [mode for mode in provisioned if approved & approvals.MODE_BITS[mode]]
    team = profile is not None and profile.team_access
    stated = profile.fields if profile is not None else None
    return WorkerProfileChoice(
        worker_id=key[0],
        profile_digest=key[1],
        provisioned_modes=provisioned,
        approved_modes=approved_modes,
        provisioned_team_access=team,
        approved_team_access=bool(approved_modes and approval and approval.team_access and team),
        enrollment_configured=enrolls,
        approval_active=approval is not None and approval.active,
        approval_generation=str(approval.generation) if approval is not None else "0",
        fields=WorkerProfileFields(keep=list(stated.keep), redact=list(stated.redact))
        if stated is not None
        else None,
        spec=spec,
    )
