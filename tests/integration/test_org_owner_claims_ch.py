"""Owner claims with no router, against a real ClickHouse (LOOM_CELL unset, the ClickHouse
authority, ClickHouse migration 175): org.create writes the org's `loom.org_directory` row,
a redeem spends its claim once under the org's lease and makes the owner's account and
`loom.org_admins` row, sign-in reads that row, a reissue makes the claimed org claimable
again, a sign-up refuses a name already in use (a table the first attach scans holds it),
and removing an org admin ends only that org's org_admin tokens of the subject. Needs
LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth import (
    agents,
    jit,
    local_orgs,
    login,
    machines,
    org_claims,
    revocation,
    self_signup,
)
from server.auth.jwt import TokenError, mint_token, verify_token
from server.auth.passwords import hash_password_off_loop
from server.core import ch_names, org_admins
from server.core.ch import get_client
from server.core.errors import OrgExistsError
from server.core.principals import USER, end_user_revocation_subject
from server.identity.api.models_org import (
    OrgCreateInput,
    OrgGetInput,
    OrgListInput,
    OrgUpdateInput,
)
from server.identity.app import account_admin
from server.identity.app import orgs as handlers
from server.identity.store import namespace_census
from server.operations.base import Role
from server.settings import settings
from tests.integration._resources import unique_org
from tests.unit.principals import acting_as, principal

pytestmark = pytest.mark.asyncio

ADMIN = principal(Role.PLATFORM_ADMIN)


@pytest.fixture(autouse=True)
async def ch(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    client = get_client()
    await client.connect()
    await revocation.refresh()
    assert org_admins.local()
    yield client
    await client.disconnect()


async def _created(org: str) -> Any:
    with acting_as(ADMIN):
        return await handlers.handle_create(OrgCreateInput(name=org))


async def _redeem(org: str, claim: str, name: str) -> Any:
    found = await local_orgs.claimable(org)
    assert found is not None
    password_hash = await hash_password_off_loop("a long enough password")
    return await org_claims._redeem_new_account(
        found, claim, "", name, f"{name}@example.test", password_hash
    )


async def test_a_create_writes_its_row_and_its_replay_answers_the_same_claim() -> None:
    org = unique_org("claim")
    made = await _created(org)
    assert made.owner_claim and made.cell == "" and made.claim_url.endswith("/org/claim")
    again = await _created(org)
    assert again.owner_claim == made.owner_claim
    with acting_as(ADMIN):
        got = await handlers.handle_get(OrgGetInput(name=org))
        listed = await handlers.handle_list(OrgListInput(cursor=org[:-1], limit=500))
        with pytest.raises(OrgExistsError):
            await handlers.handle_create(OrgCreateInput(name=org, display_name="Another"))
    assert (got.version, got.origin, got.owner_claim_version, got.claimed_at) == (
        1,
        "admin",
        1,
        None,
    )
    assert org in [o.name for o in listed.orgs]


async def test_two_redeems_of_one_claim_make_one_org_admin_who_signs_in_as_one() -> None:
    org = unique_org("redeem")
    made = await _created(org)
    pages = await asyncio.gather(
        _redeem(org, made.owner_claim, "ann"), _redeem(org, made.owner_claim, "bob")
    )
    assert sorted(p.status_code for p in pages) == [200, 409]
    winner = "ann" if pages[0].status_code == 200 else "bob"
    loser = "bob" if winner == "ann" else "ann"
    assert await org_admins.is_admin(org, winner)
    assert not await org_admins.is_admin(org, loser)
    _, _, _, roles = await login._with_org_admin((winner, org, [winner], ["writer"]))
    assert roles == ["org_admin"]
    with acting_as(ADMIN):
        got = await handlers.handle_get(OrgGetInput(name=org))
    assert got.claimed_at is not None and got.owner_claim_expires_at is None
    assert got.version == 2
    # A reissue leaves the claimed org claimable again, by the new claim alone.
    with acting_as(ADMIN):
        reissued = await handlers.handle_update(
            OrgUpdateInput(name=org, version=2, reissue_owner_claim=True)
        )
    found = await local_orgs.claimable(org)
    assert found is not None and found.admits(reissued.owner_claim)
    assert not found.admits(made.owner_claim)


async def test_removing_an_org_admin_ends_only_that_orgs_org_admin_tokens() -> None:
    org, other = unique_org("remove"), unique_org("other")
    made = await _created(org)
    assert (await _redeem(org, made.owner_claim, "john")).status_code == 200
    before = int(time.time()) - 60
    signed_in = mint_token("john", org, ["john"], ["org_admin"], issued_at=before)
    elsewhere = mint_token("john", other, ["john"], ["org_admin"], issued_at=before)
    as_writer = mint_token("john", org, ["john"], ["writer"], issued_at=before)
    with acting_as(ADMIN):
        await handlers.handle_update(OrgUpdateInput(name=org, version=2, remove_org_admin="john"))
    assert not await org_admins.is_admin(org, "john")
    with pytest.raises(TokenError, match="org_admin role in its org was removed"):
        verify_token(signed_in)
    # The john of another org is another person: his token still verifies.
    assert verify_token(elsewhere).has_role(Role.ORG_ADMIN)
    assert verify_token(as_writer).has_role(Role.WRITER)
    # Other replicas read the cutoff from the store.
    await revocation.refresh()
    with pytest.raises(TokenError):
        verify_token(signed_in)
    _, _, _, roles = await login._with_org_admin(("john", org, ["john"], ["writer"]))
    assert roles == ["writer"]
    # The removal is listed under the subject, with its org.
    listed = await revocation.list_active("john")
    assert ("org_admin", org) in [(r["kind"], r.get("org")) for r in listed]
    # The statement names the removal's org: a listing kept to another org leaves the
    # removal out, and one kept to its org lists it.
    assert org in await revocation.named_orgs("john")
    elsewhere_only = await revocation.list_active("john", orgs=[other])
    assert "org_admin" not in [r["kind"] for r in elsewhere_only]
    here = await revocation.list_active("john", orgs=[org])
    assert ("org_admin", org) in [(r["kind"], r.get("org")) for r in here]
    # An end user's key names its org too: a listing kept to another org leaves its row
    # out, and one kept to its org lists it.
    end_user = end_user_revocation_subject(org, USER + "u-1")
    await revocation.revoke(end_user, revoked_by="admin:ops")
    assert await revocation.named_orgs(end_user) == [org]
    assert await revocation.list_active(end_user, orgs=[other]) == []
    listed = await revocation.list_active(end_user, orgs=[org])
    assert [(r["kind"], r["jti"]) for r in listed] == [("revocation", end_user)]


async def test_a_bots_revocations_follow_the_org_of_its_registry_row() -> None:
    """A bot's revocation keys name no org: the listing reads the org from the registry
    row of the bot the subject names, and of the bot that revoked a row. Fails when a
    listing kept to another org lists a row of the bot or of its agent, or one either of
    them revoked; when one kept to the bot's org leaves such a row out; or when an `sa:`
    subject the registry holds no row for is left out of any listing."""
    org, other = unique_org("botrows"), unique_org("other")
    name = f"ci-{uuid.uuid4().hex[:10]}"
    bot = account_admin.bot_from(
        name=name,
        org=org,
        namespace_roles=["triage=writer"],
        public_key_pem=machines.generate_key()[1].decode(),
    )
    await machines.save(bot, by="admin:ops", active=True)
    subject, agent = machines.subject(name), agents.subject(name, "builder")
    await revocation.cut_off(
        subject, issued_before=revocation.from_now_on(), reason="", revoked_by="admin:ops"
    )
    await revocation.revoke(agent, revoked_by="admin:ops")
    for sub, kind in ((subject, "cutoff"), (agent, "revocation")):
        assert await revocation.named_orgs(sub) == [org]
        assert await revocation.list_active(sub, orgs=[other]) == []
        listed = await revocation.list_active(sub, orgs=[org])
        assert [(r["kind"], r["jti"]) for r in listed] == [(kind, sub)]
    # A token its holder ends is keyed by the token's id and names the holder as its
    # revoker: the row follows the org of that bot as a row whose key names the bot does.
    for by in (subject, agent):
        ended = f"jti-{uuid.uuid4().hex}"
        await revocation.revoke(ended, reason="logout", revoked_by=by)
        assert await revocation.named_orgs(ended) == [org]
        assert await revocation.list_active(ended, orgs=[other]) == []
        listed = await revocation.list_active(ended, orgs=[org])
        assert [(r["kind"], r["jti"], r["revoked_by"]) for r in listed] == [
            ("revocation", ended, by)
        ]
    # A person's own token is `sa:<name>-<6 hex>`, a name no bot takes: it names no org.
    own = f"sa:{name}-1a2b3c"
    await revocation.revoke(own, revoked_by="admin:ops")
    assert await revocation.named_orgs(own) == []
    for orgs in ([], [other], [org]):
        assert [r["jti"] for r in await revocation.list_active(own, orgs=orgs)] == [own]


async def test_a_name_in_use_is_refused_to_a_sign_up_and_registered_by_a_create() -> None:
    org = unique_org("inuse")
    await self_signup.provision_account(
        org=org, namespace="ann", subject="ann", contact_email="ann@example.test"
    )
    assert await local_orgs.in_use(org)
    with pytest.raises(OrgExistsError):
        await org_claims.create(
            org, org, "self_service", "self-service sign-up", email="a@example.test", nonce="n1"
        )
    made = await _created(org)
    assert made.owner_claim and made.origin == "admin"


async def test_an_org_holding_memory_with_no_registry_row_is_refused_to_a_sign_up(
    ch: Any,
) -> None:
    """With no router an org exists only as the claim its tokens carry, so memory written
    with no `loom.namespaces` row (autoregister off or failed, or older than it) still makes
    its name taken."""
    org = unique_org("unregistered")
    assert not await local_orgs.in_use(org)
    row = {
        "org": org,
        "namespace": "ann",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "fact/1",
        "memory_type": "semantic",
        "value": "A fact.",
        "version": 1,
        "content_sha256": "0" * 64,
    }
    await ch.insert("loom.memory", [row])
    assert await local_orgs.in_use(org)
    with pytest.raises(OrgExistsError):
        await org_claims.create(
            org, org, "self_service", "self-service sign-up", email="a@example.test", nonce="n1"
        )


async def test_an_org_setting_takes_its_name_and_a_log_row_does_not(
    ch: Any,
) -> None:
    """An org setting written before any memory (here its retention) takes the name, as the
    first cell attach would place it; a log row, which keeps whatever org a caller typed,
    does not."""
    org = unique_org("retention")
    await ch.insert(
        "loom.agent_events",
        [{"org": org, "namespace": "ann", "agent": "a", "operation": "memory.set"}],
    )
    assert not await local_orgs.in_use(org)
    await ch.insert("loom.org_retention", [{"org": org, "retention_days": 30, "version": 1}])
    assert await local_orgs.in_use(org)


async def test_a_provider_transition_copy_is_left_out_of_the_name_probe(ch: Any) -> None:
    """A provider transition's cleanup drops several copies of each rebuilt table one after
    another while the server serves, more than the probe's one retry covers, so the probe
    never names one."""
    org = unique_org("copy")
    copy = f"loom.{ch_names.PROVIDER_COPY_PREFIX}{uuid.uuid4().hex}_memory_source"
    await ch.execute(f"CREATE TABLE {copy} (org String) ENGINE = MergeTree ORDER BY org")
    try:
        await ch.insert(copy, [{"org": org}])
        assert not await local_orgs.in_use(org)
    finally:
        await ch.execute(f"DROP TABLE IF EXISTS {copy}")


async def test_a_table_dropped_after_the_listing_is_listed_again(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A table rebuild drops its twin while the server serves: a twin listed but gone by
    the probe sends the probe back to the listing, not to a 500."""
    org = unique_org("twin")
    twin = f"loom.twin_{uuid.uuid4().hex}_rebuild"
    await ch.execute(f"CREATE TABLE {twin} (org String) ENGINE = MergeTree ORDER BY org")
    await ch.insert("loom.org_retention", [{"org": org, "retention_days": 30, "version": 1}])
    probe = ch.query_one
    probes: list[str] = []

    async def drop_before_first_probe(sql: str, params: Any = None) -> Any:
        if not probes:
            await ch.execute(f"DROP TABLE {twin}")
        probes.append(sql)
        return await probe(sql, params)

    monkeypatch.setattr(ch, "query_one", drop_before_first_probe)
    try:
        assert await namespace_census.org_in_use(org, ch=ch)
        assert len(probes) == 2
        assert twin.removeprefix("loom.") in probes[0]
        assert twin.removeprefix("loom.") not in probes[1]
    finally:
        await ch.execute(f"DROP TABLE IF EXISTS {twin}")


