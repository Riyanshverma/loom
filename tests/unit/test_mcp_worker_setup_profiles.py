from dataclasses import replace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from server.knowledge.api.models_worker_setup import WorkerProfilesInput, WorkerSpecSummary
from server.knowledge.app import mcp_worker_setup_profiles as setup
from server.knowledge.app.mcp_worker_routes import ProfileFields, WorkerProfile, open_worker_routes
from server.observability import degradations
from tests.unit.test_mcp_worker_routes import _PROFILE, _route


@pytest.fixture(autouse=True)
def no_reports(monkeypatch) -> AsyncMock:
    """The collection's qualification reports: none, unless a test answers some."""
    read = AsyncMock(return_value={})
    monkeypatch.setattr(setup, "spec_summaries", read)
    return read


@pytest.mark.asyncio
async def test_profile_page_is_org_scoped_and_bounded():
    other, extra = "4" * 64, "5" * 64
    base = _route()
    route = replace(
        base,
        profiles=(
            WorkerProfile("other", other, frozenset({"live"})),
            WorkerProfile("org", extra, frozenset({"live"})),
            *base.profiles,
        ),
    )
    async with open_worker_routes((route,)) as routes:
        entries, more = routes.provisioned_page("org", after=None, limit=1)
        assert entries == ((route.worker_id, base.profiles[0], False),)
        assert more is True
        entries, more = routes.provisioned_page("org", after=(route.worker_id, _PROFILE), limit=1)
        assert entries[0][1].digest == extra
        assert more is False
        assert routes.provisioned_page("unknown", after=None, limit=1) == ((), False)
        with pytest.raises(ValueError, match="page size"):
            routes.provisioned_page("org", after=None, limit=51)


def _admin(monkeypatch) -> AsyncMock:
    monkeypatch.setattr(setup, "current_auth", object)
    authorize = AsyncMock(return_value="alice")
    monkeypatch.setattr(setup, "require_worker_setup_admin", authorize)
    return authorize


@pytest.mark.asyncio
async def test_admin_read_does_not_expose_routes_or_unprovisioned_approval(monkeypatch):
    route = _route()
    authorize = _admin(monkeypatch)
    generation = 2**53 + 1
    approval = setup.approvals.WorkerApproval(generation, setup.approvals.SNAPSHOT, True, True)
    load = AsyncMock(return_value={(route.worker_id, _PROFILE): approval})
    monkeypatch.setattr(setup.approvals, "page_after", load)
    async with open_worker_routes((route,)) as routes:
        monkeypatch.setattr(setup, "current_routes", lambda: routes)
        result = await setup.handle_worker_profiles(
            WorkerProfilesInput(org="org", namespace="docs")
        )
    assert result.status == "ok"
    assert authorize.await_count == 2
    assert authorize.await_args.args[1:] == ("org", "docs")
    load.assert_awaited_once_with(
        "org", "docs", after=None, provisioned=((route.worker_id, _PROFILE),), limit=20
    )
    (profile,) = result.profiles
    # The approval names snapshot, which the operator no longer provisions.
    assert profile.provisioned_modes == ["live"] and profile.approved_modes == []
    assert not profile.approved_team_access and not profile.enrollment_configured
    assert profile.approval_generation == "9007199254740993"
    body = result.model_dump_json()
    assert '"approval_generation":"9007199254740993"' in body
    assert "worker.example" not in body


@pytest.mark.asyncio
async def test_a_profile_shows_its_spec_from_the_collections_reports(monkeypatch, no_reports):
    """Fails when the summary is read for another collection, or a profile shows the
    summary of another digest."""
    route = _route()
    _admin(monkeypatch)
    monkeypatch.setattr(setup.approvals, "page_after", AsyncMock(return_value={}))
    summary = WorkerSpecSummary(transport="http", ceiling="index", data_sets=[])
    no_reports.return_value = {_PROFILE: summary, "9" * 64: summary}
    async with open_worker_routes((route,)) as routes:
        monkeypatch.setattr(setup, "current_routes", lambda: routes)
        result = await setup.handle_worker_profiles(
            WorkerProfilesInput(org="org", namespace="docs")
        )
    no_reports.assert_awaited_once_with("org", "docs", {_PROFILE})
    (profile,) = result.profiles
    assert profile.spec == summary


