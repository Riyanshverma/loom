"""Whether a copy rule may run with nobody present.

A consent to a schedule outlives the request that gave it, and a run with nobody
present has no token. What is left of the owner's authority is the owner's grants, the
revocation list and the directory, so `standing` decides the owner's reach of both
namespaces from those alone, by the caller's own check a request takes
(`authz.claims_reach`). It reads no token and no request state, and keeps no answer.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Literal

from clickhouse_connect.driver.exceptions import ClickHouseError

from server.auth import aliases, authz, login, revocation
from server.auth.directory import ClassificationUnavailable, directory
from server.auth.jwt import AuthorizationClaims
from server.core.ch import own_write_reads
from server.core.datetimes import as_aware_utc
from server.core.errors import LoomServerError
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

Standing = Literal["ok", "restricted", "owner_revoked", "owner_lost_access", "unverified"]


async def standing(
    org: str, owner: str, source: str, destination: str, consented_at: datetime
) -> Standing:
    """The first of these that holds, for the rule `owner` consented to at
    `consented_at`:

    - `unverified`: sign-in is not required here, so nothing vouches for a person, or a
      read the decision needs failed. Never a refusal that names a cause.
    - `restricted`: the source or the destination is restricted. A restricted namespace
      opens only to a token that names it or the person's own sign-in, and a run with
      nobody present has neither, so this is decided before any grant is read. A source
      with a default label stands as any other: a copy out of it carries the label.
    - `owner_revoked`: the owner, under any verified spelling, is revoked outright or
      cut off after the consent, or is deactivated in the directory.
    - `owner_lost_access`: the owner's grants, read past every cache, give less than
      viewer on the source or writer on the destination.
    - `ok`."""
    if not settings.auth_actually_required():
        return "unverified"
    try:
        return await _decided(org, owner, source, destination, consented_at)
    except (
        ClassificationUnavailable,
        login.SignInUnavailable,
        LoomServerError,
        ClickHouseError,  # a server error, which the client raises as the driver gave it
    ) as e:
        log.warning(
            "copy rule standing: a read failed (%s); the owner's access is unverified",
            type(e).__name__,
        )
        return "unverified"


async def _decided(
    org: str, owner: str, source: str, destination: str, consented_at: datetime
) -> Standing:
    for namespace in (source, destination):
        if await directory().is_restricted(org, namespace):
            return "restricted"
    issued_at = int(as_aware_utc(consented_at).timestamp())
    # No namespace and no role: nothing a token carries admits these claims.
    claims = AuthorizationClaims(
        subject=owner,
        org=org,
        namespaces=(),
        roles=(),
        is_service_account=False,
        issued_at=issued_at,
    )
    spellings = await aliases.verified_spellings(org, owner)
    if await revocation.subjects_revoked(spellings, issued_at=issued_at, org=org):
        return "owner_revoked"
    try:
        await authz.check_acted_for(claims, org)
    except authz.ActedForRefused:
        return "owner_revoked"
    # Past this process's cache: the grant read asks for the owner's spellings again.
    aliases.invalidate(org, spellings)
    with own_write_reads():
        for namespace, role in ((source, Role.VIEWER), (destination, Role.WRITER)):
            reach = await authz.claims_reach(claims, org, namespace, role)
            if not reach:
                return "unverified" if reach is None else "owner_lost_access"
    return "ok"