async def test_a_live_org_admin_row_with_no_account_refuses_its_name_to_a_sign_up(
    ch: Any,
) -> None:
    org = unique_org("admin-row")
    await org_admins.grant(org, "carol")
    with pytest.raises(HTTPException) as refused:
        await self_signup.refuse_empowered(ch, org, "carol")
    assert refused.value.status_code == 409
    await self_signup.refuse_empowered(ch, org, "dave")
    await org_admins.revoke(org, "carol")
    await self_signup.refuse_empowered(ch, org, "carol")


async def test_jit_and_an_idp_redeem_walk_past_a_live_admin_row_with_no_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A redeem whose account write and revoke both failed leaves an admin row with no
    account: JIT gives the email the next name, as a writer, and a reissued claim's IdP
    redeem makes that account the org admin."""
    org = unique_org("stray")
    email = f"ann-{uuid.uuid4().hex[:8]}@example.test"
    base = jit.account_name(email)
    monkeypatch.setattr(settings, "oidc_jit_provision", True)
    monkeypatch.setattr(settings, "oidc_jit_org", org)
    monkeypatch.setattr(settings, "oidc_jit_email_domains", "")
    await org_admins.grant(org, base)
    identity = await jit.jit_provision_for_email(email)
    assert identity is not None and identity[:2] == (f"{base}-2", org)
    assert identity[3] == ["writer"]
    made = await _created(org)
    pending = {"org": org, "claim": made.owner_claim, "claim_email": ""}
    page = await org_claims.finish_oidc(pending, email, "")
    assert page.status_code == 200, page.body
    assert await org_admins.is_admin(org, f"{base}-2")
    assert await jit.registry_row(org, base) is None  # bound: no account was made
    roles = (await login._with_org_admin((f"{base}-2", org, [], ["writer"])))[3]
    assert roles == ["org_admin"]


@pytest.mark.parametrize("first", ["jit", "redeem"])
async def test_jit_and_an_idp_redeem_walk_past_a_name_holding_a_grant_with_no_account(
    ch: Any, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """A live grant on the email's first name, with no account there: an account under it
    would let the grant's holder read the person's rows. JIT and the redeem both give the
    email the next name, whichever runs first, and the redeem makes it the org admin."""
    org = unique_org("held")
    email = f"ann-{uuid.uuid4().hex[:8]}@example.test"
    base = jit.account_name(email)
    monkeypatch.setattr(settings, "oidc_jit_provision", True)
    monkeypatch.setattr(settings, "oidc_jit_org", org)
    monkeypatch.setattr(settings, "oidc_jit_email_domains", "")
    await ch.execute(
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role, granted_at,"
        " granted_by, version, status) VALUES"
        " ({org:String}, {ns:String}, 'mallory', 'reader', now(), 'o', 1, 'active')",
        params={"org": org, "ns": base},
    )
    if first == "jit":
        identity = await jit.jit_provision_for_email(email)
        assert identity is not None and identity[:2] == (f"{base}-2", org)
    made = await _created(org)
    pending = {"org": org, "claim": made.owner_claim, "claim_email": ""}
    page = await org_claims.finish_oidc(pending, email, "")
    assert page.status_code == 200, page.body
    if first == "redeem":
        identity = await jit.jit_provision_for_email(email)
        assert identity is not None and identity[:2] == (f"{base}-2", org)
    assert await org_admins.is_admin(org, f"{base}-2")
    assert await jit.registry_row(org, base) is None


async def test_an_idp_redeem_takes_a_name_holding_a_grant_as_jit_does(ch: Any) -> None:
    """A grant made to the email's SSO subject before it ever signed in: a sign-up refuses
    the name, but JIT takes it with the grant, and so does the redeem."""
    org = unique_org("granted")
    email = f"ann-{uuid.uuid4().hex[:8]}@example.test"
    base = jit.account_name(email)
    await ch.execute(
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role, granted_at,"
        " granted_by, version, status) VALUES"
        " ({org:String}, 'shared', {subject:String}, 'reader', now(), 'o', 1, 'active')",
        params={"org": org, "subject": base},
    )
    made = await _created(org)
    pending = {"org": org, "claim": made.owner_claim, "claim_email": ""}
    page = await org_claims.finish_oidc(pending, email, "")
    assert page.status_code == 200, page.body
    assert await org_admins.is_admin(org, base)
    assert jit.is_their_account(await jit.registry_row(org, base), email)


async def test_a_revoke_after_a_row_written_at_a_clock_ahead_still_ends_it() -> None:
    """Each write is the row's next version under the org's lease, whatever the clocks say."""
    org = unique_org("clock")
    made = await _created(org)
    assert (await _redeem(org, made.owner_claim, "ann")).status_code == 200
    # A grant the build before wrote at its clock, on a replica 10 s ahead.
    granted = datetime.now(UTC).replace(tzinfo=None)
    await org_admins._insert_admin(org, "ann", granted, None, time.time_ns() + 10**10)
    assert await org_admins.revoke(org, "ann") is True
    assert not await org_admins.is_admin(org, "ann")


async def test_revokes_and_grants_started_together_take_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = unique_org("turns")
    assert await org_admins.grant(org, "ann") is True
    insert = org_admins._insert_admin
    written: list[tuple[bool, int]] = []  # whether each write left the row live, its version

    async def _recorded(org: str, subject: str, granted_at: Any, revoked_at: Any, version: int):
        written.append((revoked_at is None, version))
        await insert(org, subject, granted_at, revoked_at, version)

    monkeypatch.setattr(org_admins, "_insert_admin", _recorded)
    revoked = await asyncio.gather(org_admins.revoke(org, "ann"), org_admins.revoke(org, "ann"))
    # The second read the first one's row and wrote nothing: with both reads before both
    # writes, both would write the same version and both would say they revoked the row.
    assert sorted(revoked) == [False, True] and [live for live, _ in written] == [False]
    assert not await org_admins.is_admin(org, "ann")
    made = await asyncio.gather(org_admins.grant(org, "ann"), org_admins.grant(org, "ann"))
    assert sorted(made) == [False, True]
    (_, first), (last_live, last) = written
    assert last_live and last == first + 1
    assert await org_admins.is_admin(org, "ann")
    # A revocation and a grant of the live row: the revocation ends it in either order,
    # and the grant makes it live again only when it ran second.
    ended, again = await asyncio.gather(org_admins.revoke(org, "ann"), org_admins.grant(org, "ann"))
    assert ended is True and await org_admins.is_admin(org, "ann") == again


async def test_a_role_read_after_a_removal_mints_a_writer_issued_before_its_cutoff() -> None:
    org = unique_org("issue")
    made = await _created(org)
    assert (await _redeem(org, made.owner_claim, "john")).status_code == 200
    roles, issued_at = await login.roles_at_issue("john", org, ["org_admin"])
    assert roles == ["org_admin"]
    with acting_as(ADMIN):
        await handlers.handle_update(OrgUpdateInput(name=org, version=2, remove_org_admin="john"))
    roles, issued_at = await login.roles_at_issue("john", org, ["org_admin"])
    assert roles == ["writer"]
    # Had the read found the row live, the token it made would end with the removal.
    with pytest.raises(TokenError, match="org_admin role in its org was removed"):
        verify_token(mint_token("john", org, ["john"], ["org_admin"], issued_at=issued_at))


async def test_a_suspended_org_is_refused_by_every_call_and_pass_until_it_is_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import tenancy
    from server.core import instances, org_registry
    from server.core.errors import BackendUnavailableError, OrgSuspendedError

    org = unique_org("suspend")
    made = await _created(org)
    monkeypatch.setattr(instances, "every_live_replica_at", lambda m: False)
    with acting_as(ADMIN), pytest.raises(BackendUnavailableError, match="rollout"):
        await handlers.handle_update(
            OrgUpdateInput(name=org, version=made.version, state="suspended")
        )
    monkeypatch.setattr(instances, "every_live_replica_at", lambda m: True)
    with acting_as(ADMIN):
        held = await handlers.handle_update(
            OrgUpdateInput(name=org, version=made.version, state="suspended")
        )
        assert (held.state, held.version) == ("suspended", made.version + 1)
        got = await handlers.handle_get(OrgGetInput(name=org))
        assert (got.state, got.suspended_at) == ("suspended", held.suspended_at)
        listed = await handlers.handle_list(
            OrgListInput(cursor=org[:-1], limit=500, state="suspended")
        )
        assert org in [o.name for o in listed.orgs]
    # The process that wrote it refuses at once; the stored row is what every process reads.
    with pytest.raises(OrgSuspendedError):
        await tenancy.ensure_held(org, None)
    assert org in (await org_registry.work_refused() or [])
    assert (await org_registry._read_local_states())[org] == "suspended"
    with acting_as(ADMIN):
        back = await handlers.handle_update(
            OrgUpdateInput(name=org, version=held.version, state="active")
        )
    assert (back.state, back.suspended_at) == ("active", None)
    await tenancy.ensure_held(org, None)
    assert org not in await org_registry._read_local_states()


async def test_a_deleted_org_is_erased_by_one_pass_and_its_name_stays_retired(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """org.delete with no router, then one org_delete pass with no stop wait (S = D = 0) and
    no insert bound: the org's rows go from every table, another org's stay, its meter
    totals are recorded, and its directory row is the tombstone that keeps the name."""
    from server.auth import tenancy
    from server.core import instances, org_registry
    from server.core.ch import sequential_reads
    from server.core.errors import OrgNameRetiredError, OrgSuspendedError
    from server.erasure.app import org_delete
    from server.erasure.store import org_deletions
    from server.identity.api.models_org import OrgDeleteInput

    org, other = unique_org("gone"), unique_org("kept")
    made = await _created(org)
    await _created(other)
    monkeypatch.setattr(instances, "every_live_replica_at", lambda m: True)
    for name in (org, other):
        process = uuid.uuid4()  # one process's total, rewritten: the latest counts
        await ch.insert(
            "loom.usage_meter",
            [
                {
                    "org": name,
                    "day": date(2026, 1, 2),
                    "meter": "requests.write",
                    "process": process,
                    "version": v,
                    "value": v,
                }
                for v in (1, 5)
            ],
        )
        await ch.insert("loom.namespace_visits", [{"org": name, "namespace": "ns", "subject": "s"}])
    with acting_as(ADMIN):
        await handlers.handle_update(
            OrgUpdateInput(name=org, version=made.version, state="suspended")
        )
        row = await handlers.handle_delete(
            OrgDeleteInput(name=org, immediate=True, reason="the owner asked")
        )
    assert (row.state, row.cell) == ("deleting", "") and row.deleting_at
    with pytest.raises(OrgSuspendedError):
        await tenancy.ensure_held(org, None)

    async def _no_deadline() -> float:
        return 0.0

    monkeypatch.setattr(org_delete, "stop_bound_s", _no_deadline)
    monkeypatch.setattr(settings, "ch_timeout_write_s", 0)
    count = org_delete._count

    async def _count_after_a_call(work: Any) -> None:
        # The org's clients still call: one refused between the delete and the count.
        with pytest.MonkeyPatch.context() as gate:
            gate.setattr(settings, "jwt_revocation_max_stale_seconds", 600)
            await _refused_call(ch, org)
        await count(work)

    monkeypatch.setattr(org_delete, "_count", _count_after_a_call)
    for _ in range(3):  # a record, then the wait and every step after it
        with pytest.MonkeyPatch.context() as no_wait:
            # S = 0 for the job only: the gate's copy of the directory needs its stale bound.
            no_wait.setattr(settings, "jwt_revocation_max_stale_seconds", 0)
            await org_delete.run(300)
        record = await _record(org)
        if record and record.step == org_deletions.DONE:
            break
    assert record and record.step == org_deletions.DONE and record.completed_at is not None
    assert record.final_sums == {"2026-01-01": {"requests.write": 5}}
    for table in ("loom.usage_meter", "loom.namespace_visits"):
        with sequential_reads():
            held = await ch.query_all(
                f"SELECT org, count() AS n FROM {table} WHERE org IN {{orgs:Array(String)}} "
                "GROUP BY org ORDER BY org",
                params={"orgs": [org, other]},
            )
        assert [r["org"] for r in held] == [other]  # a merge may have folded its versions
    with acting_as(ADMIN):
        got = await handlers.handle_get(OrgGetInput(name=org))
        assert (got.state, got.display_name) == ("deleted", "") and got.deleted_at
        with pytest.raises(OrgNameRetiredError):
            await handlers.handle_create(OrgCreateInput(name=org))
    with pytest.raises(OrgSuspendedError):
        await tenancy.ensure_held(org, None)
    assert (await org_registry._read_local_states())[org] == "deleted"
    await tenancy.ensure_held(other, None)


async def test_the_deletion_of_an_org_made_active_again_is_cancelled_and_a_new_one_waits(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a rollback a build before this one lets org.update make a deleting org active,
    dropping `deleting_at`: the job then cancels the open deletion and erases nothing, and a
    later org.delete starts a new one, its stop wait counting again."""
    from server.auth import local_orgs
    from server.core import instances
    from server.erasure.app import org_delete
    from server.erasure.store import org_deletions
    from server.identity.api.models_org import OrgDeleteInput

    org = unique_org("back")
    made = await _created(org)
    monkeypatch.setattr(instances, "every_live_replica_at", lambda m: True)
    with acting_as(ADMIN):
        held = await handlers.handle_update(
            OrgUpdateInput(name=org, version=made.version, state="suspended")
        )
        await handlers.handle_delete(OrgDeleteInput(name=org, immediate=True, reason="x"))
    await org_delete.run(300)
    first = await _record(org)
    assert first and first.step == org_deletions.WAIT
    row = await ch.query_one(local_orgs._ROW, params={"org": org})
    back = {**row, "state": "active", "deleting_at": None, "version": row["version"] + 1}
    await ch.insert(local_orgs.TABLE, [back])
    await org_delete.run(300)
    cancelled = await _record(org)
    assert cancelled.step == org_deletions.CANCELLED and cancelled.completed_at
    with acting_as(ADMIN):
        again = await handlers.handle_update(
            OrgUpdateInput(name=org, version=back["version"], state="suspended")
        )
        await handlers.handle_delete(OrgDeleteInput(name=org, immediate=True, reason="x"))
    assert again.version > held.version
    await org_delete.run(300)
    second = await _record(org)
    assert second.step == org_deletions.WAIT and second.completed_at is None
    assert second.stop_from > first.stop_from and second.version > cancelled.version


