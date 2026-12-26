"""The field classes a request reads unmasked: every one for an admin of the namespace,
else those its grants list, and for either no more than any other party of the read
reads."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from server.auth import authz, field_access, gateway, reach, service_accounts, sharing
from server.auth.bot_flags import BotFlags
from server.auth.jwt import AuthInfo
from server.core import grant_cache
from server.core.field_classes import EVERY, Held
from server.core.principals import bot_of
from server.operations.base import Role, grant_rank, rank_role
from server.settings import settings
from tests.unit.audience_forms import FORMS, gate_reach
from tests.unit.principals import acting_as, principal

ORG, NS = "acme", "support"
# The tree's two reads the `world` fixture stands in for.
_ROW_REACH, _SUBJECT_GRANT_ROLE = authz.row_reach, authz.subject_grant_role
# A person reading for themselves: the audience is the person the request reads as.
PERSON = reach.Reach(
    org=ORG, person="u1", audience=reach.Audience("user", name="u1", sent="user:u1")
)


class _World:
    def __init__(self) -> None:
        self.admin: bool | None = False  # None: the gate could not verify the verdict
        # subject -> namespace -> (rank, classes)
        self.grants: dict[str, dict[str, tuple[int, frozenset[str]]]] = {}
        self.bound: reach.Reach | None = None
        self.creators: dict[str, str] = {}
        self.collection: dict[str, frozenset[str]] = {}  # principal -> classes there
        self.asked: list[str] = []  # each subject whose grants or grant role were read

    def grant(self, subject: str, *classes: str, rank: int = 1, ns: str = NS) -> None:
        self.grants.setdefault(subject, {})[ns] = (rank, frozenset(classes))


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def row_reach(org: str, namespace: str, role: Role) -> bool | None:
        return w.admin

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        w.asked.append(subject)
        held = w.grants.get(subject, {})
        return grant_cache.GrantMap(
            ranks={ns: rank for ns, (rank, _) in held.items()},
            classes={ns: c for ns, (_, c) in held.items() if c},
        )

    async def subject_grant_role(org: str, namespace: str, subject: str) -> Role | None:
        w.asked.append(subject)
        return None

    async def inheriting_creator(org: str, subject: str) -> str | None:
        return w.creators.get(subject)

    async def granted_classes(org: str, subjects: Any, namespace: str) -> frozenset[str]:
        found: frozenset[str] = frozenset()
        for s in subjects:
            found |= w.collection.get(s, frozenset())
        return found

    async def principals(auth: Any, org: str) -> list[str]:
        return [auth.subject, "everyone"]

    async def groups_of(org: str, subject: str) -> list[str]:
        return []

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(authz, "subject_grant_role", subject_grant_role)
    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(field_access, "inheriting_creator", inheriting_creator)
    monkeypatch.setattr(reach, "current", lambda: w.bound)
    monkeypatch.setattr(sharing, "granted_classes", granted_classes)
    monkeypatch.setattr(sharing, "principals", principals)
    monkeypatch.setattr(sharing, "groups_of", groups_of)
    return w


async def test_an_admin_of_the_namespace_reads_every_class(world: _World) -> None:
    world.admin = True
    with acting_as(principal("viewer", subject="jdoe")):
        assert await field_access.held(ORG, NS) == EVERY


async def test_the_servers_own_work_reads_every_class(world: _World) -> None:
    with acting_as(None):
        assert await field_access.held(ORG, NS) == EVERY


async def test_a_member_reads_the_classes_its_grant_lists(world: _World) -> None:
    world.grant("jdoe", "contact")
    with acting_as(principal("viewer", subject="jdoe")):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))
        assert await field_access.held(ORG, "other") == Held(False, frozenset())


async def test_a_delegated_token_reads_its_creators_classes_not_its_own(world: _World) -> None:
    world.grant("sa:bot", "contact", "customer_id")
    world.grant("jdoe", "customer_id")
    with acting_as(principal("viewer", subject="sa:bot", creator="jdoe")):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"customer_id"}))


async def test_a_service_account_with_no_grant_reads_the_creator_it_inherits_from(
    world: _World,
) -> None:
    world.grant("jdoe", "contact")
    world.creators["sa:ci"] = "jdoe"
    with acting_as(principal("viewer", subject="sa:ci")):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_a_read_through_a_bot_shows_only_what_the_bot_reads_too(world: _World) -> None:
    world.grant("jdoe", "contact", "customer_id")
    world.grant("sa:helper", "contact")
    auth = principal("viewer", subject="jdoe", impersonated_by="sa:helper")
    world.bound = reach.for_token(auth, ORG)
    assert world.bound.bot == "helper"  # the reach names the bot, not its subject
    with acting_as(auth):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_a_bots_own_token_reads_the_classes_its_grant_lists(world: _World) -> None:
    world.grant("sa:helper", "contact")
    auth = principal("viewer", subject="sa:helper")
    world.bound = reach.for_token(auth, ORG)
    with acting_as(auth):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_an_agent_of_a_bot_reads_only_what_the_bot_reads_too(world: _World) -> None:
    world.grant("sa:helper:triage", "contact", "customer_id")
    world.grant("sa:helper", "customer_id")
    auth = principal("viewer", subject="sa:helper:triage")
    world.bound = reach.for_token(auth, ORG)
    with acting_as(auth):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"customer_id"}))


async def test_a_bot_holding_a_persons_delegation_reads_what_both_read(world: _World) -> None:
    world.grant("jdoe", "contact", "customer_id")
    world.grant("sa:helper", "contact", "security_posture")
    auth = principal("viewer", subject="jdoe", act="sa:helper")
    world.bound = reach.for_token(auth, ORG)
    assert world.bound.mode == "delegated"
    with acting_as(auth):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_a_narrowed_audience_shows_only_what_its_principals_read(world: _World) -> None:
    world.grant("jdoe", "contact", "customer_id")
    world.collection["group:eng"] = frozenset({"customer_id"})
    world.bound = reach.Reach(ORG, audience=reach.Audience("group", "eng", "group:eng"))
    with acting_as(principal("viewer", subject="jdoe")):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"customer_id"}))


async def test_a_collection_reads_the_classes_of_every_principal_the_token_holds(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sharing, "is_collection", lambda ns: True)
    world.collection = {"jdoe": frozenset({"contact"}), "everyone": frozenset({"customer_id"})}
    with acting_as(principal("viewer", subject="jdoe")):
        assert await field_access.held(ORG, "col-x") == Held(
            False, frozenset({"contact", "customer_id"})
        )


async def test_a_grant_map_that_cannot_be_read_refuses_the_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(org: str, subject: str) -> grant_cache.GrantMap:
        raise ConnectionError("down")

    monkeypatch.setattr(grant_cache, "grant_map", down)
    with acting_as(principal("viewer", subject="jdoe")), pytest.raises(ConnectionError):
        await field_access.held(ORG, NS)


async def test_an_admin_verdict_that_could_not_be_verified_is_no_admin(world: _World) -> None:
    world.admin = None
    world.grant("jdoe", "contact")
    with acting_as(principal("viewer", subject="jdoe")):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_a_token_capped_below_admin_reads_only_the_classes_its_admin_grant_lists(
    world: _World,
) -> None:
    """The gate says the token is no admin (its claim caps it); the grant row says admin.
    The classes come from the grant, never from re-deriving admin from it."""
    world.grant("jdoe", "contact", rank=int(Role.ADMIN))
    with acting_as(principal("viewer", subject="jdoe")):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_a_person_audience_shows_only_what_that_person_reads(world: _World) -> None:
    world.grant("jdoe", "contact", "customer_id")
    world.grant("ann", "customer_id")
    world.bound = reach.Reach(ORG, audience=reach.Audience("user", "ann", "user:ann"))
    with acting_as(principal("viewer", subject="jdoe")):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"customer_id"}))


async def test_a_public_audience_shows_no_class(world: _World) -> None:
    world.grant("jdoe", "contact", "customer_id")
    world.bound = reach.Reach(ORG, audience=reach.Audience("public", "", "public"))
    with acting_as(principal("viewer", subject="jdoe")):
        assert await field_access.held(ORG, NS) == Held(False, frozenset())


# ── An admin of the namespace is one party of the read ───────────────────────


@pytest.mark.parametrize("form", FORMS)
async def test_an_admins_read_narrowed_to_an_audience_shows_only_what_the_audience_reads(
    world: _World, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    """Fails when an admin's read narrowed to a group reads a class the grants of the
    group's principals do not list, for any way a request names its audience."""
    world.admin = True
    world.collection["group:g"] = frozenset({"customer_id"})
    auth, bound = await gate_reach(monkeypatch, "knowledge.get", form, "viewer", org=ORG)
    assert bound.narrowed and bound.audience.sent == "group:g"
    world.bound = bound
    with acting_as(auth):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"customer_id"}))