@pytest.mark.asyncio
async def test_a_failed_spec_read_leaves_the_profiles_and_their_approvals(monkeypatch, no_reports):
    """Fails when the advisory spec read takes the list down with it, the list being where
    an administrator finds the approval generation to revoke, or when the answer does not
    say the summaries went unread."""
    route = _route()
    _admin(monkeypatch)
    approval = setup.approvals.WorkerApproval(7, setup.approvals.LIVE, False, True)
    load = AsyncMock(return_value={(route.worker_id, _PROFILE): approval})
    monkeypatch.setattr(setup.approvals, "page_after", load)
    no_reports.side_effect = TimeoutError("sources read timed out")
    with degradations.scoped():
        async with open_worker_routes((route,)) as routes:
            monkeypatch.setattr(setup, "current_routes", lambda: routes)
            result = await setup.handle_worker_profiles(
                WorkerProfilesInput(org="org", namespace="docs")
            )
        notes = degradations.current()
    assert result.status == "ok"
    (profile,) = result.profiles
    assert profile.spec is None and profile.approval_generation == "7"
    assert profile.approved_modes == ["live"]
    assert notes == ["knowledge.source.worker_profiles: spec_unread (TimeoutError)"]


@pytest.mark.asyncio
async def test_denied_admin_cannot_resolve_provision(monkeypatch):
    monkeypatch.setattr(setup, "current_auth", object)
    monkeypatch.setattr(
        setup, "require_worker_setup_admin", AsyncMock(side_effect=setup.WorkerSetupRefused)
    )
    routes = Mock(side_effect=AssertionError("unauthorized lookup"))
    monkeypatch.setattr(setup, "current_routes", routes)
    result = await setup.handle_worker_profiles(WorkerProfilesInput(org="org", namespace="docs"))
    assert result.status == "denied" and result.profiles == []
    routes.assert_not_called()


@pytest.mark.asyncio
async def test_no_signed_in_caller_is_denied(monkeypatch):
    monkeypatch.setattr(setup, "current_auth", lambda: None)
    authorize = AsyncMock()
    monkeypatch.setattr(setup, "require_worker_setup_admin", authorize)
    result = await setup.handle_worker_profiles(WorkerProfilesInput(org="org", namespace="docs"))
    assert result.status == "denied"
    authorize.assert_not_awaited()


@pytest.mark.asyncio
async def test_without_worker_routes_the_read_is_unavailable(monkeypatch):
    _admin(monkeypatch)
    monkeypatch.setattr(setup, "current_routes", lambda: None)
    load = AsyncMock()
    monkeypatch.setattr(setup.approvals, "page_after", load)
    result = await setup.handle_worker_profiles(WorkerProfilesInput(org="org", namespace="docs"))
    assert result.status == "unavailable" and result.profiles == []
    load.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_revocation_during_the_read_answers_denied(monkeypatch):
    route = _route()
    monkeypatch.setattr(setup, "current_auth", object)
    authorize = AsyncMock(side_effect=["alice", setup.WorkerSetupRefused()])
    monkeypatch.setattr(setup, "require_worker_setup_admin", authorize)
    monkeypatch.setattr(setup.approvals, "page_after", AsyncMock(return_value={}))
    async with open_worker_routes((route,)) as routes:
        monkeypatch.setattr(setup, "current_routes", lambda: routes)
        result = await setup.handle_worker_profiles(
            WorkerProfilesInput(org="org", namespace="docs")
        )
    assert result.status == "denied" and result.profiles == []


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime_stops", [False, True])
async def test_another_subject_on_the_recheck_answers_denied(monkeypatch, runtime_stops):
    # A changed caller is denied even when the runtime also stopped during the read.
    monkeypatch.setattr(setup, "current_auth", object)
    authorize = AsyncMock(side_effect=["alice", "bob"])
    monkeypatch.setattr(setup, "require_worker_setup_admin", authorize)
    monkeypatch.setattr(setup.approvals, "page_after", AsyncMock(return_value={}))
    async with open_worker_routes((_route(),)) as routes:
        served = iter((routes, None if runtime_stops else routes))
        monkeypatch.setattr(setup, "current_routes", lambda: next(served))
        result = await setup.handle_worker_profiles(
            WorkerProfilesInput(org="org", namespace="docs")
        )
    assert result.status == "denied" and result.profiles == []


