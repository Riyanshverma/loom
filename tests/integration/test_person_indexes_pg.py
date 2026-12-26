"""Each per-person read of the registry's and the grants' heads stays on its index and under
BUFFERS shared buffers (the grant map under GRANT_MAP_BUFFERS) however large the org, under
the custom and the generic plan, on a real Postgres (LOOM_PG_DSN), each test in a database
of its own."""

from __future__ import annotations

import math
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest

from server.auth import (
    aliases,
    delegation,
    jit,
    login,
    personal_namespace,
    pg_alias_rows,
    pg_scim,
    pg_service_accounts,
    pg_sso_links,
    scim,
    scim_people,
    self_signup,
    sso_links,
)
from server.core import cell, grant_cache, mode_steps, pg, pg_grants
from server.identity.app import (
    account_admin,
    me_routes,
    namespace,
    namespace_membership,
    password_link,
)
from server.identity.store import grants as grants_store
from server.identity.store import namespaces
from server.knowledge.store import connected_accounts
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._pg_plans import Statement, plan_nodes, record_statements

pytestmark = pytest.mark.asyncio

ORG = "people"
# The most shared buffers one person's statement may touch, whatever the org's size: an
# index probe and its few rows, where reading the org costs one buffer per ~20 accounts.
BUFFERS = 20
# The grant map's one statement at 100,000 accounts: 18 for the registry's three probes and
# the links' row, 2 for the aliases, 4 for the grants.
GRANT_MAP_BUFFERS = 24
# A read's bound where it is not BUFFERS, by its name in `_reads`.
READ_BUFFERS = {"grant map": GRANT_MAP_BUFFERS}
# A part of a read's statement left out of the checks, by the read's name in `_reads`: the
# grant map's `holders` reads the org's accounts, but only for a person with a verified
# alias, which no seed holds (`grant_cache._pg_read_sql`).
UNCHECKED_PART = {"grant map": "CTE holders"}
# The deployment IdP's view, which a sign-in with no org reads (`sso_links.reach`).
DEPLOYMENT_IDP = pg_sso_links.Reach(env=True, tag=sso_links.ORG_SSO_TAG, issuers=("",))

# N accounts of ORG and 1,000 of another org, one owner grant each and a viewer share for
# one account in ten. Every tenth account is a password account and every other one an
# SSO account; one password account in two is linked; one row in a hundred keeps a
# released spelling and one in fifty is restricted. One account in a thousand has a token
# another person made, so the token list reads the person's admin grants.
_SEED = (
    """INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email, password_hash,
           classification, released_aliases)
       SELECT $1, 'user' || i, 'user' || i || '@example.com', 'user' || i || '@example.com',
              CASE WHEN i % 10 = 5 THEN 'hash' ELSE '' END,
              CASE WHEN i % 50 = 3 THEN 'restricted' ELSE 'standard' END,
              CASE WHEN i % 100 = 7 THEN ARRAY['old' || i || '@example.com'] ELSE '{}' END
       FROM generate_series(0, $2::int - 1) AS i""",
    """INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email)
       SELECT 'acme', 'staff' || i, 'staff' || i || '@acme.example',
              'staff' || i || '@acme.example'
       FROM generate_series(0, 999) AS i""",
    """INSERT INTO loom.namespace_grants (org, namespace, subject, role)
       SELECT org, namespace, owner_email, 'admin' FROM loom.namespaces""",
    """INSERT INTO loom.namespace_grants (org, namespace, subject, role)
       SELECT $1, 'user' || i, 'user' || (i + 1) || '@example.com', 'viewer'
       FROM generate_series(1, $2::int - 2, 10) AS i""",
    """INSERT INTO loom.sso_links (org, namespace, email, linked, linked_at)
       SELECT $1, 'user' || i, 'user' || i || '@example.com', true, now()
       FROM generate_series(5, $2::int - 1, 20) AS i""",
    """INSERT INTO loom.service_accounts (org, name, sa_subject, created_by,
           created_by_folded, namespaces)
       SELECT $1, 'bot' || i, 'sa:bot' || i, 'admin@example.com', 'admin@example.com',
              ARRAY['user' || i]
       FROM generate_series(0, $2::int - 1, 1000) AS i""",
)
# An account in each of 2,000 other orgs with $1 as its owner and contact: an exact match
# with no folded one beside it reads them all, or the whole org.
_ELSEWHERE = """INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email)
    SELECT 'org' || i, 'user', $1, $1 FROM generate_series(1, 2000) AS i"""
