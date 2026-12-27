# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""Operations proposed from proven queries, on the test's own ClickHouse through the real
HTTP router in this process, with both promotion thresholds at 3: three people's records
of one statement shape become one private draft on a pass, which an admin lists, also
with `loom definitions list`, with the golden parameters its approval adds and the hash
that binds them, and the worklist counts under its own kind; a viewer is shown neither.
A hash of other golden parameters is refused; the listed one adds the operation to the
source's approved spec, which a viewer then runs by its address, and the next pass
proposes nothing. Once the person whose record gave the golden parameters is erased, the
draft is listed and approved with another person's. Two people's records propose
nothing."""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from tests.integration._cli_in_process import answer_here, run_cli, served_by
from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    head,
    live_targets,
    post,
    served,
    store,
    token,
)
from tests.integration.test_live_registration_ready import _approved, _registered, _spec

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

NS, NAME = "analytics", "events"
THRESHOLD = 3
PEOPLE = ("ana@example.com", "ben@example.com", "cleo@example.com")
# The statement each person's answer cited: one shape, whose one literal becomes `p1`.
SQL = "SELECT service, count() AS n FROM errors WHERE service = '{service}' GROUP BY service"
COLUMNS = (("service", "String"), ("n", "UInt64"))


@pytest.fixture
def thresholds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both thresholds at 3, and every live process at the proven-query migration."""
    from server.auth import machines
    from server.core import instances
    from server.settings import settings

    monkeypatch.setattr(settings, "live_promotion_min_runs", THRESHOLD)
    monkeypatch.setattr(settings, "live_promotion_min_principals", THRESHOLD)

    async def fleet_at(*_args: Any) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at)


@contextmanager
def asking(org: str, person: str) -> Iterator[None]:
    """In-process calls in this block run as `person`'s own request, a writer of `NS`."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject=person,
            org=org,
            namespaces=(NS,),
            roles=(Role.WRITER,),
            is_service_account=False,
        )
    )
    try:
        yield
    finally:
        set_current_auth(before)


async def _source(served: Any, mint: Any, targets: LiveTargets) -> tuple[str, str]:
    """A ready source over the run's error events, two of them `api`'s: (org, admin
    token)."""
    org, admin, _ = await _registered(served, mint, targets, "readonly_one")
    targets.ch.command(
        f"INSERT INTO {targets.database}.errors VALUES "
        "(1, now64(3), 'api', 'error', 'timeout'), (2, now64(3), 'api', 'error', 'timeout'), "
        "(3, now64(3), 'web', 'error', 'bad gateway')"
    )
    _, approved = await _approved(served, admin, org, _spec(targets))
    assert approved.status_code == 200, approved.text[:800]
    assert approved.json()["check_state"] == "ready"
    return org, admin


async def _kept(org: str, people: Sequence[str], service: str = "api") -> None:
    """Each of `people` cites `SQL` of `service` in an answer of their own that read this
    live source alone, which keeps its record."""
    from server.live.app import proven
    from server.live.domain import digests
    from server.live.domain.proven import CitedStatement

    sql = SQL.format(service=service)
    cited = CitedStatement(
        namespace=NS,
        source_name=NAME,
        sql=sql,
        statement_digest=digests.statement_digest(sql),
        columns=COLUMNS,
        as_of=None,
    )
    for person in people:
        with asking(org, person):
            await proven.keep(org, f"run-{uuid.uuid4()}", [cited], {f"{NS}/{NAME}"})


async def _pass(org: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """One promotion pass over this test's source alone: the shared ClickHouse holds other
    tests' sources too."""
    from server.live.app import registrations
    from server.live.workers import promotion

    row = await registrations.row(org, NS, NAME, fresh=True)
    assert row is not None

    async def ready_rows(**_kw: Any) -> list[Any]:
        return [row]

    monkeypatch.setattr(registrations, "ready_rows", ready_rows)
    return await promotion.run_pass()


async def _drafts(served: Any, bearer: str, org: str) -> list[dict[str, Any]]:
    listed = await post(
        served,
        bearer,
        "learnings.list",
        {"org": org, "namespace": NS, "status": "pending", "source_kind": "live_operation"},
    )
    assert listed.status_code == 200, listed.text[:800]
    return list(listed.json()["rows"])