@pytest.mark.asyncio
@pytest.mark.parametrize("has_profile", [False, True])
async def test_the_store_is_read_even_with_nothing_provisioned(monkeypatch, has_profile):
    route = _route()
    key = (route.worker_id, _PROFILE)
    entries = ((route.worker_id, route.profiles[0], True),) if has_profile else ()
    directory = Mock()
    directory.provisioned_page.return_value = (entries, has_profile)
    monkeypatch.setattr(setup, "current_routes", lambda: directory)
    authorize = _admin(monkeypatch)
    fetch = AsyncMock(return_value=[])
    monkeypatch.setattr(setup.approvals.pg, "fetch", fetch)

    result = await setup.handle_worker_profiles(WorkerProfilesInput(org="org", namespace="docs"))

    assert authorize.await_count == 2
    # It may hold an approval of a profile the routes file removed.
    fetch.assert_awaited_once()
    assert result.status == "ok"
    if has_profile:
        (profile,) = result.profiles
        assert profile.approval_generation == "0" and profile.approved_modes == []
        assert not profile.approval_active
        assert result.next_page is not None
        assert (result.next_page.worker_id, result.next_page.profile_digest) == key
    else:
        assert result.profiles == [] and result.next_page is None


@pytest.mark.asyncio
async def test_the_runtime_stopping_during_the_read_answers_unavailable(monkeypatch):
    _admin(monkeypatch)
    async with open_worker_routes((_route(),)) as before:
        served = iter((before, None))
        monkeypatch.setattr(setup, "current_routes", lambda: next(served))
        monkeypatch.setattr(setup.approvals, "page_after", AsyncMock(return_value={}))
        result = await setup.handle_worker_profiles(
            WorkerProfilesInput(org="org", namespace="docs")
        )
    assert result.status == "unavailable" and result.profiles == []


@pytest.mark.asyncio
async def test_an_active_approval_shows_as_active_whatever_the_provision_allows(monkeypatch):
    approval = setup.approvals.WorkerApproval
    one, two, three, four = (UUID(int=n) for n in (1, 2, 3, 4))
    base = _route()
    live = frozenset({"live"})
    routes = tuple(
        replace(base, worker_id=worker, profiles=(WorkerProfile("org", digest, live),))
        for worker, digest in ((one, "a" * 64), (two, "b" * 64), (three, "c" * 64))
    )
    rows = {
        (one, "a" * 64): approval(5, setup.approvals.LIVE, False, True),  # in force
        (two, "b" * 64): approval(6, setup.approvals.SNAPSHOT, False, True),  # dormant
        (three, "c" * 64): approval(7, 0, False, False),  # revoked
        (four, "d" * 64): approval(8, setup.approvals.LIVE, False, True),  # profile removed
    }
    _admin(monkeypatch)
    monkeypatch.setattr(setup.approvals, "page_after", _store(rows))
    async with open_worker_routes(routes) as directory:
        monkeypatch.setattr(setup, "current_routes", lambda: directory)
        page = await setup.handle_worker_profiles(WorkerProfilesInput(org="org", namespace="docs"))
    shown = [(p.approval_generation, p.approval_active, p.approved_modes) for p in page.profiles]
    assert shown == [
        ("5", True, ["live"]),
        ("6", True, []),  # the provision dropped snapshot: still active, so revocable
        ("7", False, []),
        ("8", True, []),
    ]


@pytest.mark.asyncio
async def test_a_profile_lists_the_field_profile_its_operator_states(monkeypatch):
    stated = ProfileFields(("contact.email", "id"), ("contact.email: domain",))
    live = frozenset({"live"})
    route = replace(
        _route(),
        profiles=(
            WorkerProfile("org", "a" * 64, live, fields=stated),
            WorkerProfile("org", "b" * 64, live),
        ),
    )
    _admin(monkeypatch)
    monkeypatch.setattr(setup.approvals, "page_after", _store({}))
    async with open_worker_routes((route,)) as directory:
        monkeypatch.setattr(setup, "current_routes", lambda: directory)
        page = await setup.handle_worker_profiles(WorkerProfilesInput(org="org", namespace="docs"))
    shown = [None if p.fields is None else p.fields.model_dump() for p in page.profiles]
    assert shown == [
        {"keep": ["contact.email", "id"], "redact": ["contact.email: domain"]},
        None,
    ]