# One-account orgs, as many as the argument, each with its owner's grant. A generic plan
# takes `org = $1` for the mean org's rows, the rows over the distinct orgs: about 51
# accounts for a 100,000-account ORG beside 2,000 small orgs, 6.5 for a 10,000-account one
# and 1.5 for that one beside 20,000. The smaller that mean, the cheaper reading ORG by an
# index led by `org` looks to it against the person's probe, so a plan that holds at a
# larger mean can read the whole org at a smaller one.
_SMALL_ORGS = (
    """INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email)
       SELECT 'small' || i, 'user', 'small' || i || '@example.com',
              'small' || i || '@example.com'
       FROM generate_series(1, $1::int) AS i""",
    """INSERT INTO loom.namespace_grants (org, namespace, subject, role)
       SELECT 'small' || i, 'user', 'small' || i || '@example.com', 'admin'
       FROM generate_series(1, $1::int) AS i""",
)


@pytest.fixture
async def admin(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The server's pool on a migrated database of the test's own, the copies of the single
    sign-on links, the alias rows and the service accounts taken as passed, and a connection
    to it with the server's JSON codecs."""
    import asyncpg

    passed = {pg_sso_links.STEP, pg_alias_rows.STEP, pg_service_accounts.STEP}
    monkeypatch.setattr(mode_steps, "_passed", passed)
    async with own_database() as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        conn = await asyncpg.connect(dsn)
        try:
            await pg.init_connection(conn)
            yield conn
        finally:
            await conn.close()
            await pg.close_pool()


async def _seed(admin: Any, accounts: int) -> str:
    """`accounts` accounts of ORG, analyzed; a linked password account's email."""
    for sql in _SEED:
        await admin.execute(sql, *((ORG, accounts) if "$1" in sql else ()))
    await admin.execute(
        "ANALYZE loom.namespaces, loom.namespace_grants, loom.sso_links, loom.service_accounts"
    )
    return f"user{accounts // 2 + 5}@example.com"


def _decision(person: str) -> scim_people._Decision:
    return scim_people._Decision(ORG, person, person, deadline=math.inf)


Read = tuple[Callable[[], Awaitable[Any]], set[str]]


def _reads(person: str) -> dict[str, Read]:
    """Each per-person read, with the indexes its statements read by."""
    owner, contact = "namespaces_owner_folded", "namespaces_contact_folded"
    active, grants = "namespaces_contact_active", "namespace_grants_by_subject"
    owners = "namespaces_owner_active"
    return {
        "password sign-in": (lambda: login._head_credentials(person, ORG), {contact}),
        "identity provider sign-in": (
            lambda: pg_sso_links.reaching(person, DEPLOYMENT_IDP),
            {active},
        ),
        "unlinked accounts": (lambda: pg_sso_links.unlinked(person, DEPLOYMENT_IDP), {active}),
        "reached emails": (lambda: pg_sso_links.reached([person], DEPLOYMENT_IDP), {active}),
        "SSO accounts": (lambda: password_link.sso_accounts(person), {active}),
        "account naming": (lambda: account_admin._account_naming(person), {active}),
        "verified elsewhere": (
            lambda: account_admin._verified_elsewhere(ORG, "other", person),
            {contact},
        ),
        "reader": (lambda: pg_sso_links.reader_rows(ORG, person, person), {owner, contact}),
        "account handle": (lambda: namespaces.account_handle(ORG, person), {owner}),
        "account held": (lambda: namespaces.holds_account(ORG, person), {owner}),
        "owned memberships": (
            lambda: pg.fetch(
                namespace_membership._PG_MEMBERSHIP_OWNED_SQL, ORG, [person], person, "tag"
            ),
            {owner, grants},
        ),
        "passwordless accounts": (lambda: sso_links._passwordless(ORG, person, person), {owner}),
        "orgs beyond": (lambda: scim._orgs_beyond(person, {ORG}), {owners, grants}),
        "inactive users": (lambda: pg_scim.inactive_reaching("uid", person), {owners}),
        "login email": (lambda: namespaces.holds_login_email(ORG, person), {contact}),
        "login emails": (lambda: namespaces.login_emails(ORG, [person]), {owner, contact}),
        "sign-up email": (lambda: self_signup.email_in_use(None, ORG, person), {contact}),
        "sign-up names": (lambda: pg.fetchval(self_signup._HEADS_HELD, ORG, person), {owner}),
        "delegation account": (
            lambda: pg.fetch(delegation._PG_ACCOUNT, ORG, [person]),
            {owner, grants},
        ),
        "connected account": (
            lambda: connected_accounts.account_active(ORG, [person]),
            {owner, grants},
        ),
        "refresh": (lambda: login.refreshed_roles(person, ORG, ["writer"]), {owner}),
        "aliases": (lambda: aliases.read_aliases(ORG, person, None), {owner, contact}),
        "grant map": (
            lambda: grant_cache._read(ORG, person),
            {owner, contact, "namespaces_released", grants},
        ),
        "my grants": (lambda: pg.fetch(me_routes._PG_MY_GRANTS, ORG, [person]), {grants}),
        "namespace standing": (lambda: namespace._my_standing(ORG, person), {grants}),
        "ranked grants": (lambda: grants_store.ranked_live_grants(ORG, [person]), {grants}),
        "personal namespace": (
            lambda: pg.fetch(personal_namespace._PG_OWNED, ORG, [person]),
            {grants},
        ),
        "granted namespaces": (lambda: pg_grants.granted_namespaces(ORG, [person]), {grants}),
        "administered tokens": (
            lambda: pg_service_accounts.listed_for(ORG, [person], 50),
            {grants},
        ),
        "JIT accounts": (lambda: jit.accounts_naming(ORG, person), {contact}),
        "SCIM owner": (lambda: _decision(person).owner(ORG, person), {owner, contact}),
        "SCIM contacts": (
            lambda: _decision(person).contacts(ORG, person, set(), set()),
            {owner},
        ),
        "SCIM holder": (lambda: _decision(person).holder([person]), {contact}),
        "SCIM link time": (
            lambda: pg_sso_links.linked_since(ORG, person, 0, 0),
            {owner},
        ),
    }


def _checked(nodes: list[dict[str, Any]], read: str) -> list[dict[str, Any]]:
    """The plan's nodes less the subtree of the read's `UNCHECKED_PART`, if it has one."""
    if read not in UNCHECKED_PART:
        return nodes
    part = UNCHECKED_PART[read]
    left, stack = {id(n) for n in nodes}, [n for n in nodes if n.get("Subplan Name") == part]
    while stack:
        node = stack.pop()
        left.discard(id(node))
        stack.extend(node.get("Plans", []))
    return [n for n in nodes if id(n) in left]


async def _assert_indexed(admin: Any, sent: list[Statement], reads: dict[str, Read]) -> None:
    """Each read's statements on the registry or the grants, prepared again under the
    custom plan and the generic one: neither table read in full (outside UNCHECKED_PART), at
    most BUFFERS shared buffers each (READ_BUFFERS where it names the read), and the read's
    indexes used."""
    for read, (call, wanted) in reads.items():
        bound = READ_BUFFERS.get(read, BUFFERS)
        sent.clear()
        await call()
        statements = [
            s for s in sent if "loom.namespaces" in s[0] or "loom.namespace_grants" in s[0]
        ]
        assert statements, read
        for plan in ("force_custom_plan", "force_generic_plan"):
            used: set[str] = set()
            for statement in statements:
                nodes = await plan_nodes(admin, statement, plan)
                scanned = {
                    n.get("Relation Name")
                    for n in _checked(nodes, read)
                    if n["Node Type"] == "Seq Scan"
                }
                assert not scanned & {"namespaces", "namespace_grants"}, (read, plan, statement)
                root = nodes[0]
                buffers = root.get("Shared Hit Blocks", 0) + root.get("Shared Read Blocks", 0)
                assert buffers <= bound, (read, plan, buffers, statement)
                used |= {n["Index Name"] for n in nodes if "Index Name" in n}
            assert wanted <= used, (read, plan, used)


@pytest.mark.parametrize("accounts", [10_000, 100_000])
async def test_each_per_person_read_takes_its_index_and_a_few_buffers(
    admin: Any, accounts: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    person = await _seed(admin, accounts)
    await _assert_indexed(admin, record_statements(admin, monkeypatch), _reads(person))


async def test_the_folded_match_keeps_a_person_held_in_many_orgs_in_one_org(
    admin: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The folded match beside the exact one keeps these reads on the org's account."""
    person = await _seed(admin, 10_000)
    await admin.execute(_ELSEWHERE, person)
    await admin.execute("ANALYZE loom.namespaces")
    exact = (
        "password sign-in",
        "refresh",
        "JIT accounts",
        "verified elsewhere",
        "passwordless accounts",
    )
    every = _reads(person)
    reads = {name: every[name] for name in exact}
    await _assert_indexed(admin, record_statements(admin, monkeypatch), reads)


@pytest.mark.parametrize(
    ("accounts", "small_orgs"), [(10_000, 2_000), (10_000, 20_000), (100_000, 2_000)]
)
async def test_each_read_in_a_large_org_beside_many_small_ones_reads_the_person(
    admin: Any, accounts: int, small_orgs: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Beside many one-account orgs, each per-person read reads the person's rows of a
    large org under the generic plan too."""
    person = await _seed(admin, accounts)
    for sql in _SMALL_ORGS:
        await admin.execute(sql, small_orgs)
    await admin.execute("ANALYZE loom.namespaces, loom.namespace_grants")
    await _assert_indexed(admin, record_statements(admin, monkeypatch), _reads(person))


async def test_an_address_in_another_case_still_misses_where_an_exact_match_is_kept(
    admin: Any,
) -> None:
    person = await _seed(admin, 1_000)
    shouted = person.upper()
    assert await login._head_credentials(person, ORG)
    assert await login._head_credentials(shouted, ORG) == []
    assert await jit.accounts_naming(ORG, person)
    assert await jit.accounts_naming(ORG, shouted) == []
    assert await login.refreshed_roles(person, ORG, ["writer"]) == ["writer"]
    assert await login.refreshed_roles(shouted, ORG, ["writer"]) is None
    assert await pg_sso_links.reaching(person, DEPLOYMENT_IDP)
    assert await pg_sso_links.reaching(shouted, DEPLOYMENT_IDP) == []
    # The folded reads match in any case, as ClickHouse's lower() does.
    rows = await aliases._rows(ORG, shouted, None)
    assert [(r["owner_email"], r["contact_email"]) for r in rows] == [(person, person)]


async def test_an_email_longer_than_an_index_entry_is_stored_and_told_apart(admin: Any) -> None:
    """The indexes key an email by its first 128 characters and each read compares the
    whole value: an account whose email is past what an index entry holds is written, and
    one whose email shares those characters is told apart from it."""
    long = secrets.token_hex(2000)  # past 2.7 kB, in text compression does not shrink
    email, twin = f"{long}@example.com", f"{long}-twin@example.com"
    # Each row also keeps a short spelling with a live grant, so the grant map shows which
    # row its released spelling matched: the grants' index keys a subject whole.
    await admin.execute(
        "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email,"
        " password_hash, released_aliases)"
        " SELECT $1, ns, e, e, 'hash', ARRAY[e || '.old', ns || '-kept@example.com']"
        " FROM unnest($2::text[], $3::text[]) AS t(ns, e)",
        ORG,
        ["long", "twin"],
        [email, twin],
    )
    await admin.execute(
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role)"
        " SELECT $1, 'g-' || ns, ns || '-kept@example.com', 'admin'"
        " FROM unnest($2::text[]) AS ns",
        ORG,
        ["long", "twin"],
    )
    assert [r["namespace"] for r in await login._head_credentials(email, ORG)] == ["long"]
    assert [r["namespace"] for r in await jit.accounts_naming(ORG, email)] == ["long"]
    unlinked = await pg_sso_links.unlinked(email, DEPLOYMENT_IDP)
    assert [r["namespace"] for r in unlinked] == ["long"]
    rows = await aliases._rows_in_postgres(ORG, email.upper(), verified=False)
    assert [r["contact_email"] for r in rows] == [email]
    # The released spelling ties only its own row's kept spellings, which cap at 0.
    released = f"{email}.old"
    assert await grant_cache._read(ORG, released) == grant_cache.GrantMap(
        ranks={"g-long": 0},
        spellings=frozenset({released, "long-kept@example.com"}),
        held=(released,),
    )


async def test_the_longest_org_name_keeps_an_email_of_wide_characters(admin: Any) -> None:
    """The per-org indexes hold an org of `cell.ORG_MAX_BYTES` bytes beside the key of an
    email of 4-byte characters longer than the key."""
    # random text, which compression does not shrink
    org = secrets.token_hex(cell.ORG_MAX_BYTES // 2)
    wide = "".join(chr(0x20000 + secrets.randbelow(0xA6E0)) for _ in range(300))
    email = f"{wide}@example.com"
    await admin.execute(
        "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email, password_hash)"
        " VALUES ($1, 'wide', $2, $2, 'hash')",
        org,
        email,
    )
    assert [r["namespace"] for r in await login._head_credentials(email, org)] == ["wide"]
    assert await namespaces.holds_account(org, email)