@pytest.mark.parametrize("audience", ["group:g", "everyone", "public"])
async def test_an_admins_read_for_a_group_everyone_or_the_public_shows_no_class_they_lack(
    world: _World, audience: str
) -> None:
    """Fails when an admin's read for an audience whose grants list no class reads one."""
    world.admin = True
    world.bound = reach.Reach(ORG, audience=reach.parse_audience(audience))
    with acting_as(principal("viewer", subject="u1", service_account=False)):
        assert await field_access.held(ORG, NS) == Held(False, frozenset())


async def test_an_admins_read_for_a_person_shows_what_that_person_reads(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an admin's read for another person reads a class that person's grant
    does not list, or masks a class from a person who is an admin by grants."""
    world.admin = True
    world.grant("u2", "customer_id")
    world.bound = reach.Reach(ORG, person="u1", audience=reach.Audience("user", "u2", "user:u2"))
    with acting_as(principal("viewer", subject="u1", service_account=False)):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"customer_id"}))

        async def admin_by_grants(org: str, namespace: str, subject: str) -> Role | None:
            return Role.ADMIN if subject == "u2" else None

        monkeypatch.setattr(authz, "subject_grant_role", admin_by_grants)
        assert await field_access.held(ORG, NS) == EVERY


async def test_an_admins_read_through_a_bot_shows_only_what_the_bot_reads_too(
    world: _World,
) -> None:
    """Fails when an admin's read run through a bot reads a class the bot's grants do not
    list, or when the same read narrowed to an audience reads a class that only the bot's
    grants, or only the audience's, list."""
    world.admin = True
    world.grant("sa:helper", "contact")
    auth = principal("viewer", subject="jdoe", impersonated_by="sa:helper")
    through_bot = reach.for_token(auth, ORG)
    world.bound = through_bot
    with acting_as(auth):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))
        # Each party lists a class the other lacks, so the answer names what both read.
        world.grant("sa:helper", "contact", "security_posture")
        world.collection["group:g"] = frozenset({"contact", "customer_id"})
        world.bound = dataclasses.replace(
            through_bot, audience=reach.Audience("group", "g", "group:g")
        )
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