async def _refused_call(ch: Any, org: str) -> None:
    """A call of org `org`'s token, refused at the gate, and its request row as the event
    queue writes it."""
    from server.auth import tenancy
    from server.core.errors import OrgSuspendedError
    from server.observability.events import AgentEvent, for_this_cell

    with pytest.raises(OrgSuspendedError):
        await tenancy.ensure_held(org, principal(Role.WRITER, org=org))
    event = AgentEvent(
        ts=datetime.now(UTC),
        org=org,
        namespace="ns",
        agent="a",
        user_id="u",
        session_id="-",
        operation="memory.get",
        request_id=str(uuid.uuid4()),
        latency_ms=0,
        success=False,
        error_code="ORG_SUSPENDED",
        kind="request",
    )
    await ch.insert("loom.agent_events", [for_this_cell(event).to_row()])


async def _record(org: str) -> Any:
    """Org `org`'s deletion record, as the job keeps it."""
    from server.core.ch import sequential_reads
    from server.erasure.store import org_deletions

    with sequential_reads():
        row = await get_client().query_one(
            f"SELECT {', '.join(org_deletions._CH_COLUMNS)} FROM loom.org_deletions FINAL "
            "WHERE org = {org:String}",
            params={"org": org},
        )
    return None if row is None else org_deletions._ch_row(row)
