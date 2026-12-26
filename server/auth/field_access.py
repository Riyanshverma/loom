"""The field classes the current request reads unmasked on a namespace
(docs/architecture/sharing.md, Field classes).

An admin of the namespace by the gate reads every class: a platform or org admin, the owner
of a personal collection, a namespace admin whose token's claim does not cap it. Anyone
else reads the classes its grants list there. A read that answers for several parties (the
bot a person's read runs through, the trusted caller that carries a call for another
subject, a narrowed audience) shows only the classes every one of them reads, an admin's
read too. A delegated token reads its creator's classes, as the gate reads its creator's
role. A token's claim never adds a class. A grant map that cannot be read raises, so the
read refuses rather than serve a classed value, and so does a party's role on a collection,
which is read from the grant maps. Off a collection a role that cannot be read, the
caller's or another party's, is no admin's: the read shows the classes the grants list and
never every class.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from server.auth import authz, machines, reach, sharing
from server.auth.context import current_auth
from server.auth.gateway import is_end_user
from server.auth.service_accounts import inheriting_creator
from server.core import grant_cache, principals
from server.core.ch import get_client
from server.core.field_classes import EVERY, FIELD_CLASSES_MIGRATION, Held
from server.core.principals import SERVICE_ACCOUNT
from server.operations.base import Role

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo


async def held(org: str, namespace: str) -> Held:
    """The field classes the current request reads unmasked on `namespace`."""
    auth = current_auth()
    if auth is None:
        return EVERY  # auth off, or the server's own work
    # A verdict that could not be verified (None) is no admin.
    if await authz.row_reach(org, namespace, Role.ADMIN):
        out = EVERY
    else:
        out = Held(False, await _listed(auth, org, namespace))
    bound = reach.current()
    # The trusted caller is read from the token, so it is a party with no reach bound too.
    for party in _through(auth, bound.bot if bound else ""):
        out = out.meet(await _party(org, namespace, party))
    if bound is not None and bound.narrowed:
        out = out.meet(await _audience(org, namespace, bound.audience))
    return out


def _through(auth: AuthInfo, bot: str) -> list[str]:
    """The other parties the request runs through, each as the subject its grants are
    read under: the bot the reach names (`agents.bot_of`), and the trusted caller acting
    for the subject (`gateway.effective_auth`) by its own subject, whatever its form and
    that of the one it acts for, and by its bot's when it is an agent of one. Never the
    token's own subject or creator. An end user's issuer signs the token, holds no
    grant and is no party."""
    caller = "" if is_end_user(auth) else auth.impersonated_by
    bots = (bot, principals.bot_of(caller))
    found = [*(machines.subject(b) for b in bots if b), caller]
    return [p for p in dict.fromkeys(found) if p and p not in (auth.subject, auth.creator)]


async def require_rollout(*, cached: bool = False) -> None:
    """Refuse a write that sets a field class, 503 `rollout_incomplete`, until every live
    replica runs the migration that adds the grant column: an older build would serve
    the class's values in clear and drop the classes of the grants it writes. `cached`
    takes this process's answer of the last `instances.FLEET_CACHE_S`, for a check that an
    uncached one repeats before the write."""
    if cached:
        await machines.require_fleet_cached(FIELD_CLASSES_MIGRATION)
    else:
        await machines.require_fleet(get_client(), FIELD_CLASSES_MIGRATION)


async def _listed(auth: AuthInfo, org: str, namespace: str) -> frozenset[str]:
    """The classes the token's own grants list there: on a collection those of every
    principal it holds, no more than its creator's; elsewhere its creator's for a delegated
    token, whose own grants do not widen it, else its subject's."""
    if sharing.is_collection(namespace):
        found = await sharing.granted_classes(org, await sharing.principals(auth, org), namespace)
        if auth.creator:
            found &= await sharing.granted_classes_of(org, auth.creator, namespace)
        return found
    return await _plain(org, namespace, auth.creator or auth.subject)


async def _party(org: str, namespace: str, subject: str) -> Held:
    """Another party of the read: every class where it holds admin through its grants
    alone, else the classes they list. Off a collection a role that could not be read is
    no admin's (`authz.subject_grant_role` answers None and notes it); on a collection the
    failed read raises."""
    if await authz.subject_grant_role(org, namespace, subject) == Role.ADMIN:
        return EVERY
    if sharing.is_collection(namespace):
        return Held(False, await sharing.granted_classes_of(org, subject, namespace))
    return Held(False, await _plain(org, namespace, subject))


async def _audience(org: str, namespace: str, audience: reach.Audience) -> Held:
    """A person audience reads as that person. A group, everyone or the public reads the
    classes the grants of its principals list, and never every class: the gate reads such
    an audience as a viewer at most (`reach.audience_role`)."""
    if audience.kind == "user":
        return await _party(org, namespace, audience.name)
    return Held(False, await sharing.granted_classes(org, audience.principals(), namespace))


async def _plain(org: str, namespace: str, subject: str) -> frozenset[str]:
    """`subject`'s classes on a namespace that is not a collection: its live grant's there,
    else, for a service account with none, those of the creator it inherits from, as the
    gate reads its role."""
    found = await grant_cache.grant_map(org, subject)
    if found.rank(namespace) or not subject.startswith(SERVICE_ACCOUNT):
        return found.classes_on(namespace)
    creator = await inheriting_creator(org, subject)
    if creator is None:
        return frozenset()
    return (await grant_cache.grant_map(org, creator)).classes_on(namespace)