# ── A trusted caller is a party of the call it carries ───────────────────────


def _carried(subject: str, caller: str) -> AuthInfo:
    """`subject`'s identity on a call the trusted caller `caller` carries for it."""
    return principal(
        "viewer",
        subject=subject,
        service_account=subject.startswith("sa:"),
        impersonated_by=caller,
    )


@pytest.mark.parametrize(
    ("caller", "subject"),
    [
        ("gateway", "u1"),
        ("gateway", "sa:helper"),
        ("sa:helper", "sa:ci"),
        ("gateway", "sa:helper:triage"),
        ("sa:helper:triage", "u1"),
        ("sa:helper:triage", "sa:helper"),
    ],
)
async def test_a_read_a_trusted_caller_carries_shows_only_what_the_caller_reads_too(
    world: _World, caller: str, subject: str
) -> None:
    """Fails when a call a trusted caller carries for another subject reads a class the
    caller's own grant does not list, or any class once the caller holds no grant, whether
    the caller and the subject it acts for are a person, a bot or an agent of a bot."""
    both = ("contact", "customer_id")
    world.grant(subject, *both)
    for bot in {bot_of(subject), bot_of(caller)} - {""}:
        world.grant(f"sa:{bot}", *both)
    world.grant(caller, "contact")
    auth = _carried(subject, caller)
    world.bound = reach.for_token(auth, ORG)
    with acting_as(auth):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))
        del world.grants[caller]
        assert await field_access.held(ORG, NS) == Held(False, frozenset())