@pytest.mark.asyncio
async def test_admin_pages_thousands_of_exact_profile_keys_in_one_tenant(monkeypatch):
    profile_count, page_size = 2053, 50
    base = _route()
    routes = tuple(
        replace(
            base,
            worker_id=UUID(int=worker),
            profiles=(
                *(
                    WorkerProfile("org", format(idx, "064x"), frozenset({"live"}))
                    for idx in range(worker, profile_count + 1, 2)
                ),
                WorkerProfile("other", "f" * 64, frozenset({"snapshot"})),
            ),
        )
        for worker in (2, 1)
    )
    authorize = _admin(monkeypatch)
    load = AsyncMock(return_value={})
    monkeypatch.setattr(setup.approvals, "page_after", load)
    expected = sorted(
        (route.worker_id, row.digest)
        for route in routes
        for row in route.profiles
        if row.org == "org"
    )
    actual = []
    after = None
    pages = (profile_count + page_size - 1) // page_size
    async with open_worker_routes(routes) as directory:
        monkeypatch.setattr(setup, "current_routes", lambda: directory)
        for i in range(pages):
            page = await setup.handle_worker_profiles(
                WorkerProfilesInput(org="org", namespace="docs", limit=page_size, after=after)
            )
            assert page.status == "ok"
            assert len(page.profiles) == min(page_size, profile_count - i * page_size)
            segment = tuple((row.worker_id, row.profile_digest) for row in page.profiles)
            assert load.await_args.kwargs["provisioned"] == segment
            actual.extend(segment)
            after = page.next_page
            assert (after is not None) == (i + 1 < pages)
    assert actual == expected
    assert load.await_count == pages
    assert authorize.await_count == 2 * pages


def _store(rows: dict) -> AsyncMock:
    """`page_after` over these rows, as its statement reads them."""

    async def page_after(org, namespace, *, after, provisioned, limit):
        keys = sorted(
            key
            for key, row in rows.items()
            if (after is None or key > after) and (row.active or key in provisioned)
        )
        return {key: rows[key] for key in keys[: limit + 1]}

    return AsyncMock(side_effect=page_after)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 2, 3, 50])
async def test_a_removed_profiles_approval_is_listed_in_order_to_revoke(monkeypatch, limit):
    approval = setup.approvals.WorkerApproval
    one, two, three, four = (UUID(int=n) for n in (1, 2, 3, 4))
    base = _route()
    routes = (
        replace(
            base, worker_id=one, profiles=(WorkerProfile("org", "a" * 64, frozenset({"live"})),)
        ),
        replace(
            base, worker_id=three, profiles=(WorkerProfile("org", "c" * 64, frozenset({"live"})),)
        ),
    )
    rows = {
        (two, "b" * 64): approval(7, setup.approvals.LIVE, True, True),  # removed, active
        (three, "c" * 64): approval(9, 0, False, False),  # provisioned, revoked
        (four, "d" * 64): approval(11, 0, False, False),  # removed and revoked: nothing to do
    }
    _admin(monkeypatch)
    monkeypatch.setattr(setup.approvals, "page_after", _store(rows))
    seen, after = [], None
    async with open_worker_routes(routes) as directory:
        monkeypatch.setattr(setup, "current_routes", lambda: directory)
        while True:
            page = await setup.handle_worker_profiles(
                WorkerProfilesInput(org="org", namespace="docs", limit=limit, after=after)
            )
            assert page.status == "ok" and len(page.profiles) <= limit
            seen.extend(page.profiles)
            after = page.next_page
            if after is None:
                break
            assert len(page.profiles) == limit, "a next page follows only a full one"
    assert [(row.worker_id, row.approval_generation) for row in seen] == [
        (one, "0"),
        (two, "7"),
        (three, "9"),
    ]
    removed = seen[1]
    assert removed.provisioned_modes == [] and removed.approved_modes == []
    assert not removed.provisioned_team_access and not removed.approved_team_access
    assert not removed.enrollment_configured
    assert seen[2].provisioned_modes == ["live"] and seen[2].approved_modes == []