def _kind(work: dict[str, Any]) -> dict[str, Any] | None:
    """The `live_operation` count of a worklist answer, which counts every kind it reads
    for the caller; None when it was not read."""
    return next((k for k in work["kinds"] if k["kind"] == "live_operation"), None)


async def _erased(served: Any, mint: Any, org: str, person: str) -> None:
    """`person`'s user erasure, asked by an org admin and run to its end."""
    ops = mint(org=org, namespaces=["*"], roles=["org_admin", "admin"], subject="ops@example.com")
    asked = {"org": org, "scope_type": "user_id", "scope_value": person, "requester": "ops"}
    erased = await post(served, ops, "erasure.request", asked)
    assert erased.status_code == 200, erased.text[:800]
    assert erased.json()["status"] == "completed", erased.text[:800]


async def _worklist(served: Any, bearer: str, org: str) -> dict[str, Any]:
    answered = await post(
        served,
        bearer,
        "namespace.worklist",
        {"org": org, "namespace": NS, "kinds": ["live_operation"], "limit": 10},
    )
    assert answered.status_code == 200, answered.text[:800]
    return dict(answered.json())


async def test_three_people_propose_an_operation_an_admin_approves_by_its_golden_parameters(
    served: Any,
    live_targets: LiveTargets,
    mint_test_token: Any,
    thresholds: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from server.live.app import registrations
    from server.live.store import proven as store

    org, admin = await _source(served, mint_test_token, live_targets)
    await _kept(org, PEOPLE)
    row = await registrations.row(org, NS, NAME, fresh=True)
    assert row is not None
    [counted] = await store.shapes_past(
        org, NS, NAME, row.source_id, min_runs=1, min_principals=1, days=1, skip=[]
    )
    assert (counted.runs, counted.principals) == (3, 3)

    assert await _pass(org, monkeypatch) == {"sources": 1, "proposed": 1}
    [draft] = await _drafts(served, admin, org)
    value = draft["proposed_value"]
    operation = value["operation"]
    assert operation["id"] == f"proven_{counted.shape12}"
    assert operation["params"] == [{"name": "p1", "type": "string", "required": True}]
    assert (value["registration"], value["runs"], value["principals"]) == (f"{NS}/{NAME}", 3, 3)
    # The golden parameters the approval adds are shown, from the newest record, and bound
    # by the hash; the draft stored holds no literal.
    assert value["golden_params"] == {"p1": "api"}
    assert len(draft["content_sha256"]) == 64
    assert "'api'" not in operation["sql"]

    # `loom definitions list` names the live source, the runs and the golden parameters.
    answer_here(served_by(served), monkeypatch, tmp_path, token=admin)
    argv = ["definitions", "list", "--namespace", NS, "--org", org]
    code, printed, err = await run_cli(argv, capsys)
    assert code == 0, err[:800]
    assert f"live source: {NS}/{NAME}   runs: 3   people: 3" in printed
    assert 'golden parameters: p1="api"' in printed

    # The worklist counts it under its own kind, by its live source.
    work = await _worklist(served, admin, org)
    kind = _kind(work)
    assert kind is not None
    assert (kind["kind"], kind["total"], kind["settle_op"]) == (
        "live_operation",
        1,
        "learnings.review",
    )
    [entry] = work["entries"]
    assert (entry["target_kind"], entry["target_key"], entry["ref"]) == (
        "live_source",
        NAME,
        draft["candidate_id"],
    )
    assert entry["label"] == f"{NAME}/{operation['id']}"

    # A viewer is shown neither the draft nor its count.
    viewer = token(mint_test_token, org, NS, "viewer")
    assert await _drafts(served, viewer, org) == []
    hidden = await _worklist(served, viewer, org)
    assert _kind(hidden) is None and hidden["entries"] == []
    assert ("live_operation", "role") in [(n["kind"], n["cause"]) for n in hidden["not_listed"]]

    review = {"org": org, "namespace": NS, "candidate_id": draft["candidate_id"]}
    before = await head(org, NS, NAME)
    assert before is not None
    stale = await post(
        served,
        admin,
        "learnings.review",
        {**review, "decision": "promote", "approved_sha256": "0" * 64},
    )
    assert stale.status_code == 409, stale.text[:800]
    assert (await _drafts(served, admin, org))[0]["candidate_id"] == draft["candidate_id"]

    promoted = await post(
        served,
        admin,
        "learnings.review",
        {**review, "decision": "promote", "approved_sha256": draft["content_sha256"]},
    )
    assert promoted.status_code == 200, promoted.text[:800]
    assert promoted.json()["new_status"] == "promoted"
    after = await head(org, NS, NAME)
    assert after is not None and after["active_spec"] != before["active_spec"]
    assert after["check_state"] == "ready"
    listed = await post(served, admin, "live.source.list", {"org": org, "namespace": NS})
    assert listed.status_code == 200, listed.text[:800]
    [source] = listed.json()["sources"]
    assert operation["id"] in [o["id"] for o in source["operations"]]

    # A reader runs it by its address with a value of their own.
    ran = await post(
        served,
        viewer,
        "live.query",
        {
            "org": org,
            "calls": [{"op": f"{NS}/{NAME}/{operation['id']}", "params": {"p1": "web"}}],
        },
    )
    assert ran.status_code == 200, ran.text[:800]
    [call] = ran.json()["calls"]
    assert call["status"] == "ok", call
    assert call["rows"] == [{"service": "web", "n": 1}]

    # The shape has its operation and its draft: the next pass proposes nothing.
    assert await _pass(org, monkeypatch) == {"sources": 1, "proposed": 0}
    assert await _drafts(served, admin, org) == []


async def test_two_people_propose_nothing(
    served: Any,
    live_targets: LiveTargets,
    mint_test_token: Any,
    thresholds: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org, admin = await _source(served, mint_test_token, live_targets)
    # Three runs, but by two people.
    await _kept(org, (PEOPLE[0], PEOPLE[1], PEOPLE[1]))
    assert await _pass(org, monkeypatch) == {"sources": 1, "proposed": 0}
    assert await _drafts(served, admin, org) == []
    kind = _kind(await _worklist(served, admin, org))
    assert kind is not None and kind["total"] == 0


async def test_an_erased_writers_values_never_reach_the_spec(
    served: Any,
    live_targets: LiveTargets,
    mint_test_token: Any,
    thresholds: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the golden parameters listed or approved after a user erasure are still
    the erased person's, or the hash listed before the erasure is still taken."""
    from server.core.ch import own_write_reads
    from server.live.store import specs

    org, admin = await _source(served, mint_test_token, live_targets)
    services = dict(zip(PEOPLE, ("api", "web", "ops"), strict=True))
    for person, service in services.items():
        await _kept(org, (person,), service)
    assert await _pass(org, monkeypatch) == {"sources": 1, "proposed": 1}
    [before] = await _drafts(served, admin, org)
    # The person whose record, the newest, gave the golden parameters listed.
    [newest] = [
        person
        for person, service in services.items()
        if before["proposed_value"]["golden_params"] == {"p1": service}
    ]

    await _erased(served, mint_test_token, org, newest)

    [draft] = await _drafts(served, admin, org)
    golden = draft["proposed_value"]["golden_params"]
    assert golden in [{"p1": s} for person, s in services.items() if person != newest]
    assert draft["content_sha256"] != before["content_sha256"]
    review = {
        "org": org,
        "namespace": NS,
        "candidate_id": draft["candidate_id"],
        "decision": "promote",
    }
    stale = await post(
        served, admin, "learnings.review", {**review, "approved_sha256": before["content_sha256"]}
    )
    assert stale.status_code == 409, stale.text[:800]
    promoted = await post(
        served, admin, "learnings.review", {**review, "approved_sha256": draft["content_sha256"]}
    )
    assert promoted.status_code == 200, promoted.text[:800]
    after = await head(org, NS, NAME)
    assert after is not None
    with own_write_reads():
        active = await specs.read(org, NS, NAME, after["active_spec"])
    assert active is not None
    operation = active.operations[draft["proposed_value"]["operation"]["id"]]
    assert dict(operation.golden_params) == golden