async def test_a_read_an_agent_of_a_bot_carries_shows_only_what_its_bot_reads_too(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a call an agent of a bot carries for a principal of another bot reads a
    class the grant of the agent's own bot does not list."""
    monkeypatch.setattr(settings, "trusted_callers", "sa:helper:triage")
    both = ("contact", "customer_id")
    world.grant("sa:ci", *both)
    world.grant("sa:helper:triage", *both)
    world.grant("sa:helper", "contact")
    auth = gateway.effective_auth(principal("viewer", subject="sa:helper:triage"), "sa:ci")
    assert (auth.subject, auth.impersonated_by) == ("sa:ci", "sa:helper:triage")
    world.bound = reach.for_token(auth, ORG)
    assert world.bound.bot == "ci"  # the reach names the bot the call is carried for
    with acting_as(auth):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_a_carried_read_with_no_reach_bound_shows_only_what_the_caller_reads_too(
    world: _World,
) -> None:
    """Fails when a call a trusted caller carries reads a class the caller's own grant does
    not list where no reach is bound: the caller is read from the token."""
    world.grant("u1", "contact", "customer_id")
    world.grant("gateway", "contact")
    assert world.bound is None
    with acting_as(_carried("u1", "gateway")):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_an_admins_read_a_trusted_caller_carries_shows_only_what_the_caller_reads_too(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a call the gate admits as admin, carried by a trusted caller that holds
    no grant, reads a class, or masks one from a caller that is an admin by its grants."""
    world.admin = True
    auth = _carried("u1", "gateway")
    world.bound = reach.for_token(auth, ORG)
    with acting_as(auth):
        assert await field_access.held(ORG, NS) == Held(False, frozenset())

        async def admin_by_grants(org: str, namespace: str, subject: str) -> Role | None:
            return Role.ADMIN if subject == "gateway" else None

        monkeypatch.setattr(authz, "subject_grant_role", admin_by_grants)
        assert await field_access.held(ORG, NS) == EVERY


async def test_a_read_a_trusted_caller_carries_refuses_when_the_callers_grants_cannot_be_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a call a trusted caller carries answers without the caller's grants: a
    grant that cannot be read refuses the read."""
    readable = grant_cache.grant_map

    async def down_for_the_caller(org: str, subject: str) -> grant_cache.GrantMap:
        if subject == "gateway":
            raise ConnectionError("down")
        return await readable(org, subject)

    world.grant("u1", "contact")
    monkeypatch.setattr(grant_cache, "grant_map", down_for_the_caller)
    auth = _carried("u1", "gateway")
    world.bound = reach.for_token(auth, ORG)
    with acting_as(auth), pytest.raises(ConnectionError):
        await field_access.held(ORG, NS)


async def test_a_read_a_strict_trusted_caller_carries_shows_only_what_the_caller_reads_too(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a call a caller whose flags read `acting_for: strict` carries for a
    person reads a class while the caller holds no grant."""
    monkeypatch.setattr(settings, "trusted_callers", "gateway")
    world.grant("u1", "contact", "customer_id")
    bearer = principal("viewer", subject="gateway", bot_flags=BotFlags(acting_for="strict"))
    auth = gateway.effective_auth(bearer, "u1")
    assert (auth.subject, auth.creator, auth.impersonated_by) == ("u1", "u1", "gateway")
    world.bound = reach.for_token(auth, ORG)
    assert world.bound.mode == "strict"
    with acting_as(auth):
        assert await field_access.held(ORG, NS) == Held(False, frozenset())


async def test_an_issuer_a_caller_naming_itself_and_a_callers_own_call_are_no_other_party(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a request with no trusted caller acting for another subject is met with
    a second party: an end user's token, whose issuer holds no grant; a trusted caller
    that names itself; and a trusted caller's own call."""
    monkeypatch.setattr(settings, "trusted_callers", "gateway")
    world.grant("user:u1", "contact")
    world.grant("gateway", "contact")
    own = principal("viewer", subject="gateway")
    end_user = principal(
        "viewer", subject="user:u1", service_account=False, impersonated_by="issuer"
    )
    alone = (end_user, gateway.effective_auth(own, "gateway"), own)
    for auth in alone:
        world.bound = reach.for_token(auth, ORG)
        with acting_as(auth):
            assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))
    assert "issuer" not in world.asked
    world.admin = True  # a second party would cut every class to those its grant lists
    for auth in alone:
        for bound in (reach.for_token(auth, ORG), None):  # with a reach bound and with none
            world.bound = bound
            with acting_as(auth):
                assert await field_access.held(ORG, NS) == EVERY


async def test_a_bots_own_token_the_gate_admits_as_admin_reads_every_class(
    world: _World,
) -> None:
    """Fails when a bot's own token, which the gate admits as admin, is met with the bot's
    grants as a read run through that bot is: the token is the bot's, so it is the one
    party of the read. The bot holds no grant of its own here."""
    world.admin = True
    auth = principal("viewer", subject="sa:helper")
    world.bound = reach.for_token(auth, ORG)
    assert world.bound.bot == "helper"  # the reach names the bot the token is
    with acting_as(auth):
        assert await field_access.held(ORG, NS) == EVERY


async def test_an_admin_reading_for_itself_or_as_the_reading_person_reads_every_class(
    world: _World,
) -> None:
    """Fails when a request that is not narrowed masks a class from an admin: one bound
    with no audience, and one whose audience is the person it reads as."""
    world.admin = True
    with acting_as(principal("viewer", subject="u1", service_account=False)):
        for bound in (reach.Reach(org=ORG), PERSON):
            assert not bound.narrowed
            world.bound = bound
            assert await field_access.held(ORG, NS) == EVERY


async def test_an_admin_acting_for_a_person_by_attribution_reads_what_that_person_reads(
    world: _World,
) -> None:
    """Fails when a caller the gate admits as admin, acting for a person by attribution,
    reads a class that person's grant does not list: every audience narrows such a read."""
    world.admin = True
    world.grant("u1", "contact")
    world.bound = dataclasses.replace(PERSON, mode="attribution")
    with acting_as(principal("viewer", subject="u1", service_account=False)):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_an_admins_narrowed_read_refuses_when_a_grant_cannot_be_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an admin's narrowed read answers without the audience's grants: a grant
    that cannot be read refuses the read."""

    async def down(org: str, subject: str) -> grant_cache.GrantMap:
        raise ConnectionError("down")

    world.admin = True
    monkeypatch.setattr(grant_cache, "grant_map", down)
    world.bound = reach.Reach(ORG, person="u1", audience=reach.Audience("user", "u2", "user:u2"))
    with (
        acting_as(principal("viewer", subject="u1", service_account=False)),
        pytest.raises(ConnectionError),
    ):
        await field_access.held(ORG, NS)


# ── A role that cannot be read ───────────────────────────────────────────────


def _roles_read(world: _World, monkeypatch: pytest.MonkeyPatch, *, gate: bool = False) -> set[str]:
    """Bind the tree's `subject_grant_role` back, and with `gate` its `row_reach` too, over
    stand-ins one read down: a subject's role is its grant's rank in the world, its
    spellings are the subject alone and its creator is the world's. The role statement
    fails for each subject the returned set names."""
    unread: set[str] = set()

    async def read_grant_role(org: str, namespace: str, spellings: list[str]) -> Role | None:
        if unread.intersection(spellings):
            raise ConnectionError("down")
        held = world.grants.get(spellings[0], {})
        return rank_role(held.get(namespace, (0, frozenset()))[0])

    async def gate_spellings(org: str, subject: str, grants: grant_cache.GrantMap) -> list[str]:
        return [subject]

    async def inheriting_creator(org: str, subject: str) -> str | None:
        return world.creators.get(subject)

    if gate:
        monkeypatch.setattr(authz, "row_reach", _ROW_REACH)
    monkeypatch.setattr(authz, "subject_grant_role", _SUBJECT_GRANT_ROLE)
    monkeypatch.setattr(authz, "read_grant_role", read_grant_role)
    monkeypatch.setattr(authz, "gate_spellings", gate_spellings)
    monkeypatch.setattr(service_accounts, "inheriting_creator", inheriting_creator)
    return unread


def _account_under_an_admin(world: _World, account: str = "sa:ci", caller: str = "u1") -> None:
    """`account` holds a viewer grant of its own that lists `contact`, and inherits from
    `u2`, an admin by grants; `caller`'s grant lists `contact` and `customer_id`."""
    world.grant(caller, "contact", "customer_id")
    world.grant(account, "contact")
    world.grant("u2", rank=grant_rank("admin"))
    world.creators[account] = "u2"


@pytest.mark.parametrize(
    ("auth", "reach_bound"),
    [
        (_carried("u1", "sa:ci"), True),
        (_carried("u1", "sa:ci"), False),
        (principal("viewer", subject="u1", act="sa:ci"), True),
    ],
    ids=["carried", "carried-no-reach", "delegation"],
)
async def test_a_read_through_an_account_whose_own_grant_cannot_be_read_shows_what_its_grant_lists(
    world: _World, monkeypatch: pytest.MonkeyPatch, auth: AuthInfo, reach_bound: bool
) -> None:
    """On a namespace that is no collection, a read that runs through a service account
    whose own grant could not be read (a trusted caller, with a reach bound or none, or the
    bot of a delegation) shows the classes the caller reads and the account's grant lists,
    for a member and for an admin."""
    _account_under_an_admin(world)
    _roles_read(world, monkeypatch).add("sa:ci")
    world.bound = reach.for_token(auth, ORG) if reach_bound else None
    with acting_as(auth):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))
        world.admin = True
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_an_agent_of_a_bot_whose_own_grant_cannot_be_read_reads_what_the_bots_grant_lists(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a namespace that is no collection, the token of an agent of a bot shows the
    classes the agent reads and the bot's own grant lists, whether or not the role of that
    grant could be read, for a member and for an admin."""
    _account_under_an_admin(world, account="sa:helper", caller="sa:helper:triage")
    unread = _roles_read(world, monkeypatch)
    auth = principal("viewer", subject="sa:helper:triage")
    world.bound = reach.for_token(auth, ORG)
    assert world.bound.bot == "helper"  # the reach names the agent's bot
    with acting_as(auth):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))
        unread.add("sa:helper")
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))
        world.admin = True
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_a_read_for_an_account_whose_own_grant_cannot_be_read_shows_what_its_grant_lists(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a namespace that is no collection, a read narrowed to a person audience that names
    a service account shows the classes the caller reads and the account's own grant lists,
    whether or not the role of that grant could be read, for a member and for an admin."""
    _account_under_an_admin(world)
    unread = _roles_read(world, monkeypatch)
    world.bound = reach.Reach(
        ORG, person="u1", audience=reach.Audience("user", "sa:ci", "user:sa:ci")
    )
    assert world.bound.narrowed
    with acting_as(principal("viewer", subject="u1", service_account=False)):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))
        unread.add("sa:ci")
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))
        world.admin = True
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_the_token_of_an_account_whose_own_grant_cannot_be_read_reads_what_its_grant_lists(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The token of a service account whose claim does not decide the gate's admin check
    reads the classes its own grant lists, whether or not that grant's role could be read."""
    _account_under_an_admin(world)
    unread = _roles_read(world, monkeypatch, gate=True)
    with acting_as(principal("viewer", org=ORG, namespaces=("b",), subject="sa:ci")):
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))
        unread.add("sa:ci")
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_a_party_whose_role_cannot_be_read_is_no_admin(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a namespace that is no collection, an admin's read for a person who is an admin by
    grants shows every class when that person's role is read, and the classes the person's
    grant lists when it could not be, without refusing."""
    world.admin = True
    world.grant("u2", "contact", rank=grant_rank("admin"))
    unread = _roles_read(world, monkeypatch)
    world.bound = reach.Reach(ORG, person="u1", audience=reach.Audience("user", "u2", "user:u2"))
    with acting_as(principal("viewer", subject="u1", service_account=False)):
        assert await field_access.held(ORG, NS) == EVERY
        unread.add("u2")
        assert await field_access.held(ORG, NS) == Held(False, frozenset({"contact"}))


async def test_a_party_whose_role_cannot_be_read_on_a_collection_refuses_the_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a collection a party's role is read from the tree, the groups and the grant maps
    (`sharing.granted_role`): an admin's read for a person whose role there could not be
    read raises, so the read refuses."""
    asked: list[str] = []

    async def down(org: str, subject: str, namespace: str) -> Role | None:
        asked.append(subject)
        raise ConnectionError("down")

    world.admin = True
    _roles_read(world, monkeypatch)
    monkeypatch.setattr(sharing, "is_collection", lambda ns: True)
    monkeypatch.setattr(sharing, "granted_role", down)
    world.bound = reach.Reach(ORG, person="u1", audience=reach.Audience("user", "u2", "user:u2"))
    with (
        acting_as(principal("viewer", subject="u1", service_account=False)),
        pytest.raises(ConnectionError),
    ):
        await field_access.held(ORG, "col-x")
    assert asked == ["u2"]
